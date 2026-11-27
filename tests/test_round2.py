"""第二个维护轮次：换滤芯、换计数器、分表冲洗与新一轮并发。

该场景与主 observations.ndjson 同格式，验证引擎能重复接入新的设备轮次，
而不是把规则写死在某一份资料上。
"""

import json
import unittest
from pathlib import Path

from station.engine import ReplayEngine
from station.model import DecisionOutcome, ServiceState

from bench import read

ROOT = Path(__file__).resolve().parent.parent


def load_scene():
    rows = [
        json.loads(line)
        for line in (ROOT / "scene_round2.ndjson").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return ReplayEngine(read("devices.json"), read("policy.json")).load(rows), rows


class RoundTwoTest(unittest.TestCase):
    def setUp(self):
        self.engine, self.rows = load_scene()
        self.verdicts = {v.operation: v for v in self.engine.flush_verdicts()}

    def test_local_meter_flush_is_fully_attributable(self):
        # f2 自带分表：200 脉冲 / 20 = 10L，达到 B 型 9L 要求。
        f20 = self.verdicts["F20"]
        self.assertTrue(f20.proven)
        self.assertAlmostEqual(f20.guaranteed_l, 10.0, places=2)
        self.assertEqual(f20.ambiguous_l, 0.0)

    def test_counter_replacement_isolates_old_pulses(self):
        # 在 seq21 换芯之前的视图上核算 F21：epoch9 -> epoch10 是换表，
        # F21 只能统计 epoch10 的 0->300，epoch9 的 40->250 旧累计不能带进来。
        engine, _ = load_scene()
        view = ReplayEngine(engine.devices, engine.policy).load(
            self.rows, cutoff=85
        )
        f21 = {v.operation: v for v in view.flush_verdicts()}["F21"]
        # 支路 300 脉冲，f2 并发分表 100 脉冲，f1 保守保证 200 脉冲 = 10L。
        self.assertAlmostEqual(f21.guaranteed_l, 10.0, places=2)
        self.assertAlmostEqual(f21.ambiguous_l, 5.0, places=2)
        self.assertFalse(f21.proven)  # A 型要求 12L，仍缺现场确认

    def test_received_valve_and_unverified_drain_cannot_prove(self):
        # 在 seq21 换芯之前的视图里，F22 已登记但只有 received 阀位和
        # verified=false 的排水记录，不能算冲洗已核实。
        engine, _ = load_scene()
        view = ReplayEngine(engine.devices, engine.policy).load(
            self.rows, cutoff=85
        )
        f22 = {v.operation: v for v in view.flush_verdicts()}["F22"]
        self.assertEqual(f22.state, "unproven")
        self.assertIn("actual", f22.reason)

    def test_filter_replacement_voids_pending_session(self):
        # seq21 换上 A-73（epoch8）后，F21/F22（epoch7）整轮作废，
        # 旧累计值不得算进新芯冲洗。
        fresh = {v.operation: v for v in self.engine.flush_verdicts()}
        self.assertEqual(fresh["F21"].state, "stale")
        self.assertEqual(fresh["F22"].state, "stale")
        f1 = next(s for s in self.engine.statuses() if s.unit == "f1")
        self.assertEqual(f1.state, ServiceState.PENDING)
        self.assertEqual(f1.filter_serial, "A-73")

    def test_approved_unit_keeps_serving_while_other_flush_unproven(self):
        f2 = next(s for s in self.engine.statuses() if s.unit == "f2")
        self.assertEqual(f2.state, ServiceState.READY)

    def test_new_round_decisions_are_independent(self):
        accepted = self.engine.decide(70, "f2", "serve", "C21", until=120)
        self.assertEqual(accepted.outcome, DecisionOutcome.ACCEPTED)
        duplicate = self.engine.decide(71, "f2", "serve", "C21", until=120)
        self.assertEqual(duplicate.outcome, DecisionOutcome.DUPLICATE)


if __name__ == "__main__":
    unittest.main()
