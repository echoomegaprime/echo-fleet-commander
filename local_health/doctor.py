"""Read the Doctor registry as data; never import its initialize-first runner."""
import concurrent.futures
import http.client
import json
import re
from urllib.parse import urlsplit

from probes import LIMIT, now

SEARCH = {"name":"search","arguments":{"query":"connector-doctor","target":"sdk_caps","max_results":1}}


def check(entry):
    row = dict(name=entry["name"], client="quench-fleet-health", reachable=None,
               consent="unchecked", checked_at=None)
    loc = urlsplit(entry.get("url", ""))
    if loc.scheme != "https" or loc.username or loc.password or loc.query or loc.fragment or loc.port:
        return row
    service = entry.get("kind") == "service"
    if service:
        if loc.hostname not in ("ecf.echo-op.com", "credbroker.echo-op.com") or loc.path not in ("","/"):
            return row
    elif (loc.hostname != "mcp.echo-op.com" or not re.fullmatch(r"/oauth-mcp-[a-z0-9-]+", loc.path)
          or entry.get("call_probe") != SEARCH):
        return row
    conn = http.client.HTTPSConnection(loc.hostname, timeout=5)
    try:
        headers = {"User-Agent":"EchoFleetHealth/1.0", "Accept":"application/json, text/event-stream"}
        if service:
            conn.request("GET","/health",headers=headers)
        else:
            headers["Content-Type"] = "application/json"
            payload = dict(jsonrpc="2.0",id=1,method="tools/call",params=SEARCH)
            conn.request("POST",loc.path,json.dumps(payload),headers)
        res = conn.getresponse()
        row.update(reachable=True, checked_at=now(), http_status=res.status)
        if service or res.status == 429:
            return row
        raw = res.read(LIMIT + 1)
        if len(raw) > LIMIT:
            return row
        # Only explicit consent verdicts apply to this credential-free caller.
        text = raw.decode("utf-8", errors="replace").lower()
        if res.status == 403 and "scope_forbidden" in text:
            row["consent"] = "forbidden"
        elif res.status in (401,403) and ("consent_missing" in text or "consent is required" in text):
            row["consent"] = "missing"
    except (OSError, http.client.HTTPException):
        row.update(reachable=False, checked_at=now())
    finally:
        conn.close()
    return row


def poll(path):
    try:
        with path.open("rb") as f:
            raw = f.read(LIMIT + 1)
        entries = json.loads(raw) if len(raw) <= LIMIT else None
        if not isinstance(entries,list) or len(entries)>100:
            return {}
        entries = [r for r in entries if isinstance(r,dict) and isinstance(r.get("name"),str)
                   and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}",r["name"]) and isinstance(r.get("url"),str)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            rows = list(pool.map(check, entries))
        return {"connectors":rows}
    except (OSError, ValueError, TypeError):
        return {}
