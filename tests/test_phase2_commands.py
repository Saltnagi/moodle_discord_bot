from types import SimpleNamespace
import pytest
import discord

import bot
import database
import moodle


@pytest.fixture
def isolated_bot_db(tmp_path, monkeypatch):
    test_db = str(tmp_path / "moodle_bot.db")
    monkeypatch.setattr(database, "DB_FILE", test_db)
    monkeypatch.setattr(database, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(moodle, "MOODLE_ALLOWED_HOSTS", frozenset({"moodle.example.ac.jp"}))
    database.init_db()
    monkeypatch.setattr(bot, "user_urls", {})
    return test_db


def test_command_tree_names_and_contexts():
    cmds = {c.name: c for c in bot.tree.get_commands()}
    expected = {"開始", "使い方", "登録", "登録解除", "予定", "フィルター", "除外", "通知時間", "期間", "提出済み", "研究協力", "管理"}
    assert set(cmds.keys()) == expected

    # 旧コマンドが削除されていること
    for old_name in ("url", "moodle", "help"):
        assert old_name not in cmds

    # どこでも使えるコマンド
    for name in ("開始", "使い方"):
        ctx = cmds[name].allowed_contexts
        assert ctx.guild is True
        assert ctx.dm_channel is True
        assert ctx.private_channel is True

    # Bot DM限定コマンド
    for name in ("登録", "登録解除", "予定", "フィルター", "除外", "通知時間", "期間", "提出済み", "研究協力", "管理"):
        ctx = cmds[name].allowed_contexts
        assert ctx.guild is False
        assert ctx.dm_channel is True
        assert ctx.private_channel is False


def test_is_bot_dm():
    # サーバー内
    guild_inter = SimpleNamespace(guild_id=123, context=SimpleNamespace(dm_channel=False))
    assert bot.is_bot_dm(guild_inter) is False

    # 他人とのDM / グループDM (private_channel)
    priv_inter = SimpleNamespace(guild_id=None, context=SimpleNamespace(dm_channel=False, private_channel=True))
    assert bot.is_bot_dm(priv_inter) is False

    # Botとの1対1 DM
    dm_inter = SimpleNamespace(guild_id=None, context=SimpleNamespace(dm_channel=True))
    assert bot.is_bot_dm(dm_inter) is True


@pytest.mark.asyncio
async def test_ensure_bot_dm_rejects_non_dm():
    sent = []

    class DummyResponse:
        def is_done(self):
            return False

        async def send_message(self, text, **kwargs):
            sent.append((text, kwargs))

    inter = SimpleNamespace(
        guild_id=999,
        context=SimpleNamespace(dm_channel=False),
        response=DummyResponse(),
    )
    ok = await bot.ensure_bot_dm(inter)
    assert ok is False
    assert len(sent) == 1
    assert "/開始" in sent[0][0]
    assert sent[0][1]["ephemeral"] is True


def test_start_response_text(isolated_bot_db):
    # Bot DM外
    out_dm = bot.start_response_text(101, in_bot_dm=False)
    assert "アイコンをタップ" in out_dm
    assert "/登録" in out_dm

    # Bot DM内（未登録）
    in_dm_unreg = bot.start_response_text(101, in_bot_dm=True)
    assert "/登録" in in_dm_unreg

    # Bot DM内（登録済み）
    bot.user_urls[101] = "https://moodle.example.ac.jp/cal"
    in_dm_reg = bot.start_response_text(101, in_bot_dm=True)
    assert "/使い方" in in_dm_reg
    assert "/予定" in in_dm_reg


def test_register_and_initial_summary(isolated_bot_db):
    uid = 202
    url = "https://moodle.example.ac.jp/calendar/export_execute.php?userid=1&authtoken=abc"
    ok, msg, is_new = bot.register_url(uid, url)
    assert ok is True
    assert is_new is True
    assert uid in bot.user_urls

    summary = bot.format_initial_settings_summary(uid)
    assert "__08:30__" in summary
    assert "__18:00__" in summary
    assert "__7__" in summary
    assert "開始" in summary
    assert "フィードバック" in summary


@pytest.mark.asyncio
async def test_unregister_user_and_view_buttons(isolated_bot_db):
    uid = 303
    url = "https://moodle.example.ac.jp/calendar/export_execute.php?userid=1&authtoken=xyz"
    bot.register_url(uid, url)
    assert uid in bot.user_urls

    # 同意なし: ボタン2つ（解除する / やめる）
    view_no_consent = bot.UnregisterView(uid, has_consent=False)
    labels_no = [c.label for c in view_no_consent.children]
    assert labels_no == ["解除する", "やめる"]

    # 同意あり: ボタン3つ（解除する / 研究データも削除して解除する / やめる）
    view_with_consent = bot.UnregisterView(uid, has_consent=True)
    labels_yes = [c.label for c in view_with_consent.children]
    assert labels_yes == ["解除する", "研究データも削除して解除する", "やめる"]

    # unregister_user で削除されること
    assert bot.unregister_user(uid, delete_research=False) is True
    assert uid not in bot.user_urls
    assert bot.unregister_user(uid, delete_research=False) is False
