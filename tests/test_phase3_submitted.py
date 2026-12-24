import datetime
from datetime import timezone
from types import SimpleNamespace
import pytest

import bot
import database
import moodle


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    test_db = str(tmp_path / "moodle_bot.db")
    monkeypatch.setattr(database, "DB_FILE", test_db)
    monkeypatch.setattr(database, "DATA_DIR", str(tmp_path))
    database.init_db()
    monkeypatch.setattr(bot, "user_urls", {1001: "https://moodle.example.ac.jp/cal"})
    return test_db


@pytest.mark.parametrize(
    "summary,expected",
    [
        ("「仮想環境実習10」の提出期限", True),
        ("「実習報告10」終了", True),
        ("「実習報告11」開始", False),
        ("第11回振り返り確認テスト（必須＆出欠確認代わり） の受験可能期間の終了", True),
        ("「第11回目授業改善のためのフィードバックや質問（任意＆匿名）」終了", True),
        ("「手書きノート提出11」の提出期限", True),
        ("「小テスト」の提出期限", True),
        ("", False),
        ("出席登録", False),
        ("  「課題1」の提出期限  ", True),
    ],
)
def test_requires_action(summary, expected):
    assert moodle.requires_action(summary) is expected


def test_schema_v2_and_cleanup(isolated_db):
    assert database.get_meta("schema_version") == "3"

    now = datetime.datetime(2026, 12, 24, 10, 0, tzinfo=moodle.JST)
    old_utc = (now - datetime.timedelta(days=40)).astimezone(timezone.utc).strftime(database._TS)
    new_utc = (now + datetime.timedelta(days=5)).astimezone(timezone.utc).strftime(database._TS)

    database.mark_submitted(1001, "hash_old", "古い課題", old_utc, now_utc=now)
    database.mark_submitted(1001, "hash_new", "新しい課題", new_utc, now_utc=now)

    # 期限切れの pending_actions と有効な pending_actions
    ref_expired = database.create_pending_action(1001, "hash_exp", "期限切れ", old_utc)
    ref_valid = database.create_pending_action(1001, "hash_val", "有効", new_utc)

    # 期限切れは consume できない
    assert database.consume_pending_actions(1001, [ref_expired], now_utc=now) == 0
    # 他人の ref_id も consume できない
    assert database.consume_pending_actions(9999, [ref_valid], now_utc=now) == 0

    database.cleanup_old_records(now, retention_days=30)

    hashes = database.get_submitted_hashes(1001)
    assert "hash_old" not in hashes
    assert "hash_new" in hashes

    # 掃除後も有効な pending_actions は残っており、本人は consume できる
    assert database.consume_pending_actions(1001, [ref_valid], now_utc=now) == 1
    assert "hash_val" in database.get_submitted_hashes(1001)


@pytest.mark.asyncio
async def test_submitted_excluded_from_all_4_notifications(isolated_db, monkeypatch):
    uid = 1001
    now = datetime.datetime(2026, 12, 24, 8, 30, tzinfo=moodle.JST)

    ev_sub = moodle.MoodleEvent(
        uid="uid-submitted",
        summary="「課題1」の提出期限",
        start=now + datetime.timedelta(minutes=30),
        end=None,
        all_day=False,
        course="情報工学",
    )
    ev_open = moodle.MoodleEvent(
        uid="uid-open",
        summary="「課題2」の提出期限",
        start=now + datetime.timedelta(minutes=45),
        end=None,
        all_day=False,
        course="情報工学",
    )
    due_utc = ev_sub.start.astimezone(timezone.utc).strftime(database._TS)
    database.mark_submitted(uid, database.hash_uid(ev_sub.uid), "課題1", due_utc, now_utc=now)

    fake_result = moodle.FetchResult(events=[ev_sub, ev_open], total=2, upcoming=2)

    async def fake_fetch_health(user_id, url, prefs, n):
        return fake_result

    async def fake_fetch_manual(url, prefs, n=None):
        return fake_result

    sent_dm = []

    async def fake_deliver_chunks(user_id, chunks, n, *, last_view=None):
        sent_dm.append(("\n".join(chunks), last_view))
        return True

    monkeypatch.setattr(bot, "fetch_for_user_with_health", fake_fetch_health)
    monkeypatch.setattr(bot, "fetch_for_user", fake_fetch_manual)
    monkeypatch.setattr(bot, "deliver_chunks", fake_deliver_chunks)

    # 1. 期限1時間前リマインド（check_user）
    await bot.check_user(uid, "https://moodle.example.ac.jp/cal", now)
    assert len(sent_dm) == 1
    assert "課題1" not in sent_dm[0][0]
    assert "課題2" in sent_dm[0][0]
    assert sent_dm[0][1] is not None  # セレクトメニュー付き

    # 2. 通常の新着通知（check_user: ev_open のみ未通知なら新着から外れるが、別の新着を追加して検証）
    ev_new_sub = moodle.MoodleEvent(
        uid="uid-submitted",
        summary="「課題1」の提出期限",
        start=now + datetime.timedelta(days=2),
        end=None,
        all_day=False,
        course="情報工学",
    )
    ev_new_open = moodle.MoodleEvent(
        uid="uid-open-new",
        summary="「課題3」の提出期限",
        start=now + datetime.timedelta(days=2),
        end=None,
        all_day=False,
        course="情報工学",
    )
    fake_result2 = moodle.FetchResult(events=[ev_new_sub, ev_new_open], total=2, upcoming=2)

    async def fake_fetch_health2(user_id, url, prefs, n):
        return fake_result2

    monkeypatch.setattr(bot, "fetch_for_user_with_health", fake_fetch_health2)
    sent_dm.clear()
    await bot.check_user(uid, "https://moodle.example.ac.jp/cal", now)
    assert len(sent_dm) == 1
    assert "課題1" not in sent_dm[0][0]
    assert "課題3" in sent_dm[0][0]

    # 3. 定刻通知（digest_user）
    sent_dm.clear()
    database.set_notify_times(uid, ["08:30"])
    await bot.digest_user(uid, "https://moodle.example.ac.jp/cal", now)
    assert len(sent_dm) == 1
    assert "課題1" not in sent_dm[0][0]
    assert "課題3" in sent_dm[0][0]

    # 4. /予定 コマンド（cmd_schedule）
    sent_manual = []

    class DummyResp:
        def is_done(self):
            return True

        async def defer(self, **kw):
            pass

    class DummyFollowup:
        async def send(self, text, **kw):
            sent_manual.append(text)

    inter = SimpleNamespace(
        user=SimpleNamespace(id=uid),
        guild_id=None,
        context=SimpleNamespace(dm_channel=True),
        response=DummyResp(),
        followup=DummyFollowup(),
    )
    monkeypatch.setattr(bot, "fetch_for_user", fake_fetch_manual)
    await bot.cmd_schedule.callback(inter)
    combined = "\n".join(sent_manual)
    assert "課題1" not in combined
    assert "課題2" in combined


@pytest.mark.asyncio
async def test_overflow_over_25_and_pagination(isolated_db):
    uid = 1001
    now = datetime.datetime(2026, 12, 24, 10, 0, tzinfo=moodle.JST)
    events = [
        moodle.MoodleEvent(
            uid=f"u-{i}",
            summary=f"「課題{i}」の提出期限",
            start=now + datetime.timedelta(hours=i + 1),
            end=None,
            all_day=False,
            course="実験",
        )
        for i in range(28)
    ]

    chunks, view = bot.prepare_notification_payload(uid, events, now, header="【テスト】")
    assert view is not None
    assert len(view.children[0].options) == 25
    assert "ほかに __3__ 件あります。`/提出済み 追加` で選べます" in chunks[-1]

    # PagedSubmitAddView のページ送り
    paged = bot.PagedSubmitAddView(uid, events, now)
    assert paged.total_pages == 2
    assert len(paged.children[0].options) == 25
    paged.page = 1
    paged._build_items()
    assert len(paged.children[0].options) == 3
