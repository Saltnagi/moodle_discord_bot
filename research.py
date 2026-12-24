import datetime
import hashlib
import hmac
import json
import logging
import statistics
from collections import Counter
from datetime import timezone
from typing import Any, Optional

import config
import database

log = logging.getLogger(__name__)

# event_type ごとの許可キーと型（これ以外のキーは破棄し、URL・予定名・個人情報を混入させない）
_EVENT_ALLOWLIST: dict[str, dict[str, Any]] = {
    "register": {"first": bool},
    "unregister": {},
    "command": {"name": str, "sub": (str, type(None))},
    "settings_change": {"kind": str, "count_after": (int, type(None))},
    "notify_sent": {"kind": str, "n_events": int, "n_action": int, "ok": bool, "error": (str, type(None))},
    "submit_mark": {"n_items": int, "hours_before_due": list},
    "submit_unmark": {"n_items": int},
    "url_invalid": {},
    "url_recovered": {},
    "survey_sent": {"key": str},
    "consent_change": {"status": str},
}


def compute_pid(user_id: int, salt: Optional[str] = None) -> str:
    """HMAC-SHA256(PSEUDONYM_SALT, str(user_id)) の先頭32文字（16進）"""
    s = config.PSEUDONYM_SALT if salt is None else salt
    return hmac.new(s.encode("utf-8"), str(user_id).encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def is_user_agreed(user_id: int) -> bool:
    """研究モードが有効かつ、現行バージョンで同意済みならTrue"""
    if not config.RESEARCH_MODE_ENABLED:
        return False
    row = database.get_research_consent(user_id)
    if not row:
        return False
    return row["status"] == "agreed" and row["version"] == config.RESEARCH_CONSENT_VERSION


def _sanitize_detail(event_type: str, detail: dict) -> dict:
    schema = _EVENT_ALLOWLIST.get(event_type)
    if schema is None:
        return {}
    clean: dict[str, Any] = {}
    for k, expected_type in schema.items():
        if k not in detail:
            continue
        val = detail[k]
        if expected_type is int and isinstance(val, bool):
            continue
        if isinstance(val, expected_type):
            if k == "hours_before_due":
                clean[k] = [int(x) for x in val if isinstance(x, (int, float)) and not isinstance(x, bool)]
            else:
                clean[k] = val
    return clean


def record_event(user_id: int, event_type: str, **detail: Any) -> bool:
    """研究用イベントを記録する。条件未達・例外時は記録せずFalseを返し、通常処理を止めない。"""
    try:
        if event_type not in _EVENT_ALLOWLIST:
            return False
        if not is_user_agreed(user_id):
            return False
        pid = compute_pid(user_id)
        ts_utc = datetime.datetime.now(timezone.utc).strftime(database._TS)
        clean_detail = _sanitize_detail(event_type, detail)
        database.insert_research_event(
            ts_utc=ts_utc,
            pid=pid,
            platform=config.RESEARCH_PLATFORM,
            event_type=event_type,
            detail_json=json.dumps(clean_detail, ensure_ascii=False),
        )
        return True
    except Exception as e:
        log.warning("研究イベント記録に失敗 (%s): %s", event_type, type(e).__name__)
        return False


def compute_stats(now_utc: Optional[datetime.datetime] = None) -> dict:
    """/管理 統計 と tools/stats.py で共用する集計ロジック"""
    if now_utc is None:
        now_utc = datetime.datetime.now(timezone.utc)
    now_utc = now_utc.astimezone(timezone.utc)
    cutoff_7d = (now_utc - datetime.timedelta(days=7)).strftime(database._TS)

    with database._connect() as conn:
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        agreed_rows = conn.execute(
            "SELECT user_id, decided_at FROM research_consent WHERE status = 'agreed'"
        ).fetchall()
        agreed_users = len(agreed_rows)

        # 継続率用: 現在usersにいる人 & user_healthで無効通知済み(notified_at IS NOT NULL)でない人
        active_url_users = {
            r[0]
            for r in conn.execute(
                """
                SELECT u.user_id FROM users u
                LEFT JOIN user_health h ON u.user_id = h.user_id
                WHERE h.notified_at IS NULL
                """
            ).fetchall()
        }

        retention = {}
        for days in (7, 14, 28):
            eligible = 0
            retained = 0
            for uid, decided_str in agreed_rows:
                try:
                    decided_dt = datetime.datetime.strptime(decided_str, database._TS).replace(tzinfo=timezone.utc)
                except Exception:
                    continue
                if (now_utc - decided_dt) >= datetime.timedelta(days=days):
                    eligible += 1
                    if uid in active_url_users:
                        retained += 1
            retention[days] = {"eligible": eligible, "retained": retained}

        event_rows = conn.execute(
            "SELECT ts_utc, pid, event_type, detail FROM events"
        ).fetchall()

    active_7d_pids = set()
    cmd_all: Counter = Counter()
    cmd_7d: Counter = Counter()
    submit_count = 0
    hours_before_list: list[int] = []
    notify_7d_ok = 0
    notify_7d_fail = 0
    settings_counts: Counter = Counter()

    for ts_utc, pid, ev_type, detail_raw in event_rows:
        try:
            d = json.loads(detail_raw) if detail_raw else {}
        except Exception:
            d = {}
        is_7d = ts_utc >= cutoff_7d

        if is_7d and ev_type in ("command", "submit_mark"):
            active_7d_pids.add(pid)

        if ev_type == "command":
            name = d.get("name", "?")
            cmd_all[name] += 1
            if is_7d:
                cmd_7d[name] += 1
        elif ev_type == "submit_mark":
            submit_count += int(d.get("n_items", 1))
            for h in d.get("hours_before_due", []):
                if isinstance(h, (int, float)):
                    hours_before_list.append(int(h))
        elif ev_type == "notify_sent" and is_7d:
            if d.get("ok"):
                notify_7d_ok += 1
            else:
                notify_7d_fail += 1
        elif ev_type == "settings_change":
            kind = d.get("kind", "?")
            settings_counts[kind] += 1

    notify_7d_total = notify_7d_ok + notify_7d_fail
    notify_success_rate = (notify_7d_ok / notify_7d_total * 100.0) if notify_7d_total > 0 else None
    median_hours = statistics.median(hours_before_list) if hours_before_list else None

    return {
        "total_users": total_users,
        "agreed_users": agreed_users,
        "active_7d": len(active_7d_pids),
        "retention": retention,
        "cmd_7d": dict(cmd_7d),
        "cmd_all": dict(cmd_all),
        "submit_count": submit_count,
        "median_hours_before_due": median_hours,
        "notify_7d_ok": notify_7d_ok,
        "notify_7d_fail": notify_7d_fail,
        "notify_success_rate": notify_success_rate,
        "settings_counts": dict(settings_counts),
    }


def format_stats_text(stats: dict) -> str:
    """統計結果を見やすいテキストに整形する"""
    lines = [
        "【研究・運用統計】",
        f"・登録者数: __{stats['total_users']}__ 人（うち研究同意: __{stats['agreed_users']}__ 人）",
        f"・直近__7__日のアクティブ人数: __{stats['active_7d']}__ 人",
        "",
        "【継続率（同意者のうちURL有効で継続中）】",
    ]
    for days in (7, 14, 28):
        r = stats["retention"][days]
        if r["eligible"] > 0:
            pct = r["retained"] / r["eligible"] * 100.0
            lines.append(f"・__{days}__ 日継続率: __{pct:.1f}__%（{r['retained']}/{r['eligible']}人）")
        else:
            lines.append(f"・__{days}__ 日継続率: 対象なし（0人）")

    lines.append("")
    lines.append("【通知送信（直近7日）】")
    if stats["notify_success_rate"] is not None:
        lines.append(
            f"・成功率: __{stats['notify_success_rate']:.1f}__%（成功 __{stats['notify_7d_ok']}__ / 失敗 __{stats['notify_7d_fail']}__）"
        )
    else:
        lines.append("・送信記録なし")

    lines.append("")
    lines.append("【提出済み操作】")
    med = stats["median_hours_before_due"]
    med_str = f"中央値 __{med:.1f}__ 時間前" if med is not None else "データなし"
    lines.append(f"・操作件数: __{stats['submit_count']}__ 件（期限の {med_str}）")

    lines.append("")
    lines.append("【コマンド使用回数（直近7日 / 全期間）】")
    all_cmds = sorted(stats["cmd_all"].keys())
    if all_cmds:
        for name in all_cmds:
            lines.append(f"・/{name}: __{stats['cmd_7d'].get(name, 0)}__ / __{stats['cmd_all'][name]}__")
    else:
        lines.append("・記録なし")

    lines.append("")
    lines.append("【設定変更回数（種類別）】")
    if stats["settings_counts"]:
        for k, v in sorted(stats["settings_counts"].items()):
            lines.append(f"・{k}: __{v}__ 回")
    else:
        lines.append("・記録なし")

    lines.extend([
        "",
        "【各項目の定義】",
        "・アクティブ: 同意者のうち直近7日にコマンドまたは提出済み操作を行った人数",
        "・継続率: 同意日からN日以上経過した人のうち未解除かつURL有効な割合",
    ])
    return "\n".join(lines)
