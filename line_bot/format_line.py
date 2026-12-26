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

    # 日付ごとにグループ化
    day_groups: list = []
    last_day = None
    for ev in ordered:
        when = ev.due_at(now) or ev.start
        day = when.date()
        block = format_single_event(ev, now, is_new=ev.key in new_keys)
        if day != last_day:
            heading = date_heading(when, now)
            day_groups.append([f"{heading}\n{block}"])
            last_day = day
        else:
            day_groups[-1].append(block)

    day_texts = ["\n\n".join(g) for g in day_groups]
    if header and day_texts:
        day_texts[0] = f"{header}\n\n{day_texts[0]}"

    max_bubbles = settings.MAX_BUBBLES_PER_REQUEST
    if len(day_texts) <= max_bubbles and all(len(t) <= limit for t in day_texts):
        return day_texts

    chunks: list = []
    cur: list = []
    cur_len = 0
    for idx, dt_text in enumerate(day_texts):
        if len(dt_text) > limit:
            if cur:
                chunks.append("\n\n".join(cur))
                cur, cur_len = [], 0
            parts = dt_text.split("\n\n")
            heading_line = parts[0].split("\n")[0] if parts else ""
            for p_idx, part in enumerate(parts):
                part = part[:limit]
                if cur and cur_len + 2 + len(part) > limit:
                    chunks.append("\n\n".join(cur))
                    cur, cur_len = [], 0
                    if heading_line and not part.startswith(heading_line):
                        part = f"{heading_line}\n{part}"[:limit]
                cur.append(part)
                cur_len += len(part) + (2 if len(cur) > 1 else 0)
            continue

        remaining_days = len(day_texts) - idx
        remaining_slots = max_bubbles - len(chunks)
        if cur and (cur_len + 2 + len(dt_text) > limit or remaining_days <= remaining_slots - 1):
            chunks.append("\n\n".join(cur))
            cur, cur_len = [], 0
        cur.append(dt_text)
        cur_len += len(dt_text) + (2 if len(cur) > 1 else 0)

    if cur:
        chunks.append("\n\n".join(cur))
    return chunks
