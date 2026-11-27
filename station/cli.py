"""站员命令行：办理供水/冲洗申请并回查证据。

示例：
    python3 -m station.cli status
    python3 -m station.cli status --at 45
    python3 -m station.cli request --unit f1 --action flush --ref F9
    python3 -m station.cli request --unit f2 --action serve --ref C9 --until 120
    python3 -m station.cli history --unit f1
    python3 -m station.cli sync --url http://127.0.0.1:8765
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from .client import ReplayClient
from .engine import ReplayEngine
from .ledger import Ledger
from .model import DecisionOutcome, ServiceState

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LEDGER = ROOT / ".station" / "ledger.ndjson"
DEFAULT_CACHE = ROOT / ".station" / "observations.ndjson"

STATE_LABEL = {
    ServiceState.READY: "可供水",
    ServiceState.LIMITED: "可独立供水(同支路冲洗待证实)",
    ServiceState.PENDING: "等待现场确认",
    ServiceState.UNKNOWN: "资料不足",
}
OUTCOME_LABEL = {
    DecisionOutcome.ACCEPTED: "已受理",
    DecisionOutcome.DUPLICATE: "重复办理",
    DecisionOutcome.DEFERRED: "缓办",
    DecisionOutcome.REJECTED: "拒绝",
    DecisionOutcome.STALE: "轮次失效",
}


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _read_ndjson(path: Path):
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def build_engine(devices_path: Path, policy_path: Path, observations_path: Path,
                 ledger: Ledger | None = None) -> ReplayEngine:
    engine = ReplayEngine(_read_json(devices_path), _read_json(policy_path))
    engine.load(_read_ndjson(observations_path))
    if ledger is not None:
        ledger.apply(engine)
    return engine


def _print_json(payload) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def cmd_status(args) -> int:
    ledger = Ledger(args.ledger)
    engine = build_engine(args.devices, args.policy, args.observations, ledger)
    statuses = engine.statuses(args.at)
    if args.json:
        _print_json([
            {
                **asdict(s),
                "state": s.state.value,
                "flush_verdict": (
                    asdict(s.flush_verdict) if s.flush_verdict else None
                ),
            }
            for s in statuses
        ])
        return 0
    for s in statuses:
        print(f"[{s.unit}] 支路={s.branch} 状态={STATE_LABEL[s.state]}")
        print(f"    滤芯={s.filter_serial or '未报告'} 型号={s.filter_type or '-'} "
              f"合格证书={'有' if s.approved else '无'} 分表={'有' if s.local_meter else '无'}")
        print(f"    说明：{s.detail}")
        if s.flush_verdict:
            v = s.flush_verdict
            print(f"    冲洗会话 {v.operation}：{v.state} | {v.reason}")
            print(f"        可证明 {v.guaranteed_l:.2f}L / 要求 {v.required_l:g}L，"
                  f"缺证 {v.ambiguous_l:.2f}L，证据 seq={v.evidence_seqs}")
    return 0


def cmd_verdicts(args) -> int:
    ledger = Ledger(args.ledger)
    engine = build_engine(args.devices, args.policy, args.observations, ledger)
    verdicts = engine.flush_verdicts()
    if args.json:
        _print_json([asdict(v) for v in verdicts])
        return 0
    for v in verdicts:
        print(f"[{v.unit}] 操作 {v.operation}（滤芯轮次 {v.epoch}）-> {v.state}")
        print(f"    {v.reason}")
        print(f"    可证明 {v.guaranteed_l:.2f}L / 要求 {v.required_l:g}L，"
              f"缺证 {v.ambiguous_l:.2f}L")
        for w in v.windows:
            print(f"    窗口 {w.start:g}-{w.end:g}s（{w.continuous_s:g}s）"
                  f" 排水证据 seq={w.drain_seq} 阀位 seq={list(w.valve_seqs)}")
        print(f"    证据 seq={v.evidence_seqs}")
    return 0


def cmd_request(args) -> int:
    ledger = Ledger(args.ledger)
    engine = build_engine(args.devices, args.policy, args.observations, ledger)
    decision = engine.decide(
        at=args.at, unit=args.unit, action=args.action, ref=args.ref,
        until=args.until, epoch=args.epoch,
    )
    ledger.append(decision)

    # 已受理时把指令送回放通道；回放端只回执 received-only，不代表物理生效。
    if decision.outcome is DecisionOutcome.ACCEPTED and args.url:
        client = ReplayClient(args.url)
        client.send_intent(
            args.unit, args.ref,
            "flush-drain" if args.action == "flush" else "serve-customer",
        )

    if args.json:
        _print_json({**asdict(decision), "outcome": decision.outcome.value})
    else:
        print(f"{OUTCOME_LABEL[decision.outcome]}：{decision.reason}")
        if decision.evidence_seqs:
            print(f"证据 seq={list(decision.evidence_seqs)}")
    # 缓办/拒绝仍以非零退出，便于脚本编排。
    return 0 if decision.outcome in (
        DecisionOutcome.ACCEPTED, DecisionOutcome.DUPLICATE
    ) else 1


def cmd_history(args) -> int:
    ledger = Ledger(args.ledger)
    records = ledger.history(args.unit)
    if args.json:
        _print_json(records)
        return 0
    if not records:
        print("台账为空")
    for r in records:
        line = (f"t={r['at']:g} [{r['unit']}] {r['action']} {r['ref']} "
                f"-> {OUTCOME_LABEL[DecisionOutcome(r['outcome'])]}")
        print(line)
        print(f"    {r['reason']}")
    return 0


def cmd_sync(args) -> int:
    client = ReplayClient(args.url)
    devices = client.devices()
    rows = client.observations()
    args.cache.parent.mkdir(parents=True, exist_ok=True)
    with args.cache.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"已同步 {len(devices)} 个设备来源、{len(rows)} 条观测到 {args.cache}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="饮水台冲洗证据与供水办理")
    parser.add_argument("--devices", type=Path, default=ROOT / "devices.json")
    parser.add_argument("--policy", type=Path, default=ROOT / "policy.json")
    parser.add_argument("--observations", type=Path, default=ROOT / "observations.ndjson")
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="查询各台面能否继续供水")
    p_status.add_argument("--at", type=float, default=None, help="按物理时刻历史回查")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=cmd_status)

    p_verdict = sub.add_parser("verdicts", help="列出全部冲洗会话的证据核算")
    p_verdict.add_argument("--json", action="store_true")
    p_verdict.set_defaults(func=cmd_verdicts)

    p_req = sub.add_parser("request", help="站员申请优先供水或冲洗")
    p_req.add_argument("--unit", required=True)
    p_req.add_argument("--action", choices=["serve", "flush"], required=True)
    p_req.add_argument("--ref", required=True, help="本次操作的唯一编号")
    p_req.add_argument("--at", type=float, default=0.0)
    p_req.add_argument("--until", type=float, default=None, help="供水合同截止时刻")
    p_req.add_argument("--epoch", type=int, default=None, help="冲洗申请绑定的滤芯轮次")
    p_req.add_argument("--url", default=None, help="受理后转发到回放端的地址")
    p_req.add_argument("--json", action="store_true")
    p_req.set_defaults(func=cmd_request)

    p_hist = sub.add_parser("history", help="回查站员办理台账")
    p_hist.add_argument("--unit", default=None)
    p_hist.add_argument("--json", action="store_true")
    p_hist.set_defaults(func=cmd_history)

    p_sync = sub.add_parser("sync", help="从回放端拉取最新设备表与观测")
    p_sync.add_argument("--url", required=True)
    p_sync.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    p_sync.set_defaults(func=cmd_sync)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except FileNotFoundError as exc:
        print(f"资料缺失：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
