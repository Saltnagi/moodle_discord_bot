"""LINE Messaging API の薄いクライアント。通信は同期（requests）。呼び出し側で to_thread すること。"""
import base64
import hashlib
import hmac
import logging
from typing import Optional

import requests

log = logging.getLogger(__name__)

API_BASE = "https://api.line.me/v2/bot"


class LineApiError(Exception):
    """status=0 は通信失敗。メッセージにはトークンや本文を含めない。"""

    def __init__(self, status: int, message: str):
        super().__init__(f"LINE API エラー (HTTP {status}): {message}")
        self.status = status
        self.detail = message


def verify_signature(channel_secret: str, body: bytes, signature: str) -> bool:
    """Webhook の X-Line-Signature を検証する（HMAC-SHA256 → Base64）。"""
    if not channel_secret or not signature:
        return False
    digest = hmac.new(channel_secret.encode("utf-8"), body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature)


def text_message(text: str, quick_labels: Optional[list] = None) -> dict:
    msg = {"type": "text", "text": text}
    if quick_labels:
        msg["quickReply"] = {
            "items": [
                {"type": "action", "action": {"type": "message", "label": lab[:20], "text": lab}}
                for lab in quick_labels[:13]
            ]
        }
    return msg


class LineClient:
    def __init__(self, access_token: str, timeout: float = 10.0):
        self._token = access_token
        self._timeout = timeout

    def _request(self, method: str, path: str, payload: Optional[dict] = None) -> dict:
        try:
            res = requests.request(
                method,
                f"{API_BASE}{path}",
                json=payload,
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=self._timeout,
            )
        except requests.RequestException as e:
            raise LineApiError(0, f"通信に失敗しました ({type(e).__name__})") from None
        if res.status_code >= 400:
            detail = ""
            try:
                detail = str(res.json().get("message", ""))[:200]
            except Exception:
                pass
            raise LineApiError(res.status_code, detail or "（詳細なし）")
        try:
            return res.json() if res.content else {}
        except ValueError:
            return {}

    def reply(self, reply_token: str, messages: list) -> None:
        self._request("POST", "/message/reply", {"replyToken": reply_token, "messages": messages})

    def push(self, to: str, messages: list) -> None:
        self._request("POST", "/message/push", {"to": to, "messages": messages})

    # 以下2つは、LINEの「メッセージ数の上限」と「今月の使用数」の取得（要・実機確認）
    def quota_limit(self) -> Optional[int]:
        data = self._request("GET", "/message/quota")
        if data.get("type") == "limited":
            return int(data.get("value", 0)) or None
        return None  # none = 上限なし

    def quota_consumption(self) -> Optional[int]:
        data = self._request("GET", "/message/quota/consumption")
        value = data.get("totalUsage")
        return int(value) if value is not None else None
