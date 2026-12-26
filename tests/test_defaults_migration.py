import logging
import sqlite3
import pytest

import config
import database


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    test_db = str(tmp_path / "moodle_bot.db")
    monkeypatch.setattr(database, "DB_FILE", test_db)
    monkeypatch.setattr(database, "DATA_DIR", str(tmp_path))
    return test_db, tmp_path


def _create_legacy_db(db_path: str, users_data: list[dict]) -> None:
    """defaults_applied_v1 適用前の旧状態DBを作成する"""
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE users (user_id INTEGER PRIMARY KEY, ics_url TEXT NOT NULL)")
    conn.execute("CREATE TABLE user_filters (user_id INTEGER NOT NULL, word TEXT NOT NULL, PRIMARY KEY (user_id, word))")
    conn.execute("CREATE TABLE user_excludes (user_id INTEGER NOT NULL, word TEXT NOT NULL, PRIMARY KEY (user_id, word))")
    conn.execute("CREATE TABLE user_settings (user_id INTEGER PRIMARY KEY, notify_times TEXT, period_days INTEGER)")
    conn.execute("CREATE TABLE notified (user_id INTEGER NOT NULL, uid TEXT NOT NULL, start TEXT NOT NULL, PRIMARY KEY (user_id, uid, start))")
    conn.execute("CREATE TABLE reminded (user_id INTEGER NOT NULL, uid TEXT NOT NULL, due TEXT NOT NULL, PRIMARY KEY (user_id, uid, due))")
    conn.execute("CREATE TABLE digest_sent (user_id INTEGER NOT NULL, slot TEXT NOT NULL, PRIMARY KEY (user_id, slot))")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    for u in users_data:
        uid = u["user_id"]
        conn.execute("INSERT INTO users (user_id, ics_url) VALUES (?, ?)", (uid, u["ics_url"]))
        for w in u.get("filters", []):
            conn.execute("INSERT INTO user_filters (user_id, word) VALUES (?, ?)", (uid, w))
        for w in u.get("excludes", []):
            conn.execute("INSERT INTO user_excludes (user_id, word) VALUES (?, ?)", (uid, w))
        if "notify_times" in u or "period_days" in u:
            conn.execute(
                "INSERT INTO user_settings (user_id, notify_times, period_days) VALUES (?, ?, ?)",
                (uid, u.get("notify_times"), u.get("period_days")),
            )
        for n_uid, n_start in u.get("notified", []):
            conn.execute("INSERT INTO notified (user_id, uid, start) VALUES (?, ?, ?)", (uid, n_uid, n_start))
        for r_uid, r_due in u.get("reminded", []):
            conn.execute("INSERT INTO reminded (user_id, uid, due) VALUES (?, ?, ?)", (uid, r_uid, r_due))
        for slot in u.get("digest_sent", []):
            conn.execute("INSERT INTO digest_sent (user_id, slot) VALUES (?, ?)", (uid, slot))

    conn.commit()
    conn.close()


def test_config_defaults():
    assert config.CHECK_INTERVAL_MINUTES == 3
    assert config.DEFAULT_FILTER_WORDS == []
    assert config.DEFAULT_EXCLUDE_WORDS == ["開始", "フィードバック"]
    assert config.DEFAULT_PERIOD_DAYS == 7
    assert config.DEFAULT_NOTIFY_TIMES == ["08:30", "18:00"]
    assert config.DEFAULT_DIGEST_ENABLED is True


def test_new_user_saves_defaults_to_db(isolated_db, monkeypatch):
    database.init_db()
    uid = 10001
    url = "https://moodle.example.ac.jp/calendar/export_execute.php?userid=1&authtoken=tok1"

    is_new = database.save_user_url(uid, url)
    assert is_new is True

    # 読み出し関数でもDB直接でも初期値が保存されている
    assert database.get_filter_words(uid) == []
    assert database.get_exclude_words(uid) == ["開始", "フィードバック"]
    assert database.get_period_days(uid) == 7
    assert database.get_notify_times(uid) == ["08:30", "18:00"]

    # config定数参照フォールバックではなくDBに実体があることを検証
    monkeypatch.setattr(database, "DEFAULT_NOTIFY_TIMES", ["00:00"])
    monkeypatch.setattr(database, "DEFAULT_PERIOD_DAYS", 99)
    assert database.get_notify_times(uid) == ["08:30", "18:00"]
    assert database.get_period_days(uid) == 7


def test_migrate_existing_users_once_and_preserve_history(isolated_db, caplog):
    db_path, tmp_path = isolated_db
    legacy_users = [
        {
            "user_id": 20001,
            "ics_url": "https://moodle.example.ac.jp/export?authtoken=secretA",
            "filters": ["期限", "試験", "英語"],
            "excludes": ["任意"],
            "notify_times": "",  # オフだった
            "period_days": 30,
            "notified": [("ev-1", "2026-12-20T10:00")],
            "reminded": [("ev-1", "2026-12-20T10:00")],
            "digest_sent": ["2026-12-18 08:30"],
        },
        {
            "user_id": 20002,
            "ics_url": "https://moodle.example.ac.jp/export?authtoken=secretB",
            "filters": ["課題"],
            # user_settings 行なし
            "notified": [("ev-2", "2026-12-21T12:00")],
        },
    ]
    _create_legacy_db(db_path, legacy_users)

    with caplog.at_level(logging.INFO):
        urls = database.init_db()

    # URLと履歴は不変
    assert urls == {
        20001: "https://moodle.example.ac.jp/export?authtoken=secretA",
        20002: "https://moodle.example.ac.jp/export?authtoken=secretB",
    }
    assert database.get_notified_keys(20001) == {("ev-1", "2026-12-20T10:00")}
    assert database.get_reminded_keys(20001) == {("ev-1", "2026-12-20T10:00")}
    assert database.get_digest_sent(20001) == {"2026-12-18 08:30"}
    assert database.get_notified_keys(20002) == {("ev-2", "2026-12-21T12:00")}

    # 全ユーザーに初期値が適用された
    for uid in (20001, 20002):
        assert database.get_filter_words(uid) == []
        assert database.get_exclude_words(uid) == ["開始", "フィードバック"]
        assert database.get_period_days(uid) == 7
        assert database.get_notify_times(uid) == ["08:30", "18:00"]

    # バックアップとmetaフラグが作成されている
    backups = list((tmp_path / "backups").glob("moodle_bot_*.db"))
    assert len(backups) == 1
    applied_at = database.get_meta("defaults_applied_v1")
    assert applied_at is not None
    assert database.get_meta("schema_version") == "3"

    # ログに対象件数が出ており、URLやユーザーIDが含まれない
    log_text = caplog.text
    assert "2 件" in log_text
    assert "secretA" not in log_text
    assert "secretB" not in log_text
    assert "20001" not in log_text
    assert "20002" not in log_text

    # ユーザーが設定を変更したあと再起動（2回目のinit_db）しても二重実行されない
    database.add_filter_word(20001, "線形代数")
    database.delete_exclude_word(20001, "開始")
    database.set_period_days(20001, None)
    database.set_notify_times(20001, [])

    database.init_db()

    assert database.get_meta("defaults_applied_v1") == applied_at
    assert len(list((tmp_path / "backups").glob("moodle_bot_*.db"))) == 1
    assert database.get_filter_words(20001) == ["線形代数"]
    assert database.get_exclude_words(20001) == ["フィードバック"]
    assert database.get_period_days(20001) is None
    assert database.get_notify_times(20001) == []


def test_migration_rollback_on_exception(isolated_db, monkeypatch):
    db_path, _ = isolated_db
    legacy_users = [
        {
            "user_id": 30001,
            "ics_url": "https://moodle.example.ac.jp/u1",
            "filters": ["既存フィルター"],
            "excludes": ["既存除外"],
            "notify_times": "09:00",
            "period_days": 14,
        },
        {
            "user_id": 30002,
            "ics_url": "https://moodle.example.ac.jp/u2",
            "filters": ["別フィルター"],
        },
    ]
    _create_legacy_db(db_path, legacy_users)

    orig_apply = database._apply_default_settings
    calls = 0

    def failing_apply(conn, user_id):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("simulated mid-migration failure")
        orig_apply(conn, user_id)

    monkeypatch.setattr(database, "_apply_default_settings", failing_apply)

    with pytest.raises(RuntimeError, match="simulated mid-migration failure"):
        database.init_db()

    # フラグは立たず、1人目の変更もロールバックされている
    assert database.get_meta("defaults_applied_v1") is None
    assert database.get_filter_words(30001) == ["既存フィルター"]
    assert database.get_exclude_words(30001) == ["既存除外"]
    assert database.get_notify_times(30001) == ["09:00"]
    assert database.get_period_days(30001) == 14


def test_migration_aborts_if_backup_fails(isolated_db, monkeypatch):
    db_path, _ = isolated_db
    _create_legacy_db(db_path, [{
        "user_id": 40001,
        "ics_url": "https://moodle.example.ac.jp/u1",
        "filters": ["残るべき"],
    }])

    monkeypatch.setattr(database, "backup_db", lambda *a, **kw: None)

    with pytest.raises(RuntimeError, match="バックアップ"):
        database.init_db()

    assert database.get_meta("defaults_applied_v1") is None
    assert database.get_filter_words(40001) == ["残るべき"]


def test_url_update_does_not_reset_settings(isolated_db):
    database.init_db()
    uid = 50001
    url1 = "https://moodle.example.ac.jp/export1"
    url2 = "https://moodle.example.ac.jp/export2"

    assert database.save_user_url(uid, url1) is True
    database.add_filter_word(uid, "情報工学")
    database.delete_exclude_word(uid, "開始")
    database.set_period_days(uid, 21)
    database.set_notify_times(uid, ["07:00", "21:30"])

    # URLのみ更新
    assert database.save_user_url(uid, url2) is False

    # URLが更新され、設定は保持されている
    with database._connect() as conn:
        row = conn.execute("SELECT ics_url FROM users WHERE user_id = ?", (uid,)).fetchone()
    import url_crypto
    assert url_crypto.decrypt_url(row[0]) == url2
    assert database.get_filter_words(uid) == ["情報工学"]
    assert database.get_exclude_words(uid) == ["フィードバック"]
    assert database.get_period_days(uid) == 21
    assert database.get_notify_times(uid) == ["07:00", "21:30"]
