import json
from pathlib import Path
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from attention import Ledger, ecf_capture
from doctor import SEARCH, check
from inputs import consent_rows, node_row
from probes import body_fields, classify, empty_worker, endpoint, now, probe, workers
from serve import consent_state, handler


class HealthTests(unittest.TestCase):
    @patch("doctor.http.client.HTTPSConnection")
    def test_doctor_calls_only_the_declared_safe_probe(self, connect):
        client = connect.return_value
        response = client.getresponse.return_value
        response.status = 403
        response.read.return_value = b'{"error":"scope_forbidden"}'
        entry = dict(name="sdk",url="https://mcp.echo-op.com/oauth-mcp-v3",kind="oauth-resource",call_probe=SEARCH)
        row = check(entry)
        self.assertEqual((row["reachable"],row["consent"]),(True,"forbidden"))
        self.assertEqual(json.loads(client.request.call_args.args[2])["method"],"tools/call")
        response.status = 429
        self.assertEqual(check(entry)["http_status"],429)
        self.assertEqual(client.request.call_count,2)
        del entry["call_probe"]
        self.assertEqual(check(entry)["consent"],"unchecked")
        self.assertEqual(client.request.call_count,2)

    def test_http_reads_cached_snapshot_only(self):
        monitor = SimpleNamespace(snapshot=b'{"workers":[]}')
        with ThreadingHTTPServer(("127.0.0.1", 0), handler(monitor)) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
                for method, path, expected in (("GET","/fleet/health",200),("GET","/fleet/health",200),
                                               ("POST","/fleet/health",501),("GET","/admin",404)):
                    conn.request(method, path)
                    res = conn.getresponse()
                    body = res.read()
                    self.assertEqual(res.status, expected)
                    if expected == 200:
                        self.assertEqual(res.getheader("Cache-Control"),"max-age=30")
                        self.assertEqual(body, monitor.snapshot)
                conn.close()
            finally:
                server.shutdown()
                thread.join()

    def test_degraded_bodies(self):
        cases = [
            ({"status": "degraded", "stats": {"error": "D1_ERROR: no such table: players: SQLITE_ERROR"}}, "players"),
            ({"status": "healthy", "db": False}, None),
            ({"ok": True, "d1": False}, None),
        ]
        for doc, expected_table in cases:
            with self.subTest(doc=doc):
                body, table = body_fields(doc)
                self.assertEqual((classify(200, body, table), table), ("degraded", expected_table))

    def test_worst_state(self):
        self.assertEqual(classify(503, "healthy"), "down")
        self.assertEqual(classify(200, "down"), "down")
        self.assertEqual(classify(200, None), "unknown")
        self.assertEqual(classify(None, None), "unknown")
        self.assertEqual(classify(200, "alive"), "up")

    @patch("probes.http.client.HTTPSConnection")
    def test_rate_limit_once(self, connection):
        conn = connection.return_value
        conn.getresponse.return_value.status = 429
        row = probe("echo-model-host")
        self.assertEqual((row["http_status"], row["state"]), (429, "degraded"))
        self.assertEqual(conn.request.call_count, 1)
        self.assertEqual(conn.request.call_args.args, ("GET", "/health"))

    def test_sentinel_precludes_direct_and_stale_falls_back(self):
        name = "echo-knowledge-scout"
        record = dict(worker=name, endpoint=endpoint(name), http_status=200, body_status="degraded",
                      missing_table=None, source="sentinel-record", observed_at=now())
        get = MagicMock(return_value=empty_worker(name))
        self.assertEqual(workers([name], [record], get)[0]["source"], "sentinel-record")
        get.assert_not_called()
        record["observed_at"] = "2025-01-01T00:00:00+00:00"
        workers([name], [record], get)
        get.assert_called_once_with(name)

    def test_invalid_node_receipt_and_absence(self):
        self.assertEqual(node_row("HAMMER", {})["state"], "unknown")
        doc = dict(node="hammer", agent_receipt="invalid", reachable=True, observed_at=now())
        self.assertEqual(node_row("HAMMER", doc)["state"], "degraded")

    def test_connector_forbidden_missing_and_unchecked(self):
        samples = [dict(name="sdk",client="codex", checked_at=now(), reachable=True,
                        http_status=403, error="scope_forbidden"),
                   dict(name="sdk",client="lyra", checked_at=now(), reachable=True, consent="missing"),
                   dict(name="sdk",client="old", checked_at="2020-01-01T00:00:00Z", reachable=True, consent="granted")]
        rows = consent_rows({"connectors":samples})
        self.assertEqual([r["consent"] for r in rows], ["forbidden","missing","unchecked"])
        self.assertEqual([consent_state(r) for r in rows], ["degraded","degraded","unknown"])


class AttentionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.json"
        self.ledger = Ledger(self.path)

    def observe(self, state, table=None):
        self.ledger.observe([("worker/test", dict(state=state, missing_table=table, source="direct-probe", observed_at=now()))])

    def test_baseline_steady_table_change_recovery_restart(self):
        capture = MagicMock(side_effect=[("att_1",None), ("att_2",None), ("att_3",None)])
        for state, table in [("up",None),("up",None),("degraded","players"),("degraded","players"),
                             ("degraded","queues"),("up",None)]:
            self.observe(state,table)
            self.ledger.deliver(capture)
            self.ledger = Ledger(self.path)
        self.assertEqual(capture.call_count, 3)
        history = self.ledger.data["attention"]
        self.assertEqual([r["id"] for r in history], ["att_1","att_2","att_3"])
        self.assertEqual(history[1]["transition"]["previous_missing_table"], "players")

    def test_failed_delivery_is_durable_and_not_duplicated(self):
        self.observe("up")
        self.observe("down")
        send = MagicMock(return_value=(None, "rate_limited"))
        self.ledger.deliver(send)
        self.ledger = Ledger(self.path)
        self.observe("down")
        self.ledger.deliver(send)
        send.assert_called_once()
        self.assertEqual(self.ledger.data["attention"], [])
        self.assertTrue(self.ledger.data["pending"][0]["held"])

    def test_ecf_receipt_requires_attention_id(self):
        self.observe("up")
        self.observe("degraded","players")
        item = self.ledger.data["pending"][0]
        call = MagicMock(side_effect=[({"eventId":"evt_event","id":"att_actual"},None),
                                      ({"attention":[{"id":"att_actual"}]},None)])
        self.assertEqual(ecf_capture(call,item), ("att_actual",None))
        tool, payload = call.call_args_list[0].args
        self.assertEqual(tool,"continuity_capture")
        self.assertEqual(payload["kind"],"task")
        self.assertEqual(payload["requestId"],item["key"])
        self.assertEqual(json.loads(payload["detail"])["missing_table"],"players")
        call = MagicMock(return_value=({"eventId":"evt_only"},None))
        self.assertEqual(ecf_capture(call,item), (None,"attention_receipt_missing"))

    def test_host_receipt_bound_to_original_transition(self):
        self.observe("up")
        self.observe("down")
        item = self.ledger.data["pending"][0]
        receipts = self.path.parent / "receipts"
        receipts.mkdir()
        path = receipts / (item["key"]+".json")
        receipt = dict(requestId=item["key"], detail={}, id="att_123", eventId="evt_123", eventHash="c"*64)
        path.write_text(json.dumps(receipt))
        self.ledger.read_host_receipts()
        self.assertEqual(len(self.ledger.data["pending"]),1)
        receipt["detail"] = item["detail"]
        path.write_text(json.dumps(receipt))
        self.ledger.read_host_receipts()
        self.ledger.read_host_receipts()
        self.assertEqual(len(self.ledger.data["attention"]),1)
        self.assertEqual(self.ledger.data["pending"],[])


if __name__ == "__main__":
    unittest.main()
