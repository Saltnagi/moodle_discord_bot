import pytest

import database
from line_bot import commands, store
from conftest import LINE_ID, NOW, VALID_URL, make_event, make_result, register_user
from datetime import timedelta


def texts_of(messages):
    return "\n".join(m["text"] for m in messages)


async def say(svc, text, line_id=LINE_ID):
    return await commands.handle_text(svc, line_id, text)


async def test_follow_shows_welcome_and_steps(svc):
    msgs = await commands.handle_follow(svc, LINE_ID)
    body = texts_of(msgs)
    assert "友だち追加" in body and "カレンダーURL" in body
    assert "quickReply" in msgs[-1] and "quickReply" not in msgs[0]


async def test_register_saves_defaults_and_shows_events(svc, holder):
    holder.result = make_result([make_event("e1", "「課題1」の提出期限", NOW + timedelta(days=2), course="情報工学基礎")])
    msgs = await say(svc, VALID_URL)
    body = texts_of(msgs)
    uid = store.get_or_create_uid(LINE_ID, NOW)

    assert "登録しました" in body
    assert "08:30 / 18:00" in body and "今後7日以内" in body and "開始、フィードバック" in body
    assert "課題1" in body and "情報工学基礎" in body
    assert "SECRETTOKEN" not in body                      # URL（トークン）を返信に出さない
    assert store.get_url(uid) == VALID_URL
    assert database.get_notify_times(uid) == ["08:30", "18:00"]
    assert database.get_period_days(uid) == 7
    assert database.get_exclude_words(uid) == ["開始", "フィードバック"]
    assert database.get_filter_words(uid) == []
    # 見せた予定は「通知済み」になり、新着として再通知されない
    assert ("e1", (NOW + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")) in database.get_notified_keys(uid)


async def test_register_rejects_other_hosts_without_echo(svc):
    msgs = await say(svc, "https://evil.example.com/cal?authtoken=SECRETTOKEN")
    body = texts_of(msgs)
    assert "🔴" in body and "SECRETTOKEN" not in body and "evil.example.com" not in body
    assert store.get_url(store.get_or_create_uid(LINE_ID, NOW)) is None


async def test_register_command_with_url_and_without(svc):
    assert "そのまま送信" in texts_of(await say(svc, "登録"))
    assert "登録しました" in texts_of(await say(svc, f"登録 {VALID_URL}"))


async def test_unregistered_commands_need_url(svc):
    for cmd in ["予定", "フィルター 一覧", "除外 追加 a", "期間 確認", "通知時間 確認", "登録解除"]:
        assert "先にMoodle" in texts_of(await say(svc, cmd))


async def test_word_filters_add_duplicate_delete_normalized(svc):
    register_user()
    assert "追加しました" in texts_of(await say(svc, "フィルター 追加 Report"))
    assert "既に登録" in texts_of(await say(svc, "フィルター 追加 ＲＥＰＯＲＴ"))   # 全角・大文字違いは重複
    assert "Report" in texts_of(await say(svc, "フィルター 一覧"))
    assert "削除しました" in texts_of(await say(svc, "フィルター 削除 report"))
    assert "未設定" in texts_of(await say(svc, "フィルター 一覧"))


async def test_word_validation_and_limit(svc):
    register_user()
    assert "50文字以内" in texts_of(await say(svc, "除外 追加 " + "あ" * 51))
    for i in range(30):
        await say(svc, f"フィルター 追加 w{i}")
    assert "最大30個" in texts_of(await say(svc, "フィルター 追加 over"))


async def test_exclude_list_shows_defaults(svc):
    register_user()
    uid = store.get_or_create_uid(LINE_ID, NOW)
    database.add_exclude_word(uid, "開始")
    assert "開始" in texts_of(await say(svc, "除外 一覧"))


async def test_period(svc):
    register_user()
    assert "今後14日以内" in texts_of(await say(svc, "期間 設定 14"))
    assert "1〜365" in texts_of(await say(svc, "期間 設定 0"))
    assert "1〜365" in texts_of(await say(svc, "期間 設定 abc"))
    assert "解除" in texts_of(await say(svc, "期間 解除"))
    assert "制限なし" in texts_of(await say(svc, "期間 確認"))


async def test_notify_times(svc):
    register_user()
    uid = store.get_or_create_uid(LINE_ID, NOW)
    assert "07:00 / 20:30" in texts_of(await say(svc, "通知時間 設定 20:30 7:00"))
    assert database.get_notify_times(uid) == ["07:00", "20:30"]
    assert "0:00〜23:59" in texts_of(await say(svc, "通知時間 設定 25:00"))
    assert "最大4つ" in texts_of(await say(svc, "通知時間 設定 1:00 2:00 3:00 4:00 5:00"))
    await say(svc, "通知時間 オフ")
    assert database.get_notify_times(uid) == []
    await say(svc, "通知時間 初期化")
    assert database.get_notify_times(uid) == ["08:30", "18:00"]


async def test_unregister_requires_confirmation(svc):
    uid = register_user()
    assert "解除する" in texts_of(await say(svc, "登録解除"))
    assert store.get_url(uid) is not None                    # まだ消えない
    assert "削除しました" in texts_of(await say(svc, "解除する"))
    assert store.get_url(uid) is None


async def test_unregister_cancel_and_stale_confirmation(svc):
    uid = register_user()
    await say(svc, "登録解除")
    assert "やめました" in texts_of(await say(svc, "やめる"))
    assert store.get_url(uid) is not None
    await say(svc, "解除する")                                # 確認待ちでないときの「解除する」は何も消さない
    assert store.get_url(uid) is not None


async def test_schedule_command_and_empty_explanation(svc, holder):
    register_user()
    holder.result = make_result([make_event("e1", "「課題1」の提出期限", NOW + timedelta(hours=5), course="線形代数")])
    body = texts_of(await say(svc, "予定"))
    assert "Moodle 予定一覧" in body and "課題1" in body and "あと5時間" in body
    assert "__" not in body                                   # Discord用の下線記法が混ざらない
    holder.result = make_result([], total=3, upcoming=0)
    assert "すべて終了済み" in texts_of(await say(svc, "予定"))


async def test_unknown_and_help(svc):
    register_user()
    assert "分かりませんでした" in texts_of(await say(svc, "こんにちは"))
    assert "コマンド" in texts_of(await say(svc, "使い方"))
    assert "コマンド" in texts_of(await say(svc, "/使い方"))


async def test_reply_is_capped_at_five_bubbles(svc, holder):
    register_user()
    long_name = "あ" * 200
    holder.result = make_result([make_event(f"e{i}", f"{long_name}{i}", NOW + timedelta(hours=i + 1)) for i in range(300)])
    msgs = await say(svc, "予定")
    assert len(msgs) <= 5 and "続きは" in msgs[-1]["text"]
