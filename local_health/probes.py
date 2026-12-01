"""Board 4.2 observations. Transport bodies are never included in logs or output."""
import concurrent.futures
import datetime as dt
import http.client
import json
import re
from pathlib import Path

DOMAIN = "echo-prime.workers.dev"
NODES = ("QUENCH", "FORGE", "ANVIL", "TEMPER", "HAMMER", "CRUCIBLE")
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,61}[a-z0-9]")
TABLE = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,63}")
UP = {"ok", "up", "healthy", "alive", "operational", "online", "running", "connected"}
DEGRADED = {"degraded", "unhealthy", "partial", "warning"}
DOWN = {"down", "failed", "offline", "error", "unavailable", "stopped"}
LIMIT = 131072


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def fresh(stamp, seconds):
    try:
        age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(stamp)).total_seconds()
        return -5 <= age <= seconds
    except (TypeError, ValueError, OverflowError):
        return False


def manifest(path):
    text = Path(path).read_text(encoding="utf-8-sig")
    match = re.search(r'(?m)^\s*\$workers\s*=\s*@\(([^)]*)\)', text)
    if not match or not re.search(r'(?m)^\s*\$sub\s*=\s*"echo-prime\.workers\.dev"\s*$', text):
        raise ValueError("unknown manifest syntax")
    parts = [p.strip() for p in match[1].split(",")]
    if any(not re.fullmatch(r'"[a-z0-9-]+"', p) for p in parts):
        raise ValueError("nonliteral worker name")
    names = [p[1:-1] for p in parts]
    if (len(set(names)) != 19 or len(names) != 19 or "echo-mega-hub" not in names
            or "echo-model-host" in names or not all(NAME.fullmatch(n) for n in names)):
        raise ValueError("Board 4.2 manifest drift")
    return names + ["echo-model-host"]


def endpoint(name):
    return f"https://{name}.{DOMAIN}/health"


def empty_worker(name):
    return dict(name=name, endpoint=endpoint(name), http_status=None, body_status=None,
                missing_table=None, state="unknown", source="direct-probe", observed_at=None)


def classify(code, status, table=None):
    if code is None:
        return "unknown"
    if code >= 500 or status in DOWN:
        return "down"
    if code == 429 or 400 <= code < 500 or status in DEGRADED or table:
        return "degraded"
    if 200 <= code < 300 and status in UP:
        return "up"
    return "unknown"


def body_fields(doc):
    if not isinstance(doc, dict):
        return None, None
    raw = doc.get("status", doc.get("state"))
    status = raw.lower() if isinstance(raw, str) else None
    if status not in UP | DEGRADED | DOWN:
        status = None
    # Some D1 workers nest the SQLite error under stats.
    match = re.search(r'no such table:\s*(?:main\.)?([A-Za-z_][A-Za-z_0-9]{0,63})\b',
                      json.dumps(doc), re.IGNORECASE)
    table = doc.get("missing_table")
    table = table if isinstance(table, str) and TABLE.fullmatch(table) else None
    if match:
        table = match[1]
    if status not in DOWN and (table or any(doc.get(k) is False for k in ("db", "d1", "ok", "healthy"))):
        status = "degraded"
    elif status is None and doc.get("ok") is True:
        status = "ok"
    return status, table


def probe(name):
    row = empty_worker(name)
    conn = http.client.HTTPSConnection(f"{name}.{DOMAIN}", timeout=6)
    try:
        conn.request("GET", "/health", headers={"User-Agent": "EchoFleetHealth/1.0", "Accept": "application/json"})
        response = conn.getresponse()
        row["http_status"] = response.status
        if 200 <= response.status < 300:
            raw = response.read(LIMIT + 1)
            if len(raw) <= LIMIT:
                doc = json.loads(raw)
                row["body_status"], row["missing_table"] = body_fields(doc)
                if isinstance(doc, dict):
                    for key in ("db", "d1"):
                        if type(doc.get(key)) is bool:
                            row[key] = doc[key]
        row["state"] = classify(response.status, row["body_status"], row["missing_table"])
    except (ValueError, UnicodeError, RecursionError):
        row["state"] = "unknown"
    except (http.client.HTTPException, OSError):
        row["state"] = "down"
    finally:
        conn.close()
    row["observed_at"] = now()
    return row


def sentinel(record, name):
    keys = {"worker", "endpoint", "http_status", "body_status", "missing_table", "observed_at", "source"}
    if not isinstance(record, dict) or not keys <= record.keys():
        return None
    code, status, table = record["http_status"], record["body_status"], record["missing_table"]
    if (record["worker"] != name or record["endpoint"] != endpoint(name)
            or record["source"] != "sentinel-record" or not fresh(record["observed_at"], 135)
            or type(code) is not int or not 100 <= code <= 599
            or not isinstance(status, str) or status not in UP | DEGRADED | DOWN | {"unknown"}
            or table is not None and not (isinstance(table, str) and TABLE.fullmatch(table))):
        return None
    return dict(name=name, endpoint=endpoint(name), http_status=code, body_status=status,
                missing_table=table, state=classify(code, status, table),
                source="sentinel-record", observed_at=record["observed_at"])


def workers(names, records, get=probe):
    trusted = {}
    for record in records:
        if isinstance(record, dict) and isinstance(record.get("worker"), str) and record["worker"] in names:
            row = sentinel(record, record["worker"])
            if row and (row["name"] not in trusted or row["observed_at"] > trusted[row["name"]]["observed_at"]):
                trusted[row["name"]] = row
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        direct = list(pool.map(get, [n for n in names if n not in trusted]))
    by_name = {**trusted, **{row["name"]: row for row in direct}}
    return [by_name[n] for n in names]
