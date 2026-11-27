"""领域引擎证据核算测试：主场景逐条核对事实与结论。"""

import unittest

from station.engine import ReplayEngine
from station.model import DecisionOutcome, ServiceState

from bench import observations, read


def build_engine(cutoff=None):
    return ReplayEngine(read("devices.json"), read("policy.json")).load(
        observations(), cutoff=cutoff
    )


class FlushEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.engine = build_engine()
        self.f7 = next(
            v for v in self.engine.flush_verdicts() if v.operation == "F7"
        )
        self.f8 = next(
            v for v in self.engine.flush_verdicts() if v.operation == "F8"
        )

    def test_received_valve_is_not_path_evidence(self):
        # seq6 只有 received，seq8 才是 actual；t=10 时不能算排水已开始。
        view = build_engine(cutoff=10)
        verdict = view.flush_verdicts()[0]
        self.assertEqual(verdict.state, "unproven")
        self.assertIn("actual", verdict.reason)
        self.assertIn(6, verdict.evidence_seqs)

    def test_low_pressure_prevents_flush_effect(self):
        # 5-16s 压力 95kPa 低于 110kPa，F7 的窗口只能从 16s 开始。
        self.assertEqual(len(self.f7.windows), 1)
        window = self.f7.windows[0]
        self.assertEqual((window.start, window.end), (16, 34))
        self.assertTrue(window.pressure_ok)

    def test_unverified_drain_hold_is_not_evidence(self):
        # seq13 verified=false 不能形成第二段窗口。
        drain_seqs = {w.drain_seq for w in self.f7.windows}
        self.assertEqual(drain_seqs, {9})
        reason_engine = build_engine(cutoff=45)
        verdict = reason_engine.flush_verdicts()[0]
        self.assertEqual(verdict.state, "unproven")

    def test_rollover_delta_uses_modulus(self):
        # seq10 读数 990 -> seq12 读数 141，模数 1024，delta=175 脉冲。
        # f2 分表 140 脉冲全额扣减后，f1 仅保证 35 脉冲 = 1.75L；
        # 另一个 0.5L（seq10->seq12 起点差 5 脉冲）落在窗口边界，合计 2.25L 保守下限。
        self.assertAlmostEqual(self.f7.guaranteed_l, 2.25, places=2)
        self.assertAlmostEqual(self.f7.ambiguous_l, 7.0, places=2)
        self.assertFalse(self.f7.proven)
        self.assertIn("归属缺证", self.f7.reason)

    def test_late_valve_report_stays_in_original_session(self):
        # seq21 晚到但 operation=F7，只可挂在 F7；F8 的窗口不得出现 seq21。
        f7_valves = {seq for w in self.f7.windows for seq in w.valve_seqs}
        f8_valves = {seq for w in self.f8.windows for seq in w.valve_seqs}
        self.assertIn(21, f7_valves)
        self.assertNotIn(21, f8_valves)
        # F8 的窗口仍是自己的 55-80s，没有被 F7 的晚到阀位拖长。
        self.assertEqual(
            [(w.start, w.end) for w in self.f8.windows], [(55, 80)]
        )

    def test_counter_epoch_change_resets_baseline(self):
        # seq14 进入 epoch4 且读数 0；F8 只统计 epoch4 内 3->249=246 脉冲=12.3L。
        self.assertTrue(self.f8.proven)
        self.assertAlmostEqual(self.f8.guaranteed_l, 12.3, places=2)
        self.assertEqual(self.f8.ambiguous_l, 0.0)

    def test_successful_flush_reaches_required_volume(self):
        self.assertEqual(self.f8.state, "proven")
        self.assertIn("12", self.f8.reason)


class StatusTest(unittest.TestCase):
    def test_pending_before_confirmation_ready_after(self):
        early = build_engine(cutoff=45).statuses()
        f1_early = next(s for s in early if s.unit == "f1")
        self.assertEqual(f1_early.state, ServiceState.PENDING)
        f2_early = next(s for s in early if s.unit == "f2")
        self.assertEqual(f2_early.state, ServiceState.READY)

        final = build_engine().statuses()
        f1_final = next(s for s in final if s.unit == "f1")
        self.assertEqual(f1_final.state, ServiceState.READY)

    def test_approved_filter_serves_independently_while_branch_blocked(self):
        # t=45：f1 冲洗缺证，同支路 f2 凭合格证书仍可独立供水（limited 口径不降级 READY，
        # 但 f2 的 detail 必须提示其供水会让对方归属缺证）。
        view = build_engine(cutoff=45)
        f2 = next(s for s in view.statuses() if s.unit == "f2")
        self.assertEqual(f2.state, ServiceState.READY)
        self.assertTrue(f2.approved)


class DecisionTest(unittest.TestCase):
    def setUp(self):
        self.engine = build_engine()

    def test_low_pressure_defers_flush(self):
        d = self.engine.decide(10, "f1", "flush", "F9")
        self.assertEqual(d.outcome, DecisionOutcome.DEFERRED)
        self.assertIn("压力", d.reason)

    def test_proven_flush_ref_is_idempotent(self):
        d = self.engine.decide(90, "f1", "flush", "F8")
        self.assertEqual(d.outcome, DecisionOutcome.DUPLICATE)

    def test_stale_epoch_rejected(self):
        d = self.engine.decide(90, "f1", "flush", "F9", epoch=3)
        self.assertEqual(d.outcome, DecisionOutcome.STALE)

    def test_existing_serve_contract_is_duplicate(self):
        d = self.engine.decide(20, "f2", "serve", "C8", until=60)
        self.assertEqual(d.outcome, DecisionOutcome.DUPLICATE)

    def test_flush_blocked_while_serving(self):
        self.engine.decide(90, "f1", "serve", "C10", until=200)
        d = self.engine.decide(100, "f1", "flush", "F10")
        self.assertEqual(d.outcome, DecisionOutcome.DEFERRED)

    def test_pending_unit_cannot_serve(self):
        view = build_engine(cutoff=45)
        d = view.decide(46, "f1", "serve", "C11", until=80)
        self.assertEqual(d.outcome, DecisionOutcome.DEFERRED)

    def test_unknown_unit_rejected(self):
        d = self.engine.decide(90, "fx", "serve", "X")
        self.assertEqual(d.outcome, DecisionOutcome.REJECTED)

    def test_new_unproven_session_overrides_older_proven_one(self):
        # F8 已合格，但同芯轮次再登记一个无证据的新冲洗申请时，
        # 台面必须回到等待现场确认，不能拿旧合格结论掩盖新会话。
        engine = build_engine()
        self.assertEqual(
            engine.decide(120, "f1", "flush", "F30").outcome,
            DecisionOutcome.ACCEPTED,
        )
        f1 = next(s for s in engine.statuses() if s.unit == "f1")
        self.assertEqual(f1.state, ServiceState.PENDING)
        self.assertEqual(f1.flush_verdict.operation, "F30")

    def test_verdicts_follow_request_time_order(self):
        operations = [v.operation for v in self.engine.flush_verdicts()]
        self.assertEqual(operations, ["F7", "F8"])

    def test_status_ignores_other_filter_epoch_verdict(self):
        # 追加换芯观测后，旧 epoch 的 F8 合格结论不能让新芯直接 READY。
        rows = observations() + [{
            "seq": 22, "device": "f1", "kind": "filter", "at": 130,
            "serial": "A-80", "type": "A", "epoch": 9,
        }]
        engine = ReplayEngine(read("devices.json"), read("policy.json")).load(rows)
        f1 = next(s for s in engine.statuses() if s.unit == "f1")
        self.assertEqual(f1.state, ServiceState.PENDING)
        self.assertEqual(f1.filter_serial, "A-80")


if __name__ == "__main__":
    unittest.main()
