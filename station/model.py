"""判定结果的领域模型。

所有判定都带证据指针（观测 seq 列表），站员回查时能定位到原始记录，
而不是只看到一个结论。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class ServiceState(str, Enum):
    """台面能否继续供水。"""

    READY = "ready"          # 滤芯合格且冲洗证据充分，可供水
    LIMITED = "limited"      # 可独立供水，但同支路的冲洗证据不完整
    PENDING = "pending"      # 等现场确认（新芯冲洗未证实）
    UNKNOWN = "unknown"      # 还没有足够资料


class DecisionOutcome(str, Enum):
    """站员申请的办理结果。"""

    ACCEPTED = "accepted"    # 已受理并承诺
    DUPLICATE = "duplicate"  # 同一操作已有承诺/证据，不重复办理
    DEFERRED = "deferred"    # 条件暂时不满足，挂起等待
    REJECTED = "rejected"    # 当前条件下不能办理
    STALE = "stale"          # 引用的滤芯轮次已被替换


@dataclass(frozen=True)
class FlushWindow:
    """一段被完整证据覆盖的连续受控冲洗时段。"""

    start: float
    end: float
    valve_seqs: tuple[int, ...]
    drain_seq: int
    pressure_ok: bool
    continuous_s: float


@dataclass
class FlushVerdict:
    """一次冲洗申请（会话）的证据核算结果。"""

    unit: str
    operation: str
    epoch: int
    state: str                       # proven | unproven | stale
    reason: str
    serial: str | None = None
    required_l: float = 0.0
    guaranteed_l: float = 0.0        # 最低已能证明的冲洗量
    ambiguous_l: float = 0.0         # 有物理流量但归属仍缺证的部分
    windows: list[FlushWindow] = field(default_factory=list)
    evidence_seqs: list[int] = field(default_factory=list)
    stale_seqs: list[int] = field(default_factory=list)

    @property
    def proven(self) -> bool:
        return self.state == "proven"


@dataclass
class UnitStatus:
    """单个台面在某一时刻的可供水状态。"""

    unit: str
    branch: str
    filter_serial: str | None
    filter_type: str | None
    filter_epoch: int | None
    approved: bool
    local_meter: bool
    state: ServiceState
    flush_required_l: float | None
    flush_verdict: FlushVerdict | None
    detail: str


@dataclass(frozen=True)
class Decision:
    """站员申请的结构化答复。"""

    at: float
    unit: str
    action: str                      # serve | flush
    ref: str
    outcome: DecisionOutcome
    reason: str
    evidence_seqs: tuple[int, ...] = ()
    until: float | None = None
    epoch: int | None = None
