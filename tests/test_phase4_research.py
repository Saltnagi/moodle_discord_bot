import datetime
import json
from datetime import timezone
from types import SimpleNamespace
import discord
import pytest

import bot
import config
import database
import research
from tools.export_research import export_research_csv


@pytest.fixture
def research_env(tmp_path, monkeypatch):
    test_db = str(tmp_path / "moodle_bot.db")
    monkeypatch.setattr(database, "DB_FILE", test_db)
    monkeypatch.setattr(database, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config, "DB_FILE", test_db)
    monkeypatch.setattr(config, "RESEARCH_MODE_ENABLED", True)
    monkeypatch.setattr(config, "PSEUDONYM_SALT", "test-salt-123456")
    monkeypatch.setattr(config, "RESEARCH_CONSENT_VERSION", "v1")
    monkeypatch.setattr(config, "ADMIN_USER_IDS", frozenset({9001}))
    monkeypatch.setattr(bot, "RESEARCH_MODE_ENABLED", True)
    monkeypatch.setattr(bot, "RESEARCH_CONSENT_VERSION", "v1")
    monkeypatch.setattr(bot, "ADMIN_USER_IDS", frozenset({9001}))
    monkeypatch.setattr(bot, "_survey_failures", {})
    database.init_db()
    return test_db, tmp_path


def test_research_mode_off_does_nothing(research_env, monkeypatch):
    monkeypatch.setattr(config, "RESEARCH_MODE_ENABLED", False)
    monkeypatch.setattr(bot, "RESEARCH_MODE_ENABLED", False)
    uid = 101
    database.set_research_consent(uid, "agreed", "v1")
    assert bot.should_prompt_research_consent(uid) is False
    assert research.record_event(uid, "command", name="予定", sub=None) is False
    with database._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_consent_states_and_version_change(research_env, monkeypatch):
    uid_unanswered = 101
    uid_declined = 102
    uid_withdrawn = 103
    uid_agreed = 104

    database.set_research_consent(uid_declined, "declined", "v1")
    database.set_research_consent(uid_withdrawn, "withdrawn", "v1")
    database.set_research_consent(uid_agreed, "agreed", "v1")

    assert research.record_event(uid_unanswered, "command", name="予定", sub=None) is False
    assert research.record_event(uid_declined, "command", name="予定", sub=None) is False
    assert research.record_event(uid_withdrawn, "command", name="予定", sub=None) is False
    assert research.record_event(uid_agreed, "command", name="予定", sub=None) is True

    # バージョン変更で再同意まで記録が止まる
    monkeypatch.setattr(config, "RESEARCH_CONSENT_VERSION", "v2")
    monkeypatch.setattr(bot, "RESEARCH_CONSENT_VERSION", "v2")
    assert bot.should_prompt_research_consent(uid_agreed) is True
    assert research.record_event(uid_agreed, "command", name="予定", sub=None) is False


def test_allowlist_strips_sensitive_keys(research_env):
    uid = 201
    database.set_research_consent(uid, "agreed", "v1")
    ok = research.record_event(
        uid,
        "command",
        name="予定",
        sub=None,
        url="https://secret.example.com/ics?authtoken=SECRET",
        summary="秘密の課題名",
    )
    assert ok is True
    with database._connect() as conn:
        detail_raw = conn.execute("SELECT detail FROM events").fetchone()[0]
    detail = json.loads(detail_raw)
    assert detail == {"name": "予定", "sub": None}
    assert "SECRET" not in detail_raw
    assert "秘密" not in detail_raw


def test_pid_determinism_and_salt(research_env):
    p1 = research.compute_pid(12345, salt="saltA")
    p2 = research.compute_pid(12345, salt="saltA")
    p3 = research.compute_pid(12345, salt="saltB")
    assert p1 == p2
    assert p1 != p3
    assert len(p1) == 32


def test_withdraw_delete_removes_only_target_user(research_env):
    u1, u2 = 301, 302
    database.set_research_consent(u1, "agreed", "v1")
    database.set_research_consent(u2, "agreed", "v1")
    research.record_event(u1, "command", name="予定", sub=None)
    research.record_event(u2, "command", name="使い方", sub=None)

    bot.delete_research_data(u1)

    p1 = research.compute_pid(u1)
    p2 = research.compute_pid(u2)
    with database._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE pid = ?", (p1,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM events WHERE pid = ?", (p2,)).fetchone()[0] == 1


@pytest.mark.asyncio
async def test_survey_timing_duplicate_and_retry(research_env, monkeypatch):
    uid = 401
    t0 = datetime.datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    database.set_research_consent(uid, "agreed", "v1", decided_at=t0)
    monkeypatch.setattr(bot, "SURVEY_2WEEK_URL", "https://survey.example/2w?pid={pid}")
    monkeypatch.setattr(bot, "SURVEY_TERM_URL", "https://survey.example/term?pid={pid}")
    monkeypatch.setattr(bot, "SURVEY_TERM_DATES", ["2026-12-20"])

    sent_msgs = []
    fail_dm = False

    class DummyUser:
        async def send(self, text):
            if fail_dm:
                raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Forbidden")
            sent_msgs.append(text)

    async def fake_fetch_user(u):
        return DummyUser()

    monkeypatch.setattr(bot.bot, "get_user", lambda u: None)
    monkeypatch.setattr(bot.bot, "fetch_user", fake_fetch_user)

    # 14日未満 & 期日前 -> 送信されない
    t_early = t0 + datetime.timedelta(days=10)
    assert await bot.run_survey_dispatch(t_early) == 0

    # 14日経過 & 期日後、ただしDM失敗 -> survey_sentに記録されず再試行対象
    fail_dm = True
    t_due = datetime.datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc)
    assert await bot.run_survey_dispatch(t_due) == 0
    assert database.has_survey_sent(uid, "2week") is False

    # DM復旧 -> 2week と term-2026-12-20 が送信される
    fail_dm = False
    assert await bot.run_survey_dispatch(t_due) == 2
    assert len(sent_msgs) == 2
    assert research.compute_pid(uid) in sent_msgs[0]

    # 再実行しても重複送信されない
    assert await bot.run_survey_dispatch(t_due) == 0


def test_stats_and_csv_export(research_env, tmp_path):
    u1, u2 = 501, 502
    database.save_user_url(u1, "https://moodle.example.ac.jp/u1")
    database.save_user_url(u2, "https://moodle.example.ac.jp/u2")
    old_t = datetime.datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    database.set_research_consent(u1, "agreed", "v1", decided_at=old_t)
    database.set_research_consent(u2, "declined", "v1", decided_at=old_t)

    research.record_event(u1, "command", name="予定", sub=None)
    research.record_event(u1, "submit_mark", n_items=2, hours_before_due=[10, 20])
    research.record_event(u1, "notify_sent", kind="digest", n_events=3, n_action=1, ok=True, error=None)

    stats = research.compute_stats(now_utc=datetime.datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc))
    assert stats["total_users"] == 2
    assert stats["agreed_users"] == 1
    assert stats["active_7d"] == 1
    assert stats["retention"][7] == {"eligible": 1, "retained": 1}
    assert stats["submit_count"] == 2
    assert stats["median_hours_before_due"] == 15.0
    assert stats["notify_success_rate"] == 100.0

    out_dir = str(tmp_path / "export")
    ev_n, c_n = export_research_csv(research_env[0], out_dir)
    assert c_n == 1
    assert ev_n == 3


@pytest.mark.asyncio
async def test_admin_stats_rejects_non_admin(research_env):
    sent = []

    class DummyResp:
        def is_done(self):
            return False

        async def send_message(self, text, **kw):
            sent.append((text, kw))

    inter = SimpleNamespace(
        user=SimpleNamespace(id=12345),  # 管理者ではない
        guild_id=None,
        context=SimpleNamespace(dm_channel=True),
        response=DummyResp(),
    )
    await bot.cmd_admin_stats.callback(inter)
    assert len(sent) == 1
    assert "権限がありません" in sent[0][0]


def test_record_event_exception_does_not_raise(research_env, monkeypatch):
    uid = 601
    database.set_research_consent(uid, "agreed", "v1")
    monkeypatch.setattr(database, "insert_research_event", lambda **kw: (_ for _ in ()).throw(RuntimeError("DB err")))
    assert research.record_event(uid, "command", name="予定", sub=None) is False
