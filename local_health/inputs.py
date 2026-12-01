"""Read existing governed observations. A broker must supply its own authorization."""
import http.client
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from probes import LIMIT, NODES, UP, DEGRADED, DOWN, body_fields, classify, fresh, now


def feed(path):
    if path is None:
        return {}
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(LIMIT + 1)
        if len(raw) <= LIMIT:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
    except (OSError, ValueError, RecursionError):
        pass
    return {}


class Broker:
    """Fixed tools/call over an already admitted loopback, stateless JSON transport."""
    def __init__(self, url, *, public_nexus=False):
        loc = urlsplit(url)
        self.tls = public_nexus and url == "https://mcp.echo-op.com/oauth-mcp-nexus-v1"
        if not self.tls and (loc.scheme != "http" or loc.hostname != "127.0.0.1" or not loc.port
                             or loc.username or loc.password or loc.query or loc.fragment):
            raise ValueError("expected a credential-free loopback broker")
        self.host = loc.hostname
        self.port = loc.port or 443
        self.path = loc.path or "/"
        self.rate_limited = False

    def call(self, tool, args):
        if self.rate_limited:
            return {}, "rate_limited"
        cls = http.client.HTTPSConnection if self.tls else http.client.HTTPConnection
        conn = cls(self.host, self.port, timeout=4)
        try:
            payload = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name=tool, arguments=args))
            conn.request("POST", self.path, json.dumps(payload),
                         {"User-Agent":"EchoFleetHealth/1.0", "Content-Type":"application/json",
                          "Accept":"application/json, text/event-stream"})
            response = conn.getresponse()
            if response.status == 429:
                self.rate_limited = True
                return {}, "rate_limited"
            if response.status != 200:
                return {}, f"http_{response.status}"
            raw = response.read(LIMIT + 1)
            if len(raw) > LIMIT:
                return {}, "response_too_large"
            data = json.loads(raw)
            result = data.get("result", {})
            if data.get("error") or result.get("isError"):
                return {}, "broker_rejected"
            doc = result.get("structuredContent")
            if doc is None:
                doc = json.loads(result["content"][0]["text"])
            if not isinstance(doc, dict):
                return {}, "invalid_response"
            return doc, None
        except (OSError, http.client.HTTPException, KeyError, TypeError, ValueError, IndexError, AttributeError):
            return {}, "broker_unavailable"
        finally:
            conn.close()


def node_row(name, doc):
    row = dict(name=name, state="unknown", reachability="unknown", agent_receipt="missing",
               receipt_at=None, observed_at=None, source="direct-probe", services=[])
    if not isinstance(doc, dict) or str(doc.get("node", "")).upper() != name or not fresh(doc.get("observed_at"), 135):
        return row
    stamp = doc["observed_at"]
    row["observed_at"] = stamp
    reason = doc.get("error") or doc.get("reason") or doc.get("status")
    invalid = reason == "node_agent_invalid_receipt" or doc.get("agent_receipt") == "invalid"
    identity = doc.get("identity") if isinstance(doc.get("identity"), dict) else {}
    valid = (doc.get("agent_receipt") == "valid" or
             doc.get("ok") is True and doc.get("fresh") is True
             and str(identity.get("hostname", "")).upper() == name)
    if invalid:
        row.update(state="degraded", agent_receipt="invalid", receipt_at=stamp)
    elif valid:
        row.update(state="up", reachability="reachable", agent_receipt="valid", receipt_at=stamp)
    if doc.get("reachable") is False or reason == "node_unreachable":
        row.update(state="down", reachability="unreachable")
    elif doc.get("reachable") is True:
        row["reachability"] = "reachable"
    return row


def consent_rows(doc):
    rows = []
    entries = doc.get("connectors", [])
    if not isinstance(entries, list):
        return rows
    for item in entries:
        if not isinstance(item, dict):
            continue
        name, client = item.get("name"), item.get("client")
        if not all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_. -]{1,100}", v) for v in (name, client)):
            continue
        stamp = item.get("checked_at")
        consent = item.get("consent")
        reachable = item.get("reachable")
        if not fresh(stamp, 315):
            consent, reachable, stamp = "unchecked", None, None
        elif item.get("http_status") == 403 and item.get("error") == "scope_forbidden":
            consent = "forbidden"
        rows.append(dict(name=name, client=client, reachable=reachable if type(reachable) is bool else None,
                         consent=consent if consent in ("granted","missing","forbidden") else "unchecked",
                         checked_at=stamp))
    return rows


SERVICES = ("SDK gate", "ESH", "ECF", "Crystal", "Vault door", "Swarm", "echo-343-scanner", "echo-mega-hub")


def identity_health(name, host, port, expected, tls=False):
    cls = http.client.HTTPSConnection if tls else http.client.HTTPConnection
    conn = cls(host, port, timeout=5)
    node = "QUENCH" if host == "127.0.0.1" else None
    row = dict(name=name, node=node, check=f"{'https' if tls else 'http'}://{host}:{port}/health",
               state="unknown", http_status=None, body_status=None, source="direct-probe", observed_at=now())
    try:
        conn.request("GET", "/health", headers={"User-Agent":"EchoFleetHealth/1.0","Accept":"application/json"})
        response = conn.getresponse()
        code = row["http_status"] = response.status
        if 200 <= code < 300:
            raw = response.read(LIMIT+1)
            doc = json.loads(raw) if len(raw) <= LIMIT else {}
            if isinstance(doc, dict) and doc.get("service") == expected:
                row["body_status"], _ = body_fields(doc)
        row["state"] = classify(code, row["body_status"])
    except (OSError, http.client.HTTPException):
        row["state"] = "down"
    except (ValueError, RecursionError):
        pass
    finally:
        conn.close()
    return row


def services(doc, workers, esh_port=None):
    result = []
    entries = doc.get("services", [])
    for name in SERVICES:
        row = dict(name=name, node=None, state="unknown", check="governed-read", http_status=None,
                   body_status=None, observed_at=None, source="direct-probe")
        worker = next((w for w in workers if w["name"] == name), None)
        if worker:
            row.update({k: worker[k] for k in ("state","http_status","body_status","observed_at","source")})
            row["check"] = worker["endpoint"]
        elif name == "Crystal":
            row = identity_health(name,"127.0.0.1",8765,"echo-crystal-memory-server")
        elif name == "ESH" and esh_port:
            row = identity_health(name,"127.0.0.1",esh_port,"esh-mcp-http")
        elif name == "ECF":
            row = identity_health(name,"ecf.echo-op.com",443,"echo-continuity-fabric-mcp",tls=True)
        elif isinstance(entries, list):
            sample = next((s for s in entries if isinstance(s, dict) and s.get("name") == name
                           and fresh(s.get("observed_at"), 135)), None)
            if sample and sample.get("state") in ("up","down","unknown","degraded"):
                row.update(state=sample["state"], observed_at=sample["observed_at"],
                           node=sample.get("node") if sample.get("node") in NODES else None)
                status, code = sample.get("body_status"), sample.get("http_status")
                row["body_status"] = status if isinstance(status,str) and status in UP|DEGRADED|DOWN else None
                row["http_status"] = code if type(code) is int and 100 <= code <= 599 else None
                inferred = classify(row["http_status"] or 200, row["body_status"])
                if inferred == "down" or inferred == "degraded" and row["state"] != "down":
                    row["state"] = inferred
        result.append(row)
    return result
