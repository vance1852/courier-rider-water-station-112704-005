"""台账持久化与回放端端到端测试。"""

import json
import tempfile
import threading
import unittest
from pathlib import Path

from bench import listen, observations, read
from station.client import ReplayClient
from station.engine import ReplayEngine
from station.ledger import Ledger
from station.model import DecisionOutcome


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger_path = Path(self.tmp.name) / "ledger.ndjson"
        self.ledger = Ledger(self.ledger_path)

    def tearDown(self):
        self.tmp.cleanup()

    def _engine(self):
        return ReplayEngine(read("devices.json"), read("policy.json")).load(
            observations()
        )

    def test_accepted_decision_replays_as_commitment(self):
        engine = self._engine()
        first = engine.decide(90, "f1", "serve", "C10", until=200)
        self.assertEqual(first.outcome, DecisionOutcome.ACCEPTED)
        self.ledger.append(first)

        # 重新建引擎并套用台账：同一合同再申请必须识别为重复。
        rebuilt = self.ledger.apply(self._engine())
        again = rebuilt.decide(100, "f1", "serve", "C10", until=200)
        self.assertEqual(again.outcome, DecisionOutcome.DUPLICATE)

        # 台账重放合成的是负序号 desk 行，不与真实观测 seq 冲突。
        synthetic = [r for r in rebuilt.rows if r["device"] == "desk" and r["seq"] < 0]
        self.assertTrue(synthetic)
        self.assertEqual(synthetic[0]["ref"], "C10")

    def test_deferred_records_are_kept_but_not_replayed_as_commitments(self):
        engine = self._engine()
        deferred = engine.decide(10, "f1", "flush", "F9")
        self.assertEqual(deferred.outcome, DecisionOutcome.DEFERRED)
        self.ledger.append(deferred)
        rebuilt = self.ledger.apply(self._engine())
        self.assertEqual(rebuilt._sessions.get(("f1", "F9")), None)
        self.assertEqual(len(self.ledger.history("f1")), 1)


class ReplayClientTest(unittest.TestCase):
    def test_pagination_and_intent_roundtrip(self):
        rows = observations()
        with listen(rows, 0) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                client = ReplayClient(f"http://127.0.0.1:{server.server_port}")
                self.assertEqual(client.devices(), read("devices.json"))
                fetched = client.observations(after=0, limit=8)
                self.assertEqual(fetched, rows)
                ack = client.send_intent("f1", "F9", "flush-drain")
                self.assertEqual(ack["effect"], "received-only")
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
