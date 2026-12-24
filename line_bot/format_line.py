"""LINE用の通知文の整形。LINEのテキストにはMarkdownがないので、下線や太字は使わない。

LINEは「1通あたり最大5000文字」。通数がそのまま送信数（課金）になるので、
できるだけ少ない通数にまとめる（既定: 4800文字までを1通に詰める）。
"""
import datetime
from collections import OrderedDict
from typing import Iterable, Optional

import moodle
from line_bot import settings


def remaining_text(remaining: datetime.timedelta) -> str:
    secs = max(0, int(remaining.total_seconds()))
    if secs < 3600:
        return f"あと{max(1, secs // 60)}分"
    if secs < 86400:
        return f"あと{max(1, secs // 3600)}時間"
    return f"あと{max(1, secs // 86400)}日"


def date_heading(dt: datetime.datetime, now: datetime.datetime) -> str:
    wd = moodle.WEEKDAYS[dt.weekday()]
    date_str = f"{dt.month}/{dt.day}" if dt.year == now.year else f"{dt.year}/{dt.month}/{dt.day}"
    return f"■ {date_str}({wd})"


def format_single_event(ev: "moodle.MoodleEvent", now: datetime.datetime, is_new: bool = False) -> str:
    """例:
    🔴 23:59（あと5時間）【新】
    【情報工学基礎】
    　課題1 提出
    """
    due = ev.due_at(now)
    if ev.all_day:
        days_diff = (ev.start.date() - now.date()).days
        head = moodle.urgency_mark(datetime.timedelta(days=days_diff))
    else:
        target = due if due is not None else ev.start
        rem = target - now
        head = f"{moodle.urgency_mark(rem)} {target:%H:%M}（{remaining_text(rem)}）"
    if is_new:
        head += " 【新】"
    lines = [head]
    if ev.course:
        lines.append(f"【{ev.course}】")
    lines.append(f"　{ev.summary}")
    return "\n".join(lines)


def format_events(
    events: Iterable["moodle.MoodleEvent"],
    now: datetime.datetime,
    header: Optional[str] = None,
    limit: Optional[int] = None,
    new_keys: frozenset = frozenset(),
) -> list:
    """予定を日付ごとにまとめ、1通の文字数上限に収まるよう分割して返す（空なら空リスト）。"""
    limit = limit or settings.MAX_BUBBLE_CHARS
    ordered = sorted(events, key=lambda e: e.due_at(now) or e.start)
    if not ordered:
        return []

    chunks: list = []
    cur: list = [header] if header else []
    cur_len = len(header) if header else 0
    last_day = None

    for ev in ordered:
        when = ev.due_at(now) or ev.start
        day = when.date()
        heading = date_heading(when, now)
        block = format_single_event(ev, now, is_new=ev.key in new_keys)
        text = f"{heading}\n{block}" if day != last_day else block
        text = text[:limit]  # 1件だけで上限を超えることは通常ない（念のため）

        if cur and cur_len + 2 + len(text) > limit:
            chunks.append("\n\n".join(cur))
            cur, cur_len = [], 0
            if day == last_day:  # 同じ日の途中で分かれたら、新しい通の先頭に日付を付け直す
                text = f"{heading}\n{block}"[:limit]
        cur.append(text)
        cur_len += len(text) + (2 if len(cur) > 1 else 0)
        last_day = day

    if cur:
        chunks.append("\n\n".join(cur))
    return chunks
