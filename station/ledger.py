"""站员办理记录的持久化台账。

台账只追加不覆盖：每一条申请与决定都留痕，重复办理、缓办后重试都能回查。
格式与 observations.ndjson 保持一致的 NDJSON，方便和原始观测交叉核对。
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from .engine import ReplayEngine
from .model import Decision


class Ledger:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def append(self, decision: Decision) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "kind": "decision",
            **asdict(decision),
            "outcome": decision.outcome.value,
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def records(self) -> list[dict]:
        if not self.path.exists():
            return []
        return [
            json.loads(line)
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def history(self, unit: str | None = None) -> list[dict]:
        rows = self.records()
        if unit:
            rows = [r for r in rows if r["unit"] == unit]
        return rows

    def apply(self, engine: ReplayEngine) -> ReplayEngine:
        """把台账里已受理的决定作为 desk 观测补进引擎，保证重启后口径一致。"""
        synthetic = []
        for idx, record in enumerate(self.records(), start=1):
            if record["outcome"] != "accepted":
                continue
            row = {
                "seq": -idx,  # 负序号避免与真实 seq 冲突
                "device": "desk",
                "at": record["at"],
                "unit": record["unit"],
                "ref": record["ref"],
            }
            if record["action"] == "serve":
                row.update(kind="serve", until=record.get("until") or record["at"])
            else:
                row.update(kind="flush", epoch=record.get("epoch") or 0)
            synthetic.append(row)
        if synthetic:
            engine.load(synthetic)
        return engine
