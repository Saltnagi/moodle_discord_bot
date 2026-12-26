import datetime
import os
import sys
import tempfile
from zoneinfo import ZoneInfo

# config / database が読み込まれる前に、環境を整える（LINE版用のデータ置き場は一時フォルダ）
os.environ["LINE_DATA_DIR"] = tempfile.mkdtemp()
os.environ["MOODLE_ALLOWED_HOSTS"] = "moodle.example.ac.jp"
from cryptography.fernet import Fernet  # noqa: E402
os.environ.setdefault("URL_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
os.environ.pop("ADMIN_USER_ID", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

import line_bot  # noqa: E402,F401  （DATA_DIR の切り替えを先に行う）
import database  # noqa: E402
import moodle  # noqa: E402
from line_bot import settings, store  # noqa: E402
from line_bot.commands import Services  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
NOW = datetime.datetime(2026, 12, 18, 8, 30, tzinfo=JST)  # 金曜
LINE_ID = "U" + "a" * 32
VALID_URL = "https://moodle.example.ac.jp/calendar/export_execute.php?userid=1&authtoken=SECRETTOKEN&preset_what=all"


def make_event(uid, summary, start, end=None, all_day=False, course="", code="2026UCS258"):
    return moodle.MoodleEvent(
        uid=uid, summary=summary, start=start, end=end if end is not None else start,
        all_day=all_day, course=course, course_code=code,
    )


def make_result(events, total=None, upcoming=None):
    n = len(events)
    return moodle.FetchResult(events=events, total=total if total is not None else n,
                              upcoming=upcoming if upcoming is not None else n)


class FakeClient:
    def __init__(self):
        self.replies, self.pushes = [], []
        self.push_error = None
        self.limit, self.used = None, None

    def reply(self, token, messages):
        self.replies.append((token, messages))

    def push(self, to, messages):
        if self.push_error:
            raise self.push_error
        self.pushes.append((to, messages))

    def quota_limit(self):
        return self.limit

    def quota_consumption(self):
        return self.used

    def pushed_texts(self):
        return [m["text"] for _, msgs in self.pushes for m in msgs]


class Holder:
    """テスト中に「Moodleが返す予定」を差し替えるための入れ物"""

    def __init__(self):
        self.result = make_result([])
        self.error = None
        self.now = NOW


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_FILE", str(tmp_path / "t.db"))
    database.init_db()
    store.ensure_schema()
    # 設定はテストごとに既定へ戻す
    monkeypatch.setattr(settings, "NEW_EVENT_PUSH", "urgent")
    monkeypatch.setattr(settings, "URGENT_HOURS", 24)
    monkeypatch.setattr(settings, "CONDITIONAL_LATER_DIGEST", True)
    monkeypatch.setattr(settings, "MONTHLY_PUSH_LIMIT", 200)
    monkeypatch.setattr(settings, "ADMIN_LINE_USER_ID", "")
    return database


@pytest.fixture
def holder():
    return Holder()


@pytest.fixture
def client():
    return FakeClient()


@pytest.fixture
def svc(db, holder, client):
    def fetch(url, prefs, now):
        if holder.error:
            raise holder.error
        return holder.result

    return Services(client=client, fetch=fetch, now_fn=lambda: holder.now)


def register_user(line_id=LINE_ID):
    """テスト用に、登録済みのユーザーを1人作って内部IDを返す"""
    uid = store.get_or_create_uid(line_id, NOW)
    database.save_user_url(uid, VALID_URL)
    return uid
