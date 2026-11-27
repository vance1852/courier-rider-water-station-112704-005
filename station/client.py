"""回放端 HTTP 客户端（仅回环地址，标准库实现）。

回放端的 POST /intents 只表示通道收到命令（received-only），
真正的物理效果仍以后续原始观测为准，所以客户端不在此替设备编造结果。
"""

from __future__ import annotations

import json
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class ReplayClient:
    def __init__(self, base_url: str, timeout: float = 5.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _get(self, path: str, query: dict | None = None):
        url = self.base_url + path
        if query:
            url += "?" + urlencode(query)
        with urlopen(url, timeout=self.timeout) as response:
            return json.load(response)

    def devices(self) -> dict:
        return self._get("/devices")

    def observations(self, after: int = 0, limit: int = 100) -> list[dict]:
        """翻页拉取游标之后的全部观测。"""
        items: list[dict] = []
        while True:
            page = self._get("/observations", {"after": after, "limit": limit})
            batch = page["items"]
            if not batch:
                break
            items.extend(batch)
            after = page["cursor"]
            if len(batch) < limit:
                break
        return items

    def send_intent(self, device: str, intent_id: str, action: str) -> dict:
        body = json.dumps(
            {"device": device, "id": intent_id, "action": action},
            ensure_ascii=False,
        ).encode("utf-8")
        request = Request(
            self.base_url + "/intents", data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        with urlopen(request, timeout=self.timeout) as response:
            return json.load(response)
