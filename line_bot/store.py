"""LINE版専用のテーブルと操作。基本のテーブルは既存の database.py（user_id は整数）をそのまま使う。

LINEのユーザーID（"U" + 32桁の英数字）は、内部の整数ID（uid）に対応づけて、既存の関数に渡す。
"""
import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import database
import url_crypto
from database import _connect  # 既存の接続ヘルパー（commit/rollback/close を担う）

JST = ZoneInfo("Asia/Tokyo")
_TS = "%Y-%m-%dT%H:%M:%S"


def month_key(now: datetime.datetime) -> str:
    return now.astimezone(JST).strftime("%Y-%m")


def ensure_schema() -> None:
    with _connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS line_users (
                uid          INTEGER PRIMARY KEY AUTOINCREMENT,
                line_user_id TEXT    NOT NULL UNIQUE,
                following    INTEGER NOT NULL DEFAULT 1,
                created_at   TEXT    NOT NULL
            )
        """)
        # 月ごと・種類ごとの送信数（Pushで消費した通数）
        conn.execute("""
            CREATE TABLE IF NOT EXISTS line_push_log (
                month TEXT    NOT NULL,
                kind  TEXT    NOT NULL,
                n     INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (month, kind)
            )
        """)
        # 「解除する」の確認待ちなど、短時間だけ覚えておく状態
        conn.execute("""
            CREATE TABLE IF NOT EXISTS line_state (
                uid        INTEGER PRIMARY KEY,
                state      TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
        """)


# --- ユーザー ---
def get_or_create_uid(line_user_id: str, now: datetime.datetime) -> int:
    with _connect() as conn:
        row = conn.execute(
            "SELECT uid FROM line_users WHERE line_user_id = ?", (line_user_id,)
        ).fetchone()
        if row:
            return row[0]
        cur = conn.execute(
            "INSERT INTO line_users (line_user_id, following, created_at) VALUES (?, 1, ?)",
            (line_user_id, now.strftime(_TS)),
        )
        return cur.lastrowid


def line_id_of(uid: int) -> Optional[str]:
    with _connect() as conn:
        row = conn.execute("SELECT line_user_id FROM line_users WHERE uid = ?", (uid,)).fetchone()
    return url_crypto.decrypt_url(row[0]) if row else None


def set_following(line_user_id: str, following: bool) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE line_users SET following = ? WHERE line_user_id = ?",
            (1 if following else 0, line_user_id),
        )


def is_following(uid: int) -> bool:
    with _connect() as conn:
        row = conn.execute("SELECT following FROM line_users WHERE uid = ?", (uid,)).fetchone()
    return bool(row and row[0])


def get_url(uid: int) -> Optional[str]:
    with _connect() as conn:
        row = conn.execute("SELECT ics_url FROM users WHERE user_id = ?", (uid,)).fetchone()
    return url_crypto.decrypt_url(row[0]) if row else None


def active_users() -> dict:
    """URL登録済みで、友だちのままのユーザー {uid: ics_url}"""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT u.user_id, u.ics_url FROM users u "
            "JOIN line_users l ON l.uid = u.user_id WHERE l.following = 1"
        ).fetchall()
    return {uid: url_crypto.decrypt_url(url) for uid, url in rows}


def counts() -> dict:
    """運用の確認用。個人を特定しない件数のみ。"""
    with _connect() as conn:
        total = conn.execute("SELECT COUNT(*) FROM line_users").fetchone()[0]
        following = conn.execute("SELECT COUNT(*) FROM line_users WHERE following = 1").fetchone()[0]
        registered = conn.execute(
            "SELECT COUNT(*) FROM users u JOIN line_users l ON l.uid = u.user_id"
        ).fetchone()[0]
    return {"friends_total": total, "following": following, "registered": registered}


# --- 送信数 ---
def add_pushed(kind: str, n: int, now: datetime.datetime) -> None:
    if n <= 0:
        return
    with _connect() as conn:
        conn.execute(
            "INSERT INTO line_push_log (month, kind, n) VALUES (?, ?, ?) "
            "ON CONFLICT(month, kind) DO UPDATE SET n = n + excluded.n",
            (month_key(now), kind, n),
        )


def month_total(now: datetime.datetime) -> int:
    with _connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(n), 0) FROM line_push_log WHERE month = ?", (month_key(now),)
        ).fetchone()
    return int(row[0])


def month_by_kind(now: datetime.datetime) -> dict:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT kind, n FROM line_push_log WHERE month = ?", (month_key(now),)
        ).fetchall()
    return {k: n for k, n in rows}


def sync_month_total(api_total: int, now: datetime.datetime) -> None:
    """LINE側の使用数が手元の記録より多ければ、差分を 'sync' として足す（手元の記録は下回らせない）。"""
    local = month_total(now)
    if api_total > local:
        add_pushed("sync", api_total - local, now)


# --- 短時間の状態 ---
def set_state(uid: int, state: str, now: datetime.datetime, ttl_min: int) -> None:
    expires = (now + datetime.timedelta(minutes=ttl_min)).strftime(_TS)
    with _connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO line_state (uid, state, expires_at) VALUES (?, ?, ?)",
            (uid, state, expires),
        )


def pop_state(uid: int, now: datetime.datetime) -> Optional[str]:
    """有効な状態があれば返して削除する。期限切れ・なしは None。"""
    with _connect() as conn:
        row = conn.execute(
            "SELECT state, expires_at FROM line_state WHERE uid = ?", (uid,)
        ).fetchone()
        if not row:
            return None
        conn.execute("DELETE FROM line_state WHERE uid = ?", (uid,))
    return row[0] if row[1] > now.strftime(_TS) else None


def clear_user(uid: int) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM line_state WHERE uid = ?", (uid,))


# --- メタ情報（1回だけ通知したい、など）---
def flag_once(key: str) -> bool:
    """初めて呼ばれたときだけ True。2回目以降は False（管理者アラートの重複防止）。"""
    if database.get_meta(key) is not None:
        return False
    database.set_meta(key, "1")
    return True
