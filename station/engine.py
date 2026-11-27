"""把原始观测重放成台面状态与冲洗证据的判定引擎。

证据等级（与 protocol.md 对齐）：

* valve.received 只是回执，只有 valve.actual 能证明当前出水路径；
* drain_hold.verified=false 不构成排水已核实；
* counter 按 epoch 隔离，换表后的读数与旧表无关，同一 epoch 内按模数回卷；
* 本地分表（local_meter）是该台自己的分流证据，整支路滚动计数只是共享证据；
* 两台同开、支路流量无法完全归属时，只保证扣减其他台分表后的下限，
  差额记为缺证量，不猜成冲洗量。

引擎不发命令、不修改观测，所有结论都带 seq 证据指针。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .model import (
    Decision,
    DecisionOutcome,
    FlushVerdict,
    FlushWindow,
    ServiceState,
    UnitStatus,
)


@dataclass
class _Filter:
    seq: int
    at: float
    serial: str
    type: str
    epoch: int
    approved: bool


@dataclass
class _Session:
    unit: str
    operation: str
    epoch: int
    request_seq: int
    request_at: float
    valve_seqs: list[int] = field(default_factory=list)
    actual_valves: list[tuple[float, str, int]] = field(default_factory=list)  # (时刻, 位置, seq)


def _intervals_overlap(a_start, a_end, b_start, b_end):
    return a_start < b_end and b_start < a_end


class ReplayEngine:
    def __init__(self, devices: dict, policy: dict):
        self.devices = devices
        self.policy = policy
        self.units = sorted(
            name for name, cfg in devices.items()
            if isinstance(cfg, dict) and "branch" in cfg
        )
        self.rows: list[dict] = []
        self._filters: dict[str, _Filter] = {}
        self._sessions: dict[tuple[str, str], _Session] = {}
        self._drains: dict[str, list[dict]] = {}
        self._pressures: list[dict] = []
        self._taps: list[dict] = []
        self._serves: list[dict] = []
        # 引擎自身受理的承诺（台账会在重启后以 desk 观测形式补录回来）。
        self._committed_serves: dict[tuple[str, str], dict] = {}
        self._committed_flushes: dict[tuple[str, str], int] = {}
        self._latest_at = 0.0

    # ------------------------------------------------------------------ 载入
    def load(self, rows: list[dict], cutoff: float | None = None) -> "ReplayEngine":
        """按 seq 顺序重放观测；cutoff 给出物理时刻上限，用于历史回查。

        台账补录的负序号行同样按物理时刻参与截断，避免未来的申请污染历史视图。
        """
        ordered = sorted(rows, key=lambda r: (r["seq"] >= 0, r["seq"]))
        for row in ordered:
            if cutoff is not None and self._physical_time(row) > cutoff:
                continue
            self._ingest(row)
        if ordered:
            self._latest_at = max(
                (self._physical_time(r) for r in self.rows), default=0.0
            )
        return self

    @staticmethod
    def _physical_time(row):
        # 晚到的实际阀位以 arrived 为物理时刻，at 只是记录时刻。
        if row.get("kind") == "valve" and "arrived" in row:
            return row["arrived"]
        if "at" in row:
            return row["at"]
        return row.get("until", row.get("from", 0))

    def _ingest(self, row):
        self.rows.append(row)
        kind = row["kind"]
        if kind == "filter":
            self._filters[row["device"]] = _Filter(
                seq=row["seq"], at=row["at"], serial=row["serial"],
                type=row["type"], epoch=row["epoch"],
                approved=bool(row.get("approved", False)),
            )
        elif kind == "flush" and row.get("device") == "desk":
            key = (row["unit"], row["ref"])
            self._sessions.setdefault(key, _Session(
                unit=row["unit"], operation=row["ref"],
                epoch=row["epoch"], request_seq=row["seq"], request_at=row["at"],
            ))
        elif kind == "valve":
            session = self._sessions.get((row["device"], row["operation"]))
            if session is None:
                # 阀位先于申请记录到达也不应丢证据，先建会话骨架。
                session = _Session(
                    unit=row["device"], operation=row["operation"],
                    epoch=-1, request_seq=row["seq"], request_at=self._physical_time(row),
                )
                self._sessions[(row["device"], row["operation"])] = session
            session.valve_seqs.append(row["seq"])
            if row["stage"] == "actual":
                session.actual_valves.append(
                    (self._physical_time(row), row["position"], row["seq"])
                )
        elif kind == "drain_hold":
            self._drains.setdefault(row["unit"], []).append(row)
        elif kind == "pressure":
            self._pressures.append(row)
        elif kind == "tap":
            self._taps.append(row)
        elif kind == "serve" and row.get("device") == "desk":
            self._serves.append(row)

    # ------------------------------------------------------------ 基础查询
    def filter_of(self, unit: str) -> _Filter | None:
        return self._filters.get(unit)

    def _meter_device(self, unit: str) -> str:
        return self.devices[unit]["branch"]

    def _meter_cfg(self, unit: str) -> dict:
        return self.devices[self._meter_device(unit)]

    def _pressure_low(self, start: float, end: float) -> bool:
        threshold = self.policy["min_pressure_kpa"]
        for row in self._pressures:
            if row["kpa"] < threshold and _intervals_overlap(
                start, end, row["from"], row["until"]
            ):
                return True
        return False

    def _active_serve(self, unit: str, at: float) -> dict | None:
        for row in self._serves:
            if row["unit"] == unit and row["at"] <= at < row["until"]:
                return row
        for (u, _ref), row in self._committed_serves.items():
            if u == unit and row["at"] <= at < row["until"]:
                return row
        return None

    def _flush_in_progress(self, unit: str, at: float) -> bool:
        """该台是否有冲洗会话的实际排水动作在当前时刻仍未关闭。

        晚到阀位若没有后续关闭事件，其悬挂区间在同台下一冲洗会话开始处收口，
        不能把旧会话的物理动作无限延伸、永久挡住新申请。
        """
        for session in self._sessions.values():
            if session.unit != unit:
                continue
            later = [
                s.request_at for s in self._sessions.values()
                if s.unit == unit and s.request_seq > session.request_seq
            ]
            session_end = min(later) if later else self._latest_at
            for start, end, _seqs in self._drain_position_intervals(session):
                if start <= at < min(end, session_end):
                    return True
        return False

    # ------------------------------------------------------------ 时段构造
    def _drain_position_intervals(self, session: _Session) -> list[tuple[float, float, list[int]]]:
        """该会话实际把阀置于排水位的区间（actual 才能证明路径）。"""
        timeline = sorted(session.actual_valves)
        intervals: list[tuple[float, float, list[int]]] = []
        for i, (ts, position, seq) in enumerate(timeline):
            if position != "drain":
                continue
            end = timeline[i + 1][0] if i + 1 < len(timeline) else math.inf
            if intervals and ts <= intervals[-1][1]:
                prev_start, _prev_end, seqs = intervals[-1]
                intervals[-1] = (prev_start, max(intervals[-1][1], end), seqs + [seq])
            else:
                intervals.append((ts, end, [seq]))
        return intervals

    def _verified_drain_intervals(self, unit: str) -> list[tuple[float, float, int]]:
        return [
            (row["from"], row["until"], row["seq"])
            for row in self._drains.get(unit, [])
            if row.get("verified")
        ]

    def _remove_low_pressure(self, start, end):
        """扣掉低压区间，返回压力达标的子区间列表。"""
        pieces = [(start, end)]
        for row in self._pressures:
            if row["kpa"] >= self.policy["min_pressure_kpa"]:
                continue
            clipped: list[tuple[float, float]] = []
            for p_start, p_end in pieces:
                if not _intervals_overlap(p_start, p_end, row["from"], row["until"]):
                    clipped.append((p_start, p_end))
                    continue
                if p_start < row["from"]:
                    clipped.append((p_start, row["from"]))
                if row["until"] < p_end:
                    clipped.append(row["until"], p_end)
            pieces = clipped
        return pieces

    def _flush_windows(self, session: _Session) -> list[FlushWindow]:
        """实际排水路径 ∩ 已核实排水 ∩ 压力达标 ∩ 连续时长达标。

        会话在同台下一次冲洗申请处收口：晚到的阀位报告仍归原会话，
        但不能把后续会话的排水区间拖进本次核算。
        """
        later = [
            s.request_at for s in self._sessions.values()
            if s.unit == session.unit
            and s.request_seq > session.request_seq
        ]
        session_end = min(later) if later else self._latest_at
        windows: list[FlushWindow] = []
        continuity = self.policy["flush_continuity_s"]
        for v_start, v_end, valve_seqs in self._drain_position_intervals(session):
            v_end = min(v_end, session_end)
            if v_end <= v_start:
                continue
            for d_start, d_end, drain_seq in self._verified_drain_intervals(session.unit):
                start, end = max(v_start, d_start), min(v_end, d_end, session_end)
                if end <= start:
                    continue
                for p_start, p_end in self._remove_low_pressure(start, end):
                    length = p_end - p_start
                    if length + 1e-9 < continuity:
                        continue
                    windows.append(FlushWindow(
                        start=p_start, end=p_end,
                        valve_seqs=tuple(sorted(set(valve_seqs))),
                        drain_seq=drain_seq,
                        pressure_ok=not self._pressure_low(p_start, p_end),
                        continuous_s=length,
                    ))
        # 合并重叠窗口并保留全部证据 seq，保持稳定顺序。
        windows.sort(key=lambda w: w.start)
        merged: list[FlushWindow] = []
        for window in windows:
            if merged and window.start <= merged[-1].end:
                prev = merged[-1]
                merged[-1] = FlushWindow(
                    start=prev.start,
                    end=max(prev.end, window.end),
                    valve_seqs=tuple(sorted(set(prev.valve_seqs + window.valve_seqs))),
                    drain_seq=prev.drain_seq,
                    pressure_ok=prev.pressure_ok and window.pressure_ok,
                    continuous_s=max(prev.continuous_s, window.continuous_s),
                )
            else:
                merged.append(window)
        return merged

    # ------------------------------------------------------------ 流量核算
    def _counter_samples(self, meter: str) -> dict[int, list[tuple[float, int, int]]]:
        samples: dict[int, list[tuple[float, int, int]]] = {}
        for row in self.rows:
            if row.get("kind") == "counter" and row.get("device") == meter:
                samples.setdefault(row["epoch"], []).append(
                    (row["at"], row["pulses"], row["seq"])
                )
        for epoch_rows in samples.values():
            epoch_rows.sort()
        return samples

    @staticmethod
    def _unwrapped_delta(base: int, end: int, modulus: int) -> int:
        if end >= base:
            return end - base
        # 滚动计数回卷：读数变小说明绕了一圈，而不是倒流。
        return modulus - base + end

    def _window_pulses(self, unit: str, window: FlushWindow, session: _Session):
        """返回 (可保证脉冲, 缺证脉冲, 每升脉冲数, 证据seq)。"""
        meter = self._meter_device(unit)
        cfg = self._meter_cfg(unit)
        modulus, pp_l = cfg["modulus"], cfg["pulses_per_l"]
        evidence: list[int] = list(window.valve_seqs) + [window.drain_seq]
        samples = self._counter_samples(meter)

        branch_delta = 0
        for epoch, epoch_rows in samples.items():
            base = None
            end = None
            for ts, pulses, seq in epoch_rows:
                if ts <= window.start + 1e-9:
                    base = (ts, pulses, seq)
                if window.start - 1e-9 <= ts <= window.end + 1e-9:
                    end = (ts, pulses, seq)
            # 换表后窗口内才有首个样本时，以窗口内最早读数为零基线。
            if base is None and end is not None:
                inside = [
                    (ts, pulses, seq) for ts, pulses, seq in epoch_rows
                    if window.start - 1e-9 <= ts <= window.end + 1e-9
                ]
                base = min(inside, key=lambda item: item[0])
                if base[2] == end[2]:
                    end = None
            if base is None or end is None or base[2] == end[2]:
                continue
            branch_delta += self._unwrapped_delta(base[1], end[1], modulus)
            evidence.extend([base[2], end[2]])

        # 其他台面的分表读数：重叠即全额扣减，得到归属本台的保守下限。
        other_local = 0
        own_local = 0
        for tap in self._taps:
            if not _intervals_overlap(
                window.start, window.end, tap["from"], tap["until"]
            ):
                continue
            if tap["device"] == unit:
                if tap.get("ref") == session.operation:
                    own_local += tap["local_pulses"]
            else:
                other_local += tap["local_pulses"]
            evidence.append(tap["seq"])

        if self.devices[unit].get("local_meter"):
            # 有分表的台面：自己的分流只认分表；支路余量无法归属本台时既不计入
            # 可证明量，也不算本台的缺证量（可能是同支路其他用途）。
            guaranteed = own_local
            ambiguous = 0
        else:
            guaranteed = own_local + max(0, branch_delta - other_local - own_local)
            ambiguous = min(branch_delta, other_local)
        return guaranteed, ambiguous, pp_l, sorted(set(evidence))

    # ------------------------------------------------------------ 冲洗判定
    def flush_verdicts(self) -> list[FlushVerdict]:
        # 合成骨架行（负 seq）是内部登记痕迹，对外证据只保留真实观测序号。
        # 会话按申请时刻排序，保证「最新一轮」语义稳定。
        ordered_sessions = sorted(
            self._sessions.values(), key=lambda s: (s.request_at, s.request_seq)
        )
        verdicts: list[FlushVerdict] = []
        for session in ordered_sessions:
            verdict = self._verdict_for(session)
            verdict.evidence_seqs = [s for s in verdict.evidence_seqs if s > 0]
            verdict.stale_seqs = [s for s in verdict.stale_seqs if s > 0]
            verdicts.append(verdict)
        return verdicts

    def _verdict_for(self, session: _Session) -> FlushVerdict:
        unit = session.unit
        current = self._filters.get(unit)
        evidence = [session.request_seq] + session.valve_seqs
        required_l = 0.0
        serial = current.serial if current else None
        if current:
            required_l = float(self.policy["flush_l"].get(current.type, 0))

        # 滤芯已换：旧会话的累计值不能算进新芯，会话整轮作废。
        if current is None or session.epoch != current.epoch:
            return FlushVerdict(
                unit=unit, operation=session.operation, epoch=session.epoch,
                state="stale",
                reason="冲洗会话所属滤芯轮次已被替换，旧累计值不计入新芯",
                serial=serial, required_l=required_l,
                evidence_seqs=sorted(set(evidence)),
                stale_seqs=[r["seq"] for r in self.rows
                            if r.get("kind") == "filter" and r.get("device") == unit],
            )

        windows = self._flush_windows(session)
        if not windows:
            reason = self._why_no_window(session)
            return FlushVerdict(
                unit=unit, operation=session.operation, epoch=session.epoch,
                state="unproven", reason=reason, serial=serial,
                required_l=required_l, evidence_seqs=sorted(set(evidence)),
            )

        guaranteed_pulses = ambiguous_pulses = 0
        pp_l = self._meter_cfg(unit)["pulses_per_l"]
        all_evidence = list(evidence)
        for window in windows:
            g, a, _pp, seqs = self._window_pulses(unit, window, session)
            guaranteed_pulses += g
            ambiguous_pulses += a
            all_evidence.extend(seqs)
        guaranteed_l = guaranteed_pulses / pp_l
        ambiguous_l = ambiguous_pulses / pp_l

        proven = guaranteed_l + 1e-9 >= required_l
        if proven:
            reason = f"连续受控时段内可证明冲洗 {guaranteed_l:.2f}L，达到 {required_l:g}L 要求"
        else:
            reason = (
                f"可证明冲洗仅 {guaranteed_l:.2f}L（要求 {required_l:g}L），"
                f"另有 {ambiguous_l:.2f}L 因两台同开归属缺证，需现场确认"
            )
        return FlushVerdict(
            unit=unit, operation=session.operation, epoch=session.epoch,
            state="proven" if proven else "unproven",
            reason=reason, serial=serial, required_l=required_l,
            guaranteed_l=round(guaranteed_l, 3),
            ambiguous_l=round(ambiguous_l, 3),
            windows=windows, evidence_seqs=sorted(set(all_evidence)),
        )

    def _why_no_window(self, session: _Session) -> str:
        actual = [v for v in session.actual_valves if v[1] == "drain"]
        if not actual:
            if any(s for s in session.valve_seqs):
                return "只有阀门接收回执，没有 actual 阀位证明出水路径"
            return "尚未观察到排水阀位，冲洗命令可能因低压未生效"
        verified = self._verified_drain_intervals(session.unit)
        if not verified:
            return "排水探头未给出已核实区间，管路有流量也不能充当排水已核实"
        for start, end, _seqs in self._drain_position_intervals(session):
            for d_start, d_end, _seq in verified:
                s, e = max(start, d_start), min(end, d_end)
                if e > s:
                    if self._pressure_low(s, e):
                        return "重合时段进水压力低于要求，冲洗命令无法形成有效冲洗"
                    if e - s + 1e-9 < self.policy["flush_continuity_s"]:
                        return (
                            f"连续受控时长不足 {self.policy['flush_continuity_s']}s，"
                            "证据区间被打断"
                        )
        return "排水阀位与已核实排水区间没有重合，出水路径不正确"

    # ------------------------------------------------------------ 台面状态
    def statuses(self, at: float | None = None) -> list[UnitStatus]:
        # 历史时刻回查：按物理时刻截断后重新构造一个引擎视图。
        if at is not None and at < self._latest_at:
            view = ReplayEngine(self.devices, self.policy).load(self.rows, cutoff=at)
            return view.statuses()
        return [self._status_for(unit) for unit in self.units]

    def _status_for(self, unit: str) -> UnitStatus:
        current = self._filters.get(unit)
        branch = self._meter_device(unit)
        local_meter = bool(self.devices[unit].get("local_meter"))
        verdicts = [v for v in self.flush_verdicts() if v.unit == unit]
        live_verdicts = [v for v in verdicts if v.state != "stale"]
        # 只看当前滤芯轮次：旧轮次的合格结论不能代表新芯状态。
        if current:
            current_epoch = [v for v in live_verdicts if v.epoch == current.epoch]
            live_verdicts = current_epoch
        latest = live_verdicts[-1] if live_verdicts else None
        path = self.policy.get("valid_customer_paths", {}).get(unit)

        common = dict(
            unit=unit, branch=branch,
            filter_serial=current.serial if current else None,
            filter_type=current.type if current else None,
            filter_epoch=current.epoch if current else None,
            approved=bool(current and current.approved),
            local_meter=local_meter,
            flush_verdict=latest,
            flush_required_l=(
                float(self.policy["flush_l"].get(current.type, 0)) if current else None
            ),
        )

        if current is None:
            return UnitStatus(state=ServiceState.UNKNOWN, detail="尚未报告滤芯安装", **common)
        if not path:
            return UnitStatus(
                state=ServiceState.PENDING,
                detail="政策表没有该台的合格取水路径，不能对客供水", **common,
            )

        branch_blocked = any(
            v.state == "unproven" for v in live_verdicts
            if self._meter_device(v.unit) == branch
        )

        if current.approved:
            # 合格证书台面始终可独立供水；同支路的冲洗缺证只作提示，不降级。
            detail = "滤芯带合格证书，可独立供水"
            if branch_blocked:
                detail += "；同支路另有冲洗未证实，本台供水会使对方冲洗归属缺证"
            return UnitStatus(state=ServiceState.READY, detail=detail, **common)

        if latest is None:
            return UnitStatus(
                state=ServiceState.PENDING,
                detail=f"新芯 {current.serial} 未见冲洗会话，等现场冲洗", **common,
            )
        if latest.proven:
            return UnitStatus(
                state=ServiceState.READY,
                detail=f"冲洗已核实：{latest.reason}", **common,
            )
        return UnitStatus(
            state=ServiceState.PENDING,
            detail=f"等现场确认：{latest.reason}", **common,
        )

    # ------------------------------------------------------------ 站员决策
    def decide(self, at: float, unit: str, action: str, ref: str,
               until: float | None = None, epoch: int | None = None) -> Decision:
        if unit not in self.units:
            return self._reject(at, unit, action, ref, until, epoch, "设备表中没有该台面")
        if action == "serve":
            return self._decide_serve(at, unit, ref, until)
        if action == "flush":
            return self._decide_flush(at, unit, ref, epoch)
        return self._reject(at, unit, action, ref, until, epoch, f"未知动作 {action}")

    def _decide_serve(self, at, unit, ref, until):
        for row in self._serves:
            if row["unit"] == unit and row["ref"] == ref:
                return Decision(
                    at, unit, "serve", ref, DecisionOutcome.DUPLICATE,
                    f"供水合同 {ref} 已承诺至 {row['until']}", (row["seq"],),
                    until=row["until"],
                )
        if (unit, ref) in self._committed_serves:
            row = self._committed_serves[(unit, ref)]
            return Decision(
                at, unit, "serve", ref, DecisionOutcome.DUPLICATE,
                f"供水合同 {ref} 已在本会话承诺至 {row['until']}",
                until=row["until"],
            )
        active = self._active_serve(unit, at)
        if active:
            return Decision(
                at, unit, "serve", ref, DecisionOutcome.DUPLICATE,
                f"该台已有生效供水 {active['ref']}，不重复开阀", (active["seq"],),
                until=active["until"],
            )
        status = self._status_for(unit)
        if status.state in (ServiceState.PENDING, ServiceState.UNKNOWN):
            return Decision(
                at, unit, "serve", ref, DecisionOutcome.DEFERRED,
                f"暂不能供水：{status.detail}",
                tuple(status.flush_verdict.evidence_seqs) if status.flush_verdict else (),
                until=until,
            )
        if self._pressure_low(at, at + 1):
            return Decision(
                at, unit, "serve", ref, DecisionOutcome.DEFERRED,
                f"进水压力低于 {self.policy['min_pressure_kpa']}kPa，先等压力恢复",
                until=until,
            )
        decision = Decision(
            at, unit, "serve", ref, DecisionOutcome.ACCEPTED,
            f"已承诺供水（路径 {self.policy['valid_customer_paths'][unit]}）",
            until=until,
        )
        self._committed_serves[(unit, ref)] = {
            "ref": ref, "at": at, "until": until if until is not None else at,
        }
        return decision

    def _decide_flush(self, at, unit, ref, epoch):
        current = self._filters.get(unit)
        if current is None:
            return self._reject(at, unit, "flush", ref, None, epoch, "该台尚未安装滤芯")
        if epoch is not None and epoch != current.epoch:
            return Decision(
                at, unit, "flush", ref, DecisionOutcome.STALE,
                f"申请指向滤芯轮次 {epoch}，当前为 {current.epoch}，请按新芯重新申请",
                (current.seq,), epoch=epoch,
            )
        existing = self._sessions.get((unit, ref))
        if existing is not None:
            verdict = self._verdict_for(existing)
            evidence = tuple(s for s in verdict.evidence_seqs if s > 0)
            if verdict.proven:
                return Decision(
                    at, unit, "flush", ref, DecisionOutcome.DUPLICATE,
                    f"操作 {ref} 已有合格冲洗证据，不重发开阀重复计数",
                    evidence, epoch=current.epoch,
                )
            if self._flush_in_progress(unit, at):
                return Decision(
                    at, unit, "flush", ref, DecisionOutcome.DEFERRED,
                    f"该台冲洗 {verdict.operation} 正在进行，同一次物理动作不重复开阀",
                    evidence, epoch=current.epoch,
                )
            return Decision(
                at, unit, "flush", ref, DecisionOutcome.DUPLICATE,
                f"操作 {ref} 已登记且尚未证实：{verdict.reason}",
                evidence, epoch=current.epoch,
            )
        if self._active_serve(unit, at):
            serve = self._active_serve(unit, at)
            return Decision(
                at, unit, "flush", ref, DecisionOutcome.DEFERRED,
                f"该台供水合同 {serve['ref']} 生效中，先安排停供再冲洗",
                (serve.get("seq", 0),) if serve.get("seq") else (),
                epoch=current.epoch,
            )
        if self._flush_in_progress(unit, at):
            return Decision(
                at, unit, "flush", ref, DecisionOutcome.DEFERRED,
                "该台已有冲洗会话正在进行，待其结束后再登记新申请",
                epoch=current.epoch,
            )
        if self._pressure_low(at, at + 1):
            return Decision(
                at, unit, "flush", ref, DecisionOutcome.DEFERRED,
                f"进水压力低于 {self.policy['min_pressure_kpa']}kPa，"
                "此刻开阀可能一直没有效果",
                epoch=current.epoch,
            )
        decision = Decision(
            at, unit, "flush", ref, DecisionOutcome.ACCEPTED,
            f"冲洗申请已登记（滤芯 {current.serial}，要求 "
            f"{self.policy['flush_l'].get(current.type, 0)}L）",
            (current.seq,), epoch=current.epoch,
        )
        # 在引擎内登记会话骨架，同一 ref 再提即按重复处理。
        self._sessions.setdefault((unit, ref), _Session(
            unit=unit, operation=ref, epoch=current.epoch,
            request_seq=-(len(self._committed_flushes) + 1), request_at=at,
        ))
        self._committed_flushes[(unit, ref)] = current.epoch
        return decision

    @staticmethod
    def _reject(at, unit, action, ref, until, epoch, reason):
        return Decision(at, unit, action, ref, DecisionOutcome.REJECTED, reason,
                        until=until, epoch=epoch)
