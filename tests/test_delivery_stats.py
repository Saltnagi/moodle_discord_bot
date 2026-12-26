"""配信記録（日次集計）と90日生ログ削除のテスト。"""

import datetime
from zoneinfo import ZoneInfo

import database

JST = ZoneInfo("Asia/Tokyo")


def test_delivery_stats_and_cleanup(tmp_path, monkeypatch):
    db_file = str(tmp_path / "test_stats.db")
    monkeypatch.setattr(database, "DB_FILE", db_file)
    database.init_db()

    now = datetime.datetime(2026, 12, 26, 12, 0, tzinfo=JST)
    database.record_delivery("digest", True, now)
    database.record_delivery("digest", True, now)
    database.record_delivery("digest", False, now)

    stats = database.get_delivery_stats(30)
    assert stats["ok"] == 2
    assert stats["ng"] == 1
    assert stats["total"] == 3
    assert abs(stats["rate"] - 66.666) < 0.1

    # 研究用生ログ（90日超）の削除と日次集計の保持
    old_ts = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=91)).isoformat()
    new_ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
    database.insert_research_event(old_ts, "pid1", "line", "notify_sent", "{}")
    database.insert_research_event(new_ts, "pid2", "line", "notify_sent", "{}")

    deleted = database.cleanup_old_research_events(90)
    assert deleted == 1
    # 日次集計は残っていること
    assert database.get_delivery_stats(30)["total"] == 3
