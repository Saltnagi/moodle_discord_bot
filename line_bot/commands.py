"""利用者からのメッセージ（コマンド）の処理。LINEの送受信には触れず、「返信する文章のリスト」を返す。

Discord版の bot.py にある設定コマンドと同じ挙動にそろえている（上限・文言・検査も同じ）。
"""
import asyncio
import datetime
import logging
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Optional

import database
import health as health_module
import moodle
from config import (
    DIGEST_MAX_DAYS,
    MAX_NOTIFY_TIMES,
    MAX_WORD_LENGTH,
    MAX_WORDS_PER_LIST,
)
from errors import MoodleError
from line_bot import format_line, settings, store, texts
from line_bot.line_api import text_message

log = logging.getLogger(__name__)

REGISTER_FETCH_TIMEOUT_SEC = 15  # 登録直後の予定表示のために待つ上限（返信トークンの有効時間に収める）


@dataclass(frozen=True)
class Prefs:
    words: list
    excludes: list
    max_days: Optional[int]


def load_prefs(uid: int) -> Prefs:
    return Prefs(
        words=database.get_filter_words(uid),
        excludes=database.get_exclude_words(uid),
        max_days=database.get_period_days(uid),
    )


@dataclass
class Services:
    """外部とのやり取りをまとめたもの。テストでは偽物に差し替える。"""

    client: Any  # LineClient 互換（reply / push）
    fetch: Callable  # (url, prefs, now) -> moodle.FetchResult  ※同期関数
    now_fn: Callable = lambda: datetime.datetime.now(moodle.JST)


# --------------------------------------------------
# 入力の検査・小道具（bot.py と同じ）
# --------------------------------------------------
def parse_hhmm(text: str) -> Optional[str]:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", unicodedata.normalize("NFKC", text).strip())
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        return None
    return f"{hour:02d}:{minute:02d}"


def validate_word(word: str) -> Optional[str]:
    if not word:
        return "空の単語は登録できません。"
    if len(word) > MAX_WORD_LENGTH:
        return f"単語は{MAX_WORD_LENGTH}文字以内にしてください。"
    if any(unicodedata.category(c).startswith("C") for c in word):
        return "使用できない文字（改行や目に見えない文字など）が含まれています。"
    return None


def short(word: str) -> str:
    return word if len(word) <= MAX_WORD_LENGTH else word[:MAX_WORD_LENGTH] + "…"


def explain_empty(result: "moodle.FetchResult", prefs: Prefs) -> str:
    stats = (
        f"（カレンダー内の予定: {result.total}件 / "
        f"これからの予定: {result.upcoming}件 / 表示対象: 0件）"
    )
    if result.total == 0:
        reason = (
            "カレンダーから予定を1件も読み取れませんでした。"
            "MoodleのカレンダーURL（エクスポートする期間の設定など）を確認してください。"
        )
    elif result.upcoming == 0:
        reason = "カレンダー内の予定はすべて終了済みです。"
    else:
        parts = []
        if result.beyond_period:
            parts.append(f"期間設定（今後{prefs.max_days}日以内）の範囲外: {result.beyond_period}件")
        if result.excluded:
            parts.append(f"除外ワードで除外: {result.excluded}件")
        unmatched = result.upcoming - result.beyond_period - result.excluded
        if unmatched > 0:
            parts.append(f"フィルターに一致しない: {unmatched}件")
        reason = "これからの予定はありますが、すべて対象外になりました。\n" + "\n".join(f"・{p}" for p in parts)
    filters = "、".join(prefs.words) if prefs.words else "なし（すべての予定が対象）"
    excludes = "、".join(prefs.excludes) if prefs.excludes else "なし"
    period = f"今後{prefs.max_days}日以内" if prefs.max_days else "制限なし"
    return (
        f"現在、これからの予定はありません。\n{reason}\n{stats}\n"
        f"フィルター: {filters}\n除外ワード: {excludes}\n期間: {period}"
    )


def to_messages(replies: list, registered: bool) -> list:
    """返信の文章を、LINEのメッセージ（最大5通）にする。最後の1通にクイック返信を付ける。"""
    items = [t for t in replies if t]
    cap = settings.MAX_REPLY_BUBBLES
    if len(items) > cap:
        items = items[: cap - 1] + ["（表示しきれないため、続きは「予定」で確認してください）"]
    labels = texts.QUICK_REGISTERED if registered else texts.QUICK_UNREGISTERED
    return [text_message(t, labels if i == len(items) - 1 else None) for i, t in enumerate(items)]


# --------------------------------------------------
# 設定コマンド
# --------------------------------------------------
@dataclass(frozen=True)
class WordKind:
    cmd: str
    header: str
    mark: str
    empty_text: str
    notes: str
    get: Callable
    add: Callable
    delete: Callable
    added: str
    removed: str


FILTER_KIND = WordKind(
    cmd="フィルター",
    header="【あなたの通知フィルター設定】",
    mark="🟢",
    empty_text="現在、フィルターは未設定です。【すべての予定】が通知・表示されます。\n※絞り込む場合: 「フィルター 追加 単語」",
    notes="\n※すべて削除すると、全予定が通知されます",
    get=database.get_filter_words,
    add=database.add_filter_word,
    delete=database.delete_filter_word,
    added="🟢 フィルターに「{word}」を追加しました。",
    removed="⚪ フィルターから「{word}」を削除しました。",
)

EXCLUDE_KIND = WordKind(
    cmd="除外",
    header="【あなたの除外ワード設定】",
    mark="🔴",
    empty_text="現在、除外ワードは設定されていません。\n※追加する場合: 「除外 追加 単語」",
    notes="\n※除外ワードを含む予定は、フィルターに一致しても通知されません",
    get=database.get_exclude_words,
    add=database.add_exclude_word,
    delete=database.delete_exclude_word,
    added="🟢 除外ワードに「{word}」を追加しました。",
    removed="⚪ 除外ワードから「{word}」を削除しました。",
)


def words_command(kind: WordKind, uid: int, action: str, word: str) -> str:
    action = (action or "一覧").strip()
    if action in ("一覧", "確認", "表示"):
        words = kind.get(uid)
        if not words:
            return kind.empty_text
        msg = kind.header + "\n" + "".join(f"・{w}：{kind.mark}\n" for w in words)
        msg += "\n※大文字小文字・全角半角は区別しません"
        msg += f"\n※追加: 「{kind.cmd} 追加 単語」　削除: 「{kind.cmd} 削除 単語」"
        return msg + kind.notes

    word = (word or "").strip()
    if action in ("追加", "登録"):
        problem = validate_word(word)
        if problem:
            return f"🔴 {problem}"
        words = kind.get(uid)
        if any(moodle.normalize_text(w) == moodle.normalize_text(word) for w in words):
            return f"「{word}」は既に登録されています。"
        if len(words) >= MAX_WORDS_PER_LIST:
            return (
                f"🔴 登録できるのは最大{MAX_WORDS_PER_LIST}個までです。"
                f"不要なものを「{kind.cmd} 削除 単語」で削除してから追加してください。"
            )
        kind.add(uid, word)
        return kind.added.format(word=word)

    if action == "削除":
        target = next(
            (w for w in kind.get(uid) if moodle.normalize_text(w) == moodle.normalize_text(word)), None
        )
        if target is None:
            return f"「{short(word)}」は登録されていません。"
        kind.delete(uid, target)
        return kind.removed.format(word=target)

    return f"「{kind.cmd}」の使い方: 「{kind.cmd} 一覧」「{kind.cmd} 追加 単語」「{kind.cmd} 削除 単語」"


_PERIOD_NOTE = (
    "\n※期間を広げても、カレンダーURLを発行したときの期間（Moodleのエクスポート範囲）"
    "より先の予定は取得できません。"
)


def period_command(uid: int, action: str, arg: str) -> str:
    action = (action or "確認").strip()
    if action in ("確認", "表示"):
        days = database.get_period_days(uid)
        if days:
            return f"通知する予定の期間: 今後{days}日以内\n※変更: 「期間 設定 7」　解除: 「期間 解除」" + _PERIOD_NOTE
        return "通知する予定の期間: 【制限なし】（カレンダーにある今後の予定すべて）\n※絞り込む場合: 「期間 設定 7」" + _PERIOD_NOTE
    if action == "設定":
        m = re.fullmatch(r"\d{1,3}", unicodedata.normalize("NFKC", arg or "").strip().rstrip("日"))
        days = int(m.group()) if m else None
        if days is None or not 1 <= days <= 365:
            return "日数は1〜365の数字で指定してください。\n例: 期間 設定 7"
        database.set_period_days(uid, days)
        return f"🟢 通知する予定を今後{days}日以内に絞りました。" + _PERIOD_NOTE
    if action in ("解除", "なし"):
        database.set_period_days(uid, None)
        return "期間の制限を解除しました。"
    return "「期間」の使い方: 「期間 確認」「期間 設定 7」「期間 解除」"


def notify_command(uid: int, action: str, arg: str) -> str:
    action = (action or "確認").strip()
    if action in ("確認", "表示"):
        current = database.get_notify_times(uid)
        period = database.get_period_days(uid)
        days = min(period, DIGEST_MAX_DAYS) if period else DIGEST_MAX_DAYS
        if current:
            head = f"【定刻通知の設定】\n毎日 {' / '.join(current)} に、今後{days}日間の予定一覧をお知らせします。\n"
        else:
            head = "【定刻通知の設定】\n現在、定刻通知は【オフ】です。\n"
        return (
            head
            + f"\n※変更: 「通知時間 設定 8:30 18:00」（最大{MAX_NOTIFY_TIMES}つ）"
            + "\n※停止: 「通知時間 オフ」　初期設定に戻す: 「通知時間 初期化」"
            + "\n※時刻は日本時間です。対象の予定が1件もない時は送信されません。"
        )
    if action == "設定":
        text = unicodedata.normalize("NFKC", arg or "").strip()
        tokens = [t for t in re.split(r"[\s,、，]+", text) if t]
        parsed = [parse_hhmm(t) for t in tokens]
        if not tokens or None in parsed:
            return "時刻は 8:30 のように指定してください（0:00〜23:59）。\n複数ならスペースで区切ります。例: 通知時間 設定 8:30 18:00"
        unique = sorted(set(parsed))
        if len(unique) > MAX_NOTIFY_TIMES:
            return f"登録できる時刻は最大{MAX_NOTIFY_TIMES}つまでです。"
        database.set_notify_times(uid, unique)
        return f"🟢 定刻通知を毎日 {' / '.join(unique)} に設定しました。"
    if action in ("オフ", "off", "OFF", "停止"):
        database.set_notify_times(uid, [])
        return "定刻通知をオフにしました。再開は「通知時間 初期化」または「通知時間 設定」です。"
    if action == "初期化":
        database.set_notify_times(uid, None)
        return f"定刻通知を初期設定（毎日 {' / '.join(database.get_notify_times(uid))}）に戻しました。"
    return "「通知時間」の使い方: 「通知時間 確認」「通知時間 設定 8:30 18:00」「通知時間 オフ」「通知時間 初期化」"


def initial_settings_summary(uid: int) -> str:
    times = database.get_notify_times(uid)
    period = database.get_period_days(uid)
    excludes = database.get_exclude_words(uid)
    filters = database.get_filter_words(uid)
    return (
        "【初期設定を保存しました】\n"
        f"・定刻通知: 毎日 {' / '.join(times) if times else 'オフ'}（日本時間）\n"
        f"・通知期間: {f'今後{period}日以内' if period else '制限なし'}\n"
        f"・除外ワード: {'、'.join(excludes) if excludes else 'なし'}\n"
        f"・フィルター: {'、'.join(filters) if filters else 'なし（すべての予定が対象）'}\n"
        "※あとから「フィルター」「除外」「期間」「通知時間」で変更できます。"
    )


# --------------------------------------------------
# 登録・解除・予定
# --------------------------------------------------
async def register(svc: Services, uid: int, url: str, now: datetime.datetime) -> list:
    url = (url or "").strip()
    problem = moodle.check_url(url)
    if problem:
        # 入力されたURL（認証トークン入り）は返信に含めない
        return [f"🔴 {problem}\n手順は「使い方」で確認できます。"]

    is_new = database.save_user_url(uid, url)
    database.clear_dm_block(uid)
    health_module.reset(uid)
    replies = ["🟢 MoodleのカレンダーURLを登録しました。" if is_new else "🟢 MoodleのカレンダーURLを更新しました。"]
    if is_new:
        replies.append(initial_settings_summary(uid))

    # 登録直後の予定一覧。返信は無料なので、ここで見せておく（見せた予定は新着として再通知しない）
    prefs = load_prefs(uid)
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(svc.fetch, url, prefs, now), timeout=REGISTER_FETCH_TIMEOUT_SEC
        )
    except MoodleError as e:
        replies.append(f"予定の取得でエラーが発生しました: {e}")
        return replies
    except Exception:
        replies.append("予定の取得に時間がかかっています。しばらくしてから「予定」と送信してください。")
        return replies

    if result.events:
        database.mark_notified(uid, [ev.key for ev in result.events])
        replies.extend(format_line.format_events(result.events, now, header="【今後の予定】"))
    else:
        replies.append(explain_empty(result, prefs))
    return replies


def unregister(uid: int) -> str:
    if store.get_url(uid) is None:
        return "登録されているURLはありません。"
    database.delete_user_url(uid)  # フィルター・設定・通知履歴・ヘルス状態もまとめて削除される
    health_module.reset(uid)
    store.clear_user(uid)
    return "🗑 URLと設定をすべて削除しました。また使うときは、新しいURLをこのトークに送信してください。"


async def schedule(svc: Services, uid: int, url: str, now: datetime.datetime) -> list:
    prefs = load_prefs(uid)
    try:
        result = await asyncio.to_thread(svc.fetch, url, prefs, now)
    except MoodleError as e:
        return [f"🔴 {e}"]
    if not result.events:
        return [explain_empty(result, prefs)]
    return format_line.format_events(result.events, now, header="【Moodle 予定一覧】")


# --------------------------------------------------
# 入口
# --------------------------------------------------
async def handle_follow(svc: Services, line_user_id: str) -> list:
    now = svc.now_fn()
    uid = store.get_or_create_uid(line_user_id, now)
    store.set_following(line_user_id, True)
    database.clear_dm_block(uid)
    if store.get_url(uid) is not None:
        return to_messages(["おかえりなさい。通知を再開します。「使い方」でコマンドを確認できます。"], True)
    replies = [texts.WELCOME, texts.URL_STEPS + "\n\n" + texts.URL_WARNING + "\n\n" + texts.PRIVACY_NOTE]
    return to_messages(replies, False)


async def handle_text(svc: Services, line_user_id: str, raw_text: str) -> list:
    """メッセージ1件を処理して、返信用のLINEメッセージ（dict）のリストを返す。"""
    now = svc.now_fn()
    uid = store.get_or_create_uid(line_user_id, now)
    store.set_following(line_user_id, True)  # 話しかけてきた = 友だち
    database.clear_dm_block(uid)  # 本人が操作してきたので、送信見送りの記録は解除

    raw = (raw_text or "").strip()
    url = store.get_url(uid)
    registered = url is not None
    state = store.pop_state(uid, now)

    # 1. 「解除する」の確認待ち
    norm = unicodedata.normalize("NFKC", raw).strip()
    if state == "unregister":
        if norm == "解除する":
            return to_messages([unregister(uid)], False)
        if norm in ("やめる", "キャンセル"):
            return to_messages(["解除をやめました。"], registered)

    # 2. URLだけ（または「登録 URL」）が送られてきたら登録・更新
    if raw.lower().startswith(("http://", "https://")):
        return to_messages(await register(svc, uid, raw, now), True if store.get_url(uid) else False)

    tokens = norm.lstrip("/!！／").split(None, 2)
    cmd = tokens[0] if tokens else ""
    arg1 = tokens[1] if len(tokens) > 1 else ""
    rest = tokens[2] if len(tokens) > 2 else ""

    if cmd == "登録":
        raw_parts = raw.split(None, 1)
        target = raw_parts[1].strip() if len(raw_parts) > 1 else ""
        if not target:
            return to_messages(["MoodleのカレンダーURLを、このトークにそのまま送信してください。\n手順は「使い方」で確認できます。"], registered)
        return to_messages(await register(svc, uid, target, now), True if store.get_url(uid) else False)

    if cmd in ("使い方", "ヘルプ", "help", "Help", "?", "？", "開始", "はじめ", "はじめかた"):
        replies = [texts.COMMANDS_GUIDE] if registered else [texts.WELCOME, texts.URL_STEPS + "\n\n" + texts.URL_WARNING]
        if registered:
            replies.append(texts.PRIVACY_NOTE)
        return to_messages(replies, registered)

    # 以降は、URL登録済みのユーザーだけ
    if cmd in ("予定", "フィルター", "除外", "期間", "通知時間", "登録解除", "解除") and not registered:
        return to_messages([texts.NEED_REGISTER], False)

    if cmd == "予定":
        return to_messages(await schedule(svc, uid, url, now), True)
    if cmd == "フィルター":
        return to_messages([words_command(FILTER_KIND, uid, arg1, rest)], True)
    if cmd == "除外":
        return to_messages([words_command(EXCLUDE_KIND, uid, arg1, rest)], True)
    if cmd == "期間":
        return to_messages([period_command(uid, arg1, rest)], True)
    if cmd == "通知時間":
        return to_messages([notify_command(uid, arg1, rest)], True)
    if cmd in ("登録解除", "解除"):
        store.set_state(uid, "unregister", now, settings.STATE_TTL_MIN)
        return to_messages([texts.CONFIRM_UNREGISTER], True)

    return to_messages([texts.UNKNOWN], registered)
