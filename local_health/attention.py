"""An atomic transition ledger. Only confirmed Fabric attention receipts are surfaced."""
import hashlib
import json
import logging
import os
import re
from pathlib import Path

from probes import now


def log(event, **fields):
    logging.info(json.dumps({"at": now(), "event": event, **fields}, separators=(",", ":")))


def write_atomic(path, doc):
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as out:
        json.dump(doc, out, separators=(",", ":"), allow_nan=False)
        out.flush()
        os.fsync(out.fileno())
    os.replace(temp, path)


class Ledger:
    def __init__(self, path):
        self.path = Path(path)
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
            if self.data.get("version") != 1:
                raise ValueError("unrecognized state file")
        else:
            self.data = dict(version=1, sequence=0, previous={}, pending=[], attention=[])

    def observe(self, rows):
        dirty = False
        for target, row in rows:
            signature = [row["state"], row.get("missing_table")]
            previous = self.data["previous"].get(target)
            if signature == previous:
                continue
            self.data["previous"][target] = signature
            dirty = True
            if previous is None:
                continue
            self.data["sequence"] += 1
            detail = dict(target=target, previous=previous[0], next=signature[0],
                          previous_missing_table=previous[1], missing_table=signature[1],
                          observed_at=row.get("observed_at") or now(), source=row["source"])
            key = hashlib.sha256(json.dumps([self.data["sequence"], detail], sort_keys=True).encode()).hexdigest()
            self.data["pending"].append(dict(key="fleet-health-" + key, detail=detail, held=False))
            log("transition", **detail)
        if dirty:
            write_atomic(self.path, self.data)

    def deliver(self, capture):
        if capture is None:
            return
        for item in list(self.data["pending"]):
            if item["held"]:
                continue
            receipt, failure = capture(item)
            if failure:
                # Ambiguous submissions can only be reconciled by the immutable request ID.
                item["held"] = True
                item["reason"] = failure
                write_atomic(self.path, self.data)
                log("attention_held", request_id=item["key"], reason=failure)
                if failure == "rate_limited":
                    break
                continue
            self.confirm(item, receipt)

    def confirm(self, item, receipt):
        detail = item["detail"]
        self.data["attention"].append(dict(id=receipt, transition=detail, at=detail["observed_at"]))
        self.data["attention"] = self.data["attention"][-100:]
        self.data["pending"].remove(item)
        write_atomic(self.path, self.data)
        log("attention_delivered", id=receipt, request_id=item["key"])

    def read_host_receipts(self):
        for item in list(self.data["pending"]):
            path = self.path.parent / "receipts" / (item["key"] + ".json")
            if not path.is_file():
                continue
            try:
                with path.open("rb") as handle:
                    receipt = json.loads(handle.read(4097))
                if (receipt["requestId"] == item["key"] and receipt["detail"] == item["detail"]
                        and re.fullmatch(r"att_[a-zA-Z0-9_-]+", receipt["id"])
                        and re.fullmatch(r"evt_[a-zA-Z0-9_-]+", receipt["eventId"])
                        and re.fullmatch(r"[0-9a-f]{64}", receipt["eventHash"])):
                    self.confirm(item, receipt["id"])
            except (ValueError, TypeError, KeyError, OSError):
                log("invalid_host_receipt", request_id=item["key"])


def ecf_capture(call, item):
    detail = item["detail"]
    payload = dict(kind="task", title=f"Fleet health · {detail['target']} · {detail['previous']} to {detail['next']}",
                   detail=json.dumps(detail, sort_keys=True), requestId=item["key"])
    result, failure = call("continuity_capture", payload)
    if failure:
        return None, failure
    # ECF task captures return the attention row ID as well as the ledger event ID.
    for obj in (result, result.get("receipt"), result.get("result")):
        if isinstance(obj, dict):
            att = obj.get("id") or obj.get("attentionId")
            if isinstance(att, str) and re.fullmatch(r"att_[a-zA-Z0-9_-]+", att):
                readback, error = call("continuity_recall", {"query": att})
                if error:
                    return None, error
                if any(isinstance(row, dict) and row.get("id") == att
                       for row in readback.get("attention", [])):
                    return att, None
                return None, "attention_readback_missing"
    return None, "attention_receipt_missing"
