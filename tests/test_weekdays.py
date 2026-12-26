"""DM抑制（日本時間の平日5日）のテスト。"""

import datetime
from zoneinfo import ZoneInfo

import database

JST = ZoneInfo("Asia/Tokyo")


def test_add_weekdays_jst_friday():
    # 2026-12-25 (金) 10:00 JST -> 土日をスキップして 5平日後は 2027-01-01 (金) 10:00 JST
    fri = datetime.datetime(2026, 12, 25, 10, 0, tzinfo=JST)
    res = database.add_weekdays_jst(fri, 5)
    assert res == datetime.datetime(2027, 1, 1, 10, 0, tzinfo=JST)


def test_add_weekdays_jst_saturday():
    # 2026-12-26 (土) 15:30 JST -> 日をスキップし、月〜金の5平日後は 2027-01-01 (金) 15:30 JST
    sat = datetime.datetime(2026, 12, 26, 15, 30, tzinfo=JST)
    res = database.add_weekdays_jst(sat, 5)
    assert res == datetime.datetime(2027, 1, 1, 15, 30, tzinfo=JST)
