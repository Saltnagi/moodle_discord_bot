from datetime import timedelta

from line_bot import format_line
from conftest import NOW, make_event


def test_chunks_fit_limit_and_keep_all_events():
    events = [make_event(f"e{i}", f"「課題{i}」の提出期限" + "あ" * 80, NOW + timedelta(hours=1 + i % 3), course="授業") for i in range(120)]
    chunks = format_line.format_events(events, NOW, header="【テスト】", limit=1000)
    assert len(chunks) > 1
    assert all(len(c) <= 1000 for c in chunks)
    joined = "\n".join(chunks)
    assert all(f"「課題{i}」" in joined for i in range(120))
    assert chunks[0].startswith("【テスト】")


def test_heading_repeated_when_a_day_is_split():
    events = [make_event(f"e{i}", "x" * 150, NOW + timedelta(hours=2)) for i in range(10)]
    chunks = format_line.format_events(events, NOW, limit=500)
    assert len(chunks) > 1 and all(c.lstrip().startswith("■ 12/18(金)") for c in chunks)


def test_new_mark_and_no_discord_markup():
    ev = make_event("e1", "課題", NOW + timedelta(hours=30))
    text = format_line.format_events([ev], NOW, new_keys=frozenset({ev.key}))[0]
    assert "【新】" in text and "あと1日" in text and "__" not in text and "**" not in text


def test_all_day_event_and_empty():
    start = NOW.replace(hour=0, minute=0) + timedelta(days=1)
    ev = make_event("e1", "終日の予定", start, all_day=True)
    assert "終日の予定" in format_line.format_events([ev], NOW)[0]
    assert format_line.format_events([], NOW) == []


@pytest.mark.asyncio
async def test_format_events_splits_by_date_up_to_5_bubbles(tmp_path, monkeypatch):
    import datetime
    from zoneinfo import ZoneInfo
    import moodle
    from line_bot import format_line, jobs, store

    jst = ZoneInfo("Asia/Tokyo")
    now = datetime.datetime(2026, 12, 26, 9, 0, tzinfo=jst)
    events = [
        moodle.MoodleEvent(
            uid=f"u{i}",
            summary=f"課題{i}",
            start=now + datetime.timedelta(days=i + 1),
            end=now + datetime.timedelta(days=i + 1, hours=1),
            description="",
            course_name=f"科目{i}",
        )
        for i in range(6)
    ]
    chunks = format_line.format_events(events, now)
    assert 1 <= len(chunks) <= 5
    # 予定の途中で切れていないこと
    for i in range(6):
        assert any(f"課題{i}" in c for c in chunks)
