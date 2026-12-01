"""Loopback-only, read-only Board 4.2 health rollup on QUENCH."""
import argparse
import contextlib
import json
import logging
import os
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from attention import Ledger, ecf_capture, log
from doctor import poll as poll_doctor
from inputs import Broker, consent_rows, feed, node_row, services
from probes import NODES, empty_worker, manifest, now, workers


@contextlib.contextmanager
def single_writer(path):
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class Monitor:
    def __init__(self, args):
        self.args = args
        self.ledger = Ledger(args.state_dir / "transitions.json")
        self.nexus = Broker(args.nexus, public_nexus=True) if args.nexus else None
        self.node_input = "observation-feed"
        self.ecf = Broker(args.ecf) if args.ecf else None
        self.snapshot = None
        self.consents = []
        self.doctor_state = "unavailable"
        self.last_fleet = None
        self.names = manifest(args.manifest)

    def doctor_cycle(self):
        doc = poll_doctor(self.args.doctor_registry) if self.args.doctor_registry else {}
        supplied = feed(self.args.doctor_feed)
        if isinstance(supplied.get("connectors"), list):
            doc = {"connectors":doc.get("connectors", []) + supplied["connectors"]}
        observed = {(r["client"], r["name"]):r for r in consent_rows(doc)}
        for old in self.consents:
            key = (old["client"], old["name"])
            if key not in observed and "connectors" not in doc:
                observed[key] = dict(old, consent="unchecked", reachable=None, checked_at=None)
        self.consents = list(observed.values())
        self.doctor_state = "observed" if "connectors" in doc else "unavailable"
        self.ledger.observe((f"connector/{r['client']}/{r['name']}", dict(
            state=consent_state(r), source="doctor", observed_at=r["checked_at"])) for r in self.consents)

    def fleet_cycle(self):
        cached = feed(self.args.observations)
        records = cached.get("sentinel_records", [])
        try:
            self.names = manifest(self.args.manifest)
            table = workers(self.names, records if isinstance(records, list) else [])
            manifest_status = "observed"
        except (ValueError, OSError):
            table = [empty_worker(n) for n in self.names]
            manifest_status = "unavailable"
            log("manifest_unavailable")
        nodes = []
        snapshots = cached.get("nodes", {})
        refusal = None
        for name in NODES:
            data = snapshots.get(name, {}) if isinstance(snapshots, dict) else {}
            if self.nexus and not refusal:
                live, err = self.nexus.call("node_status", {"node":name.lower()})
                if err in ("http_401","http_403","rate_limited"):
                    refusal = err
                if live.get("node") == name.lower():
                    data = live
            nodes.append(node_row(name, data))
        self.node_input = refusal or ("node_status" if self.nexus else "observation-feed")
        checks = services(cached, table, self.args.esh_port)
        for node in nodes:
            node["services"] = [s for s in checks if s["node"] == node["name"]]
            for state in ("down", "degraded"):
                if any(s["state"] == state for s in node["services"]) and node["state"] != "down":
                    node["state"] = state
                    break
        targets = [(f"worker/{r['name']}", r) for r in table]
        targets += [(f"node/{r['name']}", r) for r in nodes]
        # Scanner and hub already have worker identities; one incident gets one item.
        targets += [(f"service/{r['name']}", r) for r in checks if r["name"] not in self.names]
        self.ledger.observe(targets)
        sources = {w["source"] for w in table}
        self.last_fleet = dict(observed_at=now(), source_cycle=next(iter(sources)) if len(sources)==1 else "mixed",
                               nodes=nodes, workers=table, services=checks, manifest_status=manifest_status)
        log("fleet_observed", workers=len(table), states={s:sum(r["state"]==s for r in table)
                                                         for s in ("up","degraded","down","unknown")})
        logging.debug(json.dumps({"event":"worker_results","workers":[[r["name"],r["http_status"],r["state"]] for r in table]}))

    def publish(self):
        if self.last_fleet is None:
            return
        self.ledger.read_host_receipts()
        if self.ecf:
            self.ledger.deliver(lambda item: ecf_capture(self.ecf.call, item))
        self.snapshot = json.dumps(dict(**self.last_fleet, connectors=self.consents,
            attention=self.ledger.data["attention"], inputs=dict(
                nodes=self.node_input, doctor=self.doctor_state,
                ecf="broker" if self.ecf else "host-outbox",
                pending_attention=len(self.ledger.data["pending"]))), separators=(",", ":")).encode()

    def run(self):
        worker_due = doctor_due = 0
        while True:
            start = time.monotonic()
            if start >= doctor_due:
                self.doctor_cycle()
                doctor_due = start + 300
            if start >= worker_due:
                self.fleet_cycle()
                worker_due = start + 120 + random.uniform(-4,4)
            self.publish()
            time.sleep(max(0, min(worker_due, doctor_due)-time.monotonic()))


def consent_state(row):
    if row["reachable"] is False:
        return "down"
    if row["consent"] in ("missing", "forbidden"):
        return "degraded"
    if row["reachable"] is True and row["consent"] == "granted":
        return "up"
    return "unknown"


def handler(monitor):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/fleet/health":
                self.send_error(404)
                return
            data = monitor.snapshot
            if data is None:
                self.send_error(503, "First observation pending")
                return
            self.send_response(200)
            self.send_header("Content-Type","application/json")
            self.send_header("Cache-Control","max-age=30")
            self.send_header("Content-Length",str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):
            pass  # Never log inbound paths or headers.
    return Handler


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--state-dir", type=Path, required=True)
    p.add_argument("--observations", type=Path)
    p.add_argument("--doctor-feed", type=Path)
    p.add_argument("--nexus")
    p.add_argument("--doctor-registry", type=Path)
    p.add_argument("--ecf")
    p.add_argument("--esh-port", type=int)
    p.add_argument("--port", type=int, default=18742)
    p.add_argument("--debug", action="store_true")
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO, format="%(message)s")
    manifest(args.manifest)
    args.state_dir.mkdir(parents=True, exist_ok=True)
    with single_writer(args.state_dir / "writer.lock"):
        monitor = Monitor(args)
        with ThreadingHTTPServer(("127.0.0.1", args.port), handler(monitor)) as server:
            server.daemon_threads = True
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            log("listening", port=server.server_port, pid=os.getpid())
            try:
                monitor.run()
            finally:
                server.shutdown()


if __name__ == "__main__":
    main()
