"""運用・動作確認用のコマンド。  python -m line_bot.admin <status|register|push-test> ...

Webhook（外から届く受け口）が使えない環境でも、次の2つで「通知の送信」だけ先に確かめられる。
  register  : LINEのユーザーIDとカレンダーURLを、手動で登録する（友だち追加を介さない）
  push-test : そのユーザーに、テストのPushを1通送る（アクセストークンと外向きの通信の確認）
"""
import datetime
import sys

from line_bot import settings  # 先に読み込む
import config
import database
import moodle
from line_bot import store
from line_bot.line_api import LineApiError, LineClient, text_message


def _now():
    return datetime.datetime.now(moodle.JST)


def cmd_status() -> None:
    now = _now()
    c = store.counts()
    print(f"友だち（記録あり）: {c['friends_total']} / 友だちのまま: {c['following']} / URL登録済み: {c['registered']}")
    by_kind = store.month_by_kind(now)
    total = sum(by_kind.values())
    print(f"今月のPush送信数: {total}通  内訳: {by_kind or 'なし'}")
    limit = database.get_meta("line_quota_limit") or settings.MONTHLY_PUSH_LIMIT
    print(f"上限の設定: {limit}")
    ds = database.get_delivery_stats(30)
    print(f"直近30日の配信成功率: {ds['rate']:.1f}% (成功: {ds['ok']} / 失敗: {ds['ng']} / 計: {ds['total']})")


def cmd_register(line_user_id: str, url: str) -> None:
    problem = moodle.check_url(url)
    if problem:
        sys.exit(f"URLを登録できません: {problem}")
    uid = store.get_or_create_uid(line_user_id, _now())
    is_new = database.save_user_url(uid, url)
    print(f"登録しました（内部ID={uid}、{'新規' if is_new else '更新'}）")


def cmd_push_test(line_user_id: str, text: str) -> None:
    if not settings.ACCESS_TOKEN:
        sys.exit("LINE_CHANNEL_ACCESS_TOKEN が設定されていません（.env を確認してください）。")
    try:
        LineClient(settings.ACCESS_TOKEN).push(line_user_id, [text_message(text)])
    except LineApiError as e:
        sys.exit(f"送信に失敗しました: {e}")
    store.add_pushed("system", 1, _now())
    print("送信しました（1通消費）")


def main(argv: list) -> None:
    database.init_db()
    store.ensure_schema()
    if not argv or argv[0] == "status":
        return cmd_status()
    if argv[0] == "register" and len(argv) == 3:
        config.require_allowed_hosts()
        return cmd_register(argv[1], argv[2])
    if argv[0] == "push-test" and len(argv) >= 2:
        return cmd_push_test(argv[1], " ".join(argv[2:]) or "テスト送信です。")
    sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
