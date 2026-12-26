"""カレンダーURLの暗号化・復号・伏字ユーティリティ。"""

import os
import re
from cryptography.fernet import Fernet, InvalidToken

ENC_PREFIX = "enc:v1:"
_URL_PATTERN = re.compile(r"https?://[^\s'\"<>]+")


def get_fernet() -> Fernet:
    """環境変数 URL_ENCRYPTION_KEY から Fernet インスタンスを返す。未設定・不正時は RuntimeError。"""
    key = os.environ.get("URL_ENCRYPTION_KEY", "").strip()
    if not key:
        raise RuntimeError("URL_ENCRYPTION_KEY が設定されていません。")
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, TypeError) as e:
        raise RuntimeError("URL_ENCRYPTION_KEY の形式が不正です。") from e


def require_encryption_key() -> None:
    """起動時に暗号鍵の妥当性を検証する。"""
    get_fernet()


def encrypt_url(url: str) -> str:
    """URL を enc:v1: プレフィックス付きで暗号化する。既に暗号化済みならそのまま返す。"""
    if not url or url.startswith(ENC_PREFIX):
        return url
    token = get_fernet().encrypt(url.encode("utf-8")).decode("ascii")
    return f"{ENC_PREFIX}{token}"


def decrypt_url(stored: str) -> str:
    """enc:v1: プレフィックス付きの暗号文を復号する。平文ならそのまま返す。"""
    if not stored or not stored.startswith(ENC_PREFIX):
        return stored
    token = stored[len(ENC_PREFIX) :].encode("ascii")
    try:
        return get_fernet().decrypt(token).decode("utf-8")
    except InvalidToken as e:
        raise RuntimeError("カレンダーURLの復号に失敗しました（鍵が一致しません）。") from e


def mask_url(text: str) -> str:
    """文字列中の http:// または https:// URL 全体を伏字にする。"""
    if not isinstance(text, str):
        return str(text)
    return _URL_PATTERN.sub("[REDACTED_URL]", text)
