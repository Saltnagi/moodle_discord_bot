"""url_crypto および DB の URL 暗号化・移行・伏字テスト。"""

import os
import sqlite3
import pytest
from cryptography.fernet import Fernet

import database
import url_crypto


def test_encrypt_decrypt_roundtrip(monkeypatch):
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("URL_ENCRYPTION_KEY", key)

    plain = "https://moodle.example.ac.jp/calendar/export_execute.php?userid=1&authtoken=secret123"
    enc = url_crypto.encrypt_url(plain)
    assert enc.startswith("enc:v1:")
    assert "secret123" not in enc
    assert url_crypto.decrypt_url(enc) == plain
    # 二重暗号化されないこと
    assert url_crypto.encrypt_url(enc) == enc


def test_invalid_or_missing_key(monkeypatch):
    monkeypatch.delenv("URL_ENCRYPTION_KEY", raising=False)
    with pytest.raises(RuntimeError):
        url_crypto.require_encryption_key()

    monkeypatch.setenv("URL_ENCRYPTION_KEY", "not-a-valid-fernet-key")
    with pytest.raises(RuntimeError):
        url_crypto.require_encryption_key()


def test_wrong_key_decrypt(monkeypatch):
    key1 = Fernet.generate_key().decode("ascii")
    key2 = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("URL_ENCRYPTION_KEY", key1)
    enc = url_crypto.encrypt_url("https://moodle.example.ac.jp/cal.ics?authtoken=abc")

    monkeypatch.setenv("URL_ENCRYPTION_KEY", key2)
    with pytest.raises(RuntimeError):
        url_crypto.decrypt_url(enc)


def test_plaintext_migration_idempotent(tmp_path, monkeypatch):
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("URL_ENCRYPTION_KEY", key)

    db_file = str(tmp_path / "test_migrate.db")
    monkeypatch.setattr(database, "DB_FILE", db_file)

    plain = "https://moodle.example.ac.jp/calendar/export.ics?authtoken=xyz"
    # 初回 init_db でスキーマ作成し、直接平文を書き込む
    database.init_db()
    with sqlite3.connect(db_file) as conn:
        conn.execute("INSERT OR REPLACE INTO users (user_id, ics_url) VALUES (?, ?)", (99, plain))
        conn.commit()

    # 1回目の移行
    users = database.init_db()
    assert users[99] == plain
    with sqlite3.connect(db_file) as conn:
        stored = conn.execute("SELECT ics_url FROM users WHERE user_id = 99").fetchone()[0]
    assert stored.startswith("enc:v1:")

    # 2回目の init_db（再実行しても安全）
    users2 = database.init_db()
    assert users2[99] == plain


def test_mask_url():
    msg = "Failed to fetch https://moodle.example.ac.jp/cal.ics?authtoken=secret from server"
    masked = url_crypto.mask_url(msg)
    assert "https://" not in masked
    assert "secret" not in masked
    assert "[REDACTED_URL]" in masked
