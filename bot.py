import asyncio
import datetime
import logging
import os
import re
import sys
import traceback
import unicodedata
from dataclasses import dataclass
from datetime import timezone
from typing import Callable, Optional

import discord
from discord import app_commands
from discord.ext import tasks

import database
import health as health_module
import moodle
import research
import syllabus
from config import (
    ADMIN_USER_ID,
    ADMIN_USER_IDS,
    CHECK_INTERVAL_MINUTES,
    COMMANDS_VERSION,
    DATA_DIR,
    DIGEST_GRACE_MINUTES,
    DIGEST_MAX_DAYS,
    DIGEST_RETRY_MINUTES,
    DM_RETRY_HOURS,
    FETCH_CONCURRENCY,
    GUIDE_IMAGE_BASE_URL,
    LOCK_FILE,
    MAX_NOTIFY_TIMES,
    MAX_URL_LENGTH,
    MAX_WORD_LENGTH,
    MAX_WORDS_PER_LIST,
    REMINDER_BEFORE_MINUTES,
    RESEARCH_CONSENT_TEXT,
    RESEARCH_CONSENT_VERSION,
    RESEARCH_INFO_URL,
    RESEARCH_MODE_ENABLED,
    RETENTION_DAYS,
    STATUS_MESSAGE,
    SURVEY_2WEEK_URL,
    SURVEY_ENTRY_URL,
    SURVEY_TERM_DATES,
    SURVEY_TERM_URL,
    SYNC_COMMANDS,
    require_allowed_hosts,
    require_research_config,
    require_token,
)
from errors import MoodleError
from single_instance import AlreadyRunningError, SingleInstanceLock

log = logging.getLogger(__name__)

# DBから登録データをロード {user_id: ics_url}（main()で初期化）
user_urls: dict = {}

# 定刻通知の取得・送信に失敗したユーザーの、次に再試行してよい時刻（メモリ上のみ）
_digest_retry_at: dict = {}


# --------------------------------------------------
# 説明文（/使い方・/開始 と、初めてのDMで使う）
# --------------------------------------------------
# 段階5で画像つきの段階表示に差し替えられるよう、ページ構造のデータとして保持する
START_GUIDE_PAGES = [
    {
        "title": "【BotとのDMの開き方】",
        "text": (
            "__1__. 導入リンクからBotを自分のアカウントに追加します\n"
            "__2__. 任意のDMまたはサーバーで `/開始` を実行します\n"
            "__3__. この返信に表示されているBotのアイコンをタップし、「メッセージ」を選びます\n"
            "__4__. 開いたBotとのDMで `/登録` を実行します"
        ),
        "image_url": f"{GUIDE_IMAGE_BASE_URL}/start_step1.png" if GUIDE_IMAGE_BASE_URL else None,
    }
]

# スマホで読みやすいよう、1ページを短く分割したガイド
GUIDE_PAGES = [
    {
        "title": "【__1__/__4__】はじめかた（BotとのDMを開く）",
        "text": (
            "① 導入リンクからBotを自分のアカウントに追加します\n"
            "② 任意のDMまたはサーバーで `/開始` を実行します\n"
            "③ Botのアイコンをタップして「メッセージ」を選びます\n"
            "④ BotとのDMで `/登録` を実行します"
        ),
        "image_url": None,
    },
    {
        "title": "【__2__/__4__】MoodleカレンダーURLの取得と登録",
        "text": (
            "__1__. Moodle右上のアイコンから「カレンダー」を開きます\n"
            "__2__. 「カレンダーをインポートまたはエクスポートする」→「カレンダーをエクスポートする」を選びます\n"
            "__3__. 「すべてのイベント」「最近及び次の__60__日間」を選び、「カレンダーURLを取得する」をコピーします\n"
            "__4__. BotとのDMで `/登録` を実行して貼り付けます"
        ),
        "image_url": None,
    },
    {
        "title": "【__3__/__4__】初期設定と絞り込み",
        "text": (
            "登録時の初期値は次のとおりです。\n"
            "・フィルター: なし（すべての予定が対象）\n"
            "・除外ワード: 「開始」「フィードバック」\n"
            "・通知期間: 今後 __7__ 日以内\n"
            "・定刻通知: 毎日 __08:30__ / __18:00__（日本時間）\n"
            "※ `/除外` `/フィルター` `/期間` `/通知時間` で変更できます。"
        ),
        "image_url": None,
    },
    {
        "title": "【__4__/__4__】予定の確認と「提出済み」ボタン",
        "text": (
            "・`/予定` で今後の予定をいつでも確認できます\n"
            "・通知の下にある「提出・回答が済んだ予定を選択」メニューから、終わった課題を選べます\n"
            "・提出済みにした予定は以後の通知やリマインドから外れます\n"
            "・`/提出済み 一覧` `/提出済み 追加` `/提出済み 取り消し` でも管理できます"
        ),
        "image_url": None,
    },
]


def build_guide_embed(pages: list[dict], page_idx: int) -> discord.Embed:
    page = pages[page_idx]
    embed = discord.Embed(title=page["title"], description=page["text"])
    if page.get("image_url"):
        embed.set_image(url=page["image_url"])
    if len(pages) > 1:
        embed.set_footer(text=f"ページ {page_idx + 1} / {len(pages)}")
    return embed


class GuidePagerView(discord.ui.View):
    """ガイドを1ページずつEmbedで表示し、前へ／次へボタンで移動する"""

    def __init__(self, pages: list[dict], user_id: Optional[int] = None, page_idx: int = 0):
        super().__init__(timeout=300)
        self.pages = pages
        self.user_id = user_id
        self.page_idx = page_idx
        self._sync_buttons()

    def _sync_buttons(self):
        self.clear_items()
        if len(self.pages) <= 1:
            return
        prev_btn = discord.ui.Button(label="前へ", style=discord.ButtonStyle.secondary, disabled=self.page_idx <= 0)
        prev_btn.callback = self._on_prev
        next_btn = discord.ui.Button(
            label="次へ",
            style=discord.ButtonStyle.secondary,
            disabled=self.page_idx >= len(self.pages) - 1,
        )
        next_btn.callback = self._on_next
        self.add_item(prev_btn)
        self.add_item(next_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.user_id is not None and interaction.user.id != self.user_id:
            await interaction.response.send_message("他の人のガイド操作はできません。", ephemeral=True)
            return False
        return True

    async def _on_prev(self, interaction: discord.Interaction):
        self.page_idx = max(0, self.page_idx - 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=build_guide_embed(self.pages, self.page_idx), view=self)

    async def _on_next(self, interaction: discord.Interaction):
        self.page_idx = min(len(self.pages) - 1, self.page_idx + 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=build_guide_embed(self.pages, self.page_idx), view=self)

# URL未登録のユーザーには「URLの登録」だけを案内し、登録できたら他のコマンドを案内する
URL_GUIDE_TEXT = (
    "【Moodle通知Botの使い方】\n"
    "まずは、MoodleのカレンダーURLを登録しましょう。\n"
    "\n"
    "【__1__. カレンダーURLを取得する】\n"
    "__1__. CNSのいずれかの授業から「e-ラーニング」を選び、Moodleへ移動します。\n"
    "__2__. 右上のアイコンから「カレンダー」を選択します。\n"
    "__3__. ページ下部にある「カレンダーをインポートまたはエクスポートする」を選択します。\n"
    "__4__. そのページの「カレンダーをエクスポートする」を選択します。\n"
    "__5__. 「エクスポートするイベント」は「すべてのイベント」、「期間」は「最近及び次の__60__日間」を選択します。\n"
    "__6__. その状態で「カレンダーURLを取得する」を選択し、表示されたURLをコピーします。\n"
    "\n"
    "【__2__. Botに登録する】\n"
    "BotとのDMで `/登録` を実行し、開いた入力欄にURLを貼り付けて送信します。\n"
    "\n"
    "🔴 このURLは【あなた専用の鍵】です。知られると、あなたの予定を他の人に見られてしまいます。"
    "他の人には見せないでください。\n"
    "※登録できるのは、大学のMoodleのURL（https://〜）のみです。\n"
    "※登録が終わると、使えるコマンドの説明が表示されます。"
)

# URL登録済みのユーザーには、URL登録以外のコマンドを案内する
COMMANDS_GUIDE_TEXT = (
    "【Moodle通知Botの使い方】\n"
    "登録できました。以後は、新しい予定などを自動でお知らせします。\n"
    "手動で確認したいときはBotとのDMで `/予定` を実行してください。\n"
    "\n"
    "【コマンド一覧（すべてBotとのDM専用）】\n"
    "・`/予定` … 今後の予定を今すぐ確認します\n"
    "・`/フィルター 追加 <単語>` … 通知してほしい授業名や「課題」「小テスト」などの単語を登録します"
    "（`/フィルター 一覧` で確認、`/フィルター 削除` で削除）\n"
    "・`/除外 追加 <単語>` … 通知したくない単語を登録します（フィルターより優先されます）\n"
    "・`/期間 設定 <日数>` … 通知する予定を、今後◯日以内に絞ります（`/期間 解除` で解除）\n"
    "・`/通知時間 設定 <時刻>` … 毎日の定刻通知の時刻を変更します"
    "（初期設定は __08:30__ と __18:00__。`/通知時間 オフ` で停止）\n"
    "・`/登録解除` … 登録したURLと設定を削除します\n"
    "\n"
    "【届く通知】\n"
    "・新しい予定が見つかったとき\n"
    "・提出期限の__1__時間前\n"
    "・毎日の定刻通知（今後__1__週間の予定のまとめ）\n"
    "※時刻はすべて日本時間です。"
)

NEED_REGISTER_TEXT = (
    "先に `/登録` で、MoodleのカレンダーURLを登録してください。\n"
    "取得方法は `/使い方` で確認できます。"
)

LEGACY_TEXT = (
    "コマンドの入力方法が変わりました。「!」ではなく、「/」を入力すると、"
    "使えるコマンドの候補が表示されます。\n例: `/開始`　`/使い方`　`/登録`　`/予定`"
)

NOT_BOT_DM_TEXT = "BotとのDMで実行してください。手順は `/開始` で確認できます。"


def help_texts(user_id: int) -> list:
    """URL未登録ならURL登録の説明のみ、登録済みならそれ以外のコマンドの説明のみ"""
    return [COMMANDS_GUIDE_TEXT] if user_id in user_urls else [URL_GUIDE_TEXT]


# --------------------------------------------------
# 共通の小道具
# --------------------------------------------------
_URL_RE = re.compile(r"https?://[^\s'\")>]+")
_REQ_URL_RE = re.compile(r"(url: )\S+")  # urllib3の「Max retries exceeded with url: /path?...」
_TOKEN_RE = re.compile(r"(authtoken=)[^&\s'\")]+", re.IGNORECASE)


def redact(text: str) -> str:
    """ログに出す文章から、URLや認証トークンを伏せる"""
    text = _URL_RE.sub("[URL]", text)
    text = _REQ_URL_RE.sub(r"\1[URL]", text)
    return _TOKEN_RE.sub(r"\1[REDACTED]", text)


def log_unexpected(context: str, exc: BaseException):
    """想定外の例外を、URL・トークンを伏せたうえでターミナルに出す"""
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    log.error("%s で想定外のエラー:\n%s", context, redact(tb))


def chunk_lines(header: str, lines: list, limit: int = 1900) -> list:
    """2000文字制限に収まるよう、行単位でメッセージを分割する。

    通知済みとして記録する以上、途中で切り捨てると予定が届かないまま
    履歴だけ残ってしまうため、切り捨てではなく分割して全件送る。
    """
    chunks, current = [], header + "\n"
    for line in lines:
        line = line[: limit - 1]
        if len(current) + len(line) + 1 > limit:
            chunks.append(current.rstrip())
            current = ""
        current += line + "\n"
    chunks.append(current.rstrip())
    return chunks


def parse_hhmm(text: str) -> Optional[str]:
    """'8:30' '08:30' '８：３０' などを '08:30' に直す。不正ならNone"""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", unicodedata.normalize("NFKC", text).strip())
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        return None
    return f"{hour:02d}:{minute:02d}"


def validate_word(word: str) -> Optional[str]:
    """フィルター／除外ワードとして登録してよいか検査する。問題なければNone"""
    if not word:
        return "空の単語は登録できません。"
    if len(word) > MAX_WORD_LENGTH:
        return f"単語は{MAX_WORD_LENGTH}文字以内にしてください。"
    # 改行や、目に見えない文字（ゼロ幅スペースなど）は受け付けない
    if any(unicodedata.category(c).startswith("C") for c in word):
        return "使用できない文字（改行や目に見えない文字など）が含まれています。"
    return None


def short(word: str) -> str:
    """返信に入力を含めるとき、長すぎる入力で2000文字を超えないように切り詰める"""
    return word if len(word) <= MAX_WORD_LENGTH else word[:MAX_WORD_LENGTH] + "…"


@dataclass(frozen=True)
class Prefs:
    """ユーザーごとの絞り込み設定"""

    words: list  # フィルター（空なら全予定）
    excludes: list  # 除外ワード
    max_days: Optional[int]  # 期間（今後何日以内か）。Noneなら制限なし


def load_prefs(user_id: int) -> Prefs:
    return Prefs(
        words=database.get_filter_words(user_id),
        excludes=database.get_exclude_words(user_id),
        max_days=database.get_period_days(user_id),
    )


syllabus_client = syllabus.YamanashiSyllabusClient()
course_resolver = syllabus.CourseNameResolver(syllabus_client)


async def notify_admin(text: str) -> None:
    """ADMIN_USER_ID が未設定なら何もしない。DM失敗は握りつぶしてログのみ"""
    if not ADMIN_USER_ID:
        return
    try:
        user = bot.get_user(ADMIN_USER_ID) or await bot.fetch_user(ADMIN_USER_ID)
        await user.send(text)
    except Exception as e:
        log.warning("管理者 %s へのDM送信に失敗: %s", ADMIN_USER_ID, type(e).__name__)


async def handle_health_action(user_id: int, action: health_module.HealthAction) -> None:
    """
    NOTIFY_INVALID  : URLが無効の可能性をDM（URLは書かない）
    NOTIFY_RECOVERED: 復旧DM
    DM失敗（Forbidden等）は握りつぶす。Discordのユーザー取得は、DMが必要なときだけ行う。
    """
    if action == health_module.HealthAction.NOTIFY_INVALID:
        msg = (
            "🔴 【MoodleのカレンダーURLが無効になっている可能性があります】\n"
            "しばらく通知が届かない場合は、Moodleでカレンダーのエクスポート用URLを"
            "取得し直し、BotとのDMで `/登録` を実行して再登録してください。\n"
            "（URLには認証トークンが含まれているため、Moodleのパスワード変更等で無効になることがあります）"
        )
    elif action == health_module.HealthAction.NOTIFY_RECOVERED:
        msg = "🟢 Moodleの通知を再開しました。"
    else:
        return

    try:
        user = bot.get_user(user_id) or await bot.fetch_user(user_id)
        await user.send(msg)
    except (discord.Forbidden, discord.HTTPException):
        pass
    except Exception as e:
        log.warning("ヘルスアクションのDM送信に失敗 (user=%s): %s", user_id, type(e).__name__)


async def fetch_for_user_with_health(
    user_id: int,
    url: str,
    prefs: "Prefs",
    now: datetime.datetime,
) -> Optional[moodle.FetchResult]:
    """自動処理用の取得。失敗は health_module で管理し、必要なときだけ案内DMを送る。
    失敗、またはヘルスチェックによる取得見送りのときは None を返す。"""
    now_utc = now.astimezone(timezone.utc)
    if not health_module.should_fetch(user_id, now_utc):
        return None

    try:
        result = await asyncio.to_thread(
            moodle.fetch_events,
            url,
            prefs.words,
            now,
            prefs.excludes,
            prefs.max_days,
            course_resolver,
        )
    except MoodleError as e:
        # 自動処理なので、エラーそのものはDMせずログにだけ出す（メンテナンス中の連投防止）
        log.warning("ユーザー %s の取得に失敗 (%s): %s", user_id, e.kind.value, e)
        action = health_module.record_failure(user_id, e.kind, now_utc)
        if action == health_module.HealthAction.NOTIFY_INVALID:
            research.record_event(user_id, "url_invalid")
        await handle_health_action(user_id, action)
        return None

    action = health_module.record_success(user_id, now_utc)
    if action == health_module.HealthAction.NOTIFY_RECOVERED:
        research.record_event(user_id, "url_recovered")
    await handle_health_action(user_id, action)
    return result


async def fetch_for_user(url: str, prefs: "Prefs", now=None) -> moodle.FetchResult:
    """既存の手動コマンド（/moodle）から呼ばれる版。ヘルス管理なし・MoodleErrorをそのまま伝播。"""
    return await asyncio.to_thread(
        moodle.fetch_events,
        url,
        prefs.words,
        now,
        prefs.excludes,
        prefs.max_days,
        course_resolver,
    )



def explain_empty(result: moodle.FetchResult, prefs: Prefs) -> str:
    """予定が0件だったとき、どの段階で0になったかを説明する文を作る"""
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
            parts.append(
                f"期間設定（今後{prefs.max_days}日以内）の範囲外: {result.beyond_period}件"
            )
        if result.excluded:
            parts.append(f"除外ワードで除外: {result.excluded}件")
        unmatched = result.upcoming - result.beyond_period - result.excluded
        if unmatched > 0:
            parts.append(f"フィルターに一致しない: {unmatched}件")
        reason = "これからの予定はありますが、すべて対象外になりました。\n" + "\n".join(
            f"・{p}" for p in parts
        )

    filters = "、".join(prefs.words) if prefs.words else "なし（すべての予定が対象）"
    excludes = "、".join(prefs.excludes) if prefs.excludes else "なし"
    period = f"今後{prefs.max_days}日以内" if prefs.max_days else "制限なし"
    return (
        f"現在、これからの予定はありません。\n{reason}\n{stats}\n"
        f"フィルター: {filters}\n除外ワード: {excludes}\n期間: {period}"
    )


def format_with_remaining(ev: moodle.MoodleEvent, now: datetime.datetime) -> str:
    """期限間近の通知用。予定の表示に「あと◯分」を付ける"""
    due = ev.due_at(now)
    minutes = max(int((due - now).total_seconds() // 60), 0) if due else 0
    return f"{ev.format()}（あと{minutes}分）"


def install_links(app_id: int) -> dict:
    """Botを導入するためのリンク。
    user : 自分のアカウントに追加する（ユーザーインストール。サーバーは不要）
    guild: サーバーに追加する
    """
    base = f"https://discord.com/oauth2/authorize?client_id={app_id}"
    return {
        "user": f"{base}&integration_type=1&scope=applications.commands",
        "guild": f"{base}&integration_type=0&scope=bot+applications.commands",
    }


# --------------------------------------------------
# Discordのクライアント本体
# --------------------------------------------------
class MoodleBot(discord.Client):
    def __init__(self):
        # - メッセージ内容の権限（特権インテント）は不要。スラッシュコマンドを使うため。
        # - allowed_mentions=none: Botの発言に含まれる @everyone などで、実際に通知が飛ばないようにする
        super().__init__(
            intents=discord.Intents.default(),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        # コマンドの変更があったときだけ、Discordへ再登録（同期）する
        stored = database.get_meta("commands_version")
        if SYNC_COMMANDS or stored != COMMANDS_VERSION:
            synced = await self.tree.sync()
            database.set_meta("commands_version", COMMANDS_VERSION)
            log.info("スラッシュコマンドをDiscordに同期しました（%d件）", len(synced))
        else:
            log.info("スラッシュコマンドは同期済みです（バージョン %s）", COMMANDS_VERSION)

        # 永続ビューを登録（再起動後もセレクトメニュー・同意ボタンを受け取れるようにする）
        self.add_view(SubmitSelectView())
        self.add_view(ResearchConsentView())

        # 導入リンクをターミナルに表示する
        if self.application_id:
            links = install_links(self.application_id)
            print("【導入リンク】")
            print(f"  自分のアカウントに追加（サーバー不要）: {links['user']}")
            print(f"  サーバーに追加                        : {links['guild']}")


bot = MoodleBot()
tree = bot.tree


def everywhere(obj):
    """コマンドを、次のすべてで使えるようにする。
    ・導入方法: サーバーへの導入 / ユーザーインストール（自分のアカウントへの追加）
    ・使う場所: サーバー / Botとの個人DM / 他の人とのDM・グループDM
    """
    app_commands.allowed_installs(guilds=True, users=True)(obj)
    app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)(obj)
    return obj


def dm_only(obj):
    """コマンドをBotとの1対1のDMでのみ表示・使用できるようにする。"""
    app_commands.allowed_installs(guilds=True, users=True)(obj)
    app_commands.allowed_contexts(guilds=False, dms=True, private_channels=False)(obj)
    return obj


# --------------------------------------------------
# 返信・実行場所チェックの共通処理
# --------------------------------------------------
def is_bot_dm(interaction) -> bool:
    """Botとの1対1のDMかどうかを判定する"""
    if getattr(interaction, "guild_id", None) is not None:
        return False
    ctx = getattr(interaction, "context", None)
    if ctx is not None:
        return bool(getattr(ctx, "dm_channel", False))
    return isinstance(getattr(interaction, "channel", None), discord.DMChannel)


async def ensure_bot_dm(interaction) -> bool:
    """Bot DMでなければ本人のみに案内を返してFalseを返す"""
    if is_bot_dm(interaction):
        return True
    await send(interaction, NOT_BOT_DM_TEXT, ephemeral=True)
    return False


def use_ephemeral(interaction) -> bool:
    """返信を「自分にだけ見える形」にするか。

    Botとの1対1のDMでは、通常のメッセージとして残す。
    サーバーや他の人とのDMでは、予定の内容が他の人に見えないよう、自分にだけ見える形にする。
    判別できないときは、安全のため「自分にだけ見える形」にする。
    """
    if is_bot_dm(interaction):
        return False
    return True


async def send(
    interaction,
    text: str,
    *,
    ephemeral: Optional[bool] = None,
    view: Optional[discord.ui.View] = None,
):
    is_ephemeral = use_ephemeral(interaction) if ephemeral is None else ephemeral
    kwargs = {"ephemeral": is_ephemeral}
    if view is not None:
        kwargs["view"] = view
    if interaction.response.is_done():
        await interaction.followup.send(text, **kwargs)
    else:
        await interaction.response.send_message(text, **kwargs)


async def send_all(interaction, texts: list, *, ephemeral: Optional[bool] = None):
    for text in texts:
        await send(interaction, text, ephemeral=ephemeral)


# --------------------------------------------------
# コマンドの中身（Discordに依存しない部分。文章を返す）
# --------------------------------------------------
def _guard(user_id: int) -> Optional[str]:
    return None if user_id in user_urls else NEED_REGISTER_TEXT


# ---- 開始・登録・登録解除 ----
def start_response_text(user_id: int, in_bot_dm: bool) -> str:
    """/開始 の返答文を返す。Bot DM外ならSTART_GUIDE_PAGES、Bot DM内なら登録状態を案内。"""
    if not in_bot_dm:
        page = START_GUIDE_PAGES[0]
        return f"{page['title']}\n{page['text']}"
    if user_id in user_urls:
        return (
            "🟢 すでにMoodleのカレンダーURLは登録済みです。\n"
            "詳しい使い方は `/使い方` で確認できます。予定を今すぐ見るには `/予定` を実行してください。"
        )
    return (
        "⚪ まだMoodleのカレンダーURLが登録されていません。\n"
        "このDMで `/登録` を実行してURLを登録してください。取得方法は `/使い方` で確認できます。"
    )


def format_initial_settings_summary(user_id: int) -> str:
    """初回登録時にDBへ保存された初期設定の要約文を返す"""
    times = database.get_notify_times(user_id)
    times_str = " / ".join(f"__{t}__" for t in times) if times else "オフ"
    period = database.get_period_days(user_id)
    period_str = f"今後 __{period}__ 日以内" if period else "制限なし"
    excludes = database.get_exclude_words(user_id)
    excludes_str = "、".join(excludes) if excludes else "なし"
    filters = database.get_filter_words(user_id)
    filters_str = "、".join(filters) if filters else "なし（すべての予定が対象）"
    return (
        "【初期設定を保存しました】\n"
        f"・定刻通知: 毎日 {times_str}（日本時間）\n"
        f"・通知期間: {period_str}\n"
        f"・除外ワード: {excludes_str}\n"
        f"・フィルター: {filters_str}\n"
        "※あとから `/通知時間` `/期間` `/除外` `/フィルター` で変更できます。"
    )


def has_research_consent(user_id: int) -> bool:
    """研究協力に現行バージョンで同意済みか"""
    return research.is_user_agreed(user_id)


def delete_research_data(user_id: int) -> None:
    """該当ユーザーの仮名IDに紐づく研究データを削除する"""
    pid = research.compute_pid(user_id)
    database.delete_research_data_by_pid(user_id, pid)


def register_url(user_id: int, url: str) -> tuple:
    """URLを検査して登録する。戻り値: (成功したか, 返信文, 新規ユーザーか)"""
    url = (url or "").strip()
    problem = moodle.check_url(url)
    if problem:
        # 入力されたURL（認証トークン入り）は返信に含めない
        return False, f"🔴 {problem}\n取得方法は `/使い方` で確認できます。", False
    user_urls[user_id] = url
    is_new = database.save_user_url(user_id, url)
    database.clear_dm_block(user_id)  # 本人が操作してきたので、DM拒否中の記録は解除する
    health_module.reset(user_id)  # URL更新でヘルス状態をリセット
    research.record_event(user_id, "register", first=is_new)
    message = (
        "🟢 MoodleのカレンダーURLを登録しました。"
        if is_new
        else "🟢 MoodleのカレンダーURLを更新しました。"
    )
    return True, message, is_new


def unregister_user(user_id: int, *, delete_research: bool = False) -> bool:
    """ユーザー登録と関連データを削除する。未登録ならFalse"""
    if user_id not in user_urls:
        return False
    research.record_event(user_id, "unregister")
    del user_urls[user_id]
    database.delete_user_url(user_id)  # フィルター・設定・通知履歴なども削除される（user_healthも含む）
    health_module.reset(user_id)  # メモリ上のヘルス状態もリセット
    if delete_research:
        delete_research_data(user_id)
    return True


# ---- フィルター／除外ワード ----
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
    empty_text=(
        "現在、フィルターは未設定です。【すべての予定】が通知・表示されます。\n"
        "※絞り込む場合: `/フィルター 追加 <単語>`"
    ),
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
    empty_text=(
        "現在、除外ワードは設定されていません。\n"
        "※追加する場合: `/除外 追加 <単語>`"
    ),
    notes="\n※除外ワードを含む予定は、フィルターに一致しても通知されません",
    get=database.get_exclude_words,
    add=database.add_exclude_word,
    delete=database.delete_exclude_word,
    added="🟢 除外ワードに「{word}」を追加しました。",
    removed="⚪ 除外ワードから「{word}」を削除しました。",
)


def words_list_text(kind: WordKind, user_id: int) -> str:
    guard = _guard(user_id)
    if guard:
        return guard
    words = kind.get(user_id)
    if not words:
        return kind.empty_text
    msg = kind.header + "\n" + "".join(f"・{w}：{kind.mark}\n" for w in words)
    msg += "\n※大文字小文字・全角半角は区別しません"
    msg += f"\n※追加: `/{kind.cmd} 追加 <単語>`　削除: `/{kind.cmd} 削除 <単語>`"
    msg += kind.notes
    return msg


def add_word_text(kind: WordKind, user_id: int, word: str) -> str:
    guard = _guard(user_id)
    if guard:
        return guard
    word = (word or "").strip()
    problem = validate_word(word)
    if problem:
        return f"🔴 {problem}"
    words = kind.get(user_id)
    # 大文字小文字・全角半角の違いだけの重複は登録しない
    if any(moodle.normalize_text(w) == moodle.normalize_text(word) for w in words):
        return f"「{word}」は既に登録されています。"
    if len(words) >= MAX_WORDS_PER_LIST:
        return (
            f"🔴 登録できるのは最大 __{MAX_WORDS_PER_LIST}__ 個までです。"
            f"不要なものを `/{kind.cmd} 削除` で削除してから追加してください。"
        )
    kind.add(user_id, word)
    return kind.added.format(word=word)


def delete_word_text(kind: WordKind, user_id: int, word: str) -> str:
    guard = _guard(user_id)
    if guard:
        return guard
    word = (word or "").strip()
    # 登録時の表記と大文字小文字が違っていても削除できる
    target = next(
        (w for w in kind.get(user_id) if moodle.normalize_text(w) == moodle.normalize_text(word)),
        None,
    )
    if target is None:
        return f"「{short(word)}」は登録されていません。"
    kind.delete(user_id, target)
    return kind.removed.format(word=target)


def word_choices(kind: WordKind, user_id: int, current: str) -> list:
    """削除コマンドの入力候補（登録済みの単語のうち、入力途中の文字を含むもの）"""
    needle = moodle.normalize_text(current or "")
    words = [w for w in kind.get(user_id) if needle in moodle.normalize_text(w)]
    return words[:25]  # Discordの候補は最大25個


# ---- 毎日の通知時刻 ----
def notify_time_text(user_id: int) -> str:
    guard = _guard(user_id)
    if guard:
        return guard
    current = database.get_notify_times(user_id)
    period = database.get_period_days(user_id)
    days = min(period, DIGEST_MAX_DAYS) if period else DIGEST_MAX_DAYS
    if current:
        times_str = " / ".join(f"__{t}__" for t in current)
        head = (
            f"【定刻通知の設定】\n毎日 {times_str} に、"
            f"今後 __{days}__ 日間の予定一覧をお知らせします。\n"
        )
    else:
        head = "【定刻通知の設定】\n現在、定刻通知は【オフ】です。\n"
    return (
        head
        + f"\n※変更: `/通知時間 設定`（最大 __{MAX_NOTIFY_TIMES}__ つ。例: 8:30 18:00）"
        + "\n※停止: `/通知時間 オフ`　初期設定に戻す: `/通知時間 初期化`"
        + "\n※時刻は日本時間です。対象の予定が1件もない時は送信されません。"
    )


def set_notify_times_text(user_id: int, raw: str) -> str:
    guard = _guard(user_id)
    if guard:
        return guard
    text = unicodedata.normalize("NFKC", raw or "").strip()
    tokens = [t for t in re.split(r"[\s,、，]+", text) if t]
    parsed = [parse_hhmm(t) for t in tokens]
    if not tokens or None in parsed:
        return (
            "時刻は `8:30` のように指定してください（0:00〜23:59）。\n"
            "複数ならスペースで区切ります。例: `8:30 18:00`"
        )
    unique = sorted(set(parsed))
    if len(unique) > MAX_NOTIFY_TIMES:
        return f"登録できる時刻は最大{MAX_NOTIFY_TIMES}つまでです。"
    database.set_notify_times(user_id, unique)
    times_str = " / ".join(f"__{t}__" for t in unique)
    return f"🟢 定刻通知を毎日 {times_str} に設定しました。"


def notify_time_off_text(user_id: int) -> str:
    guard = _guard(user_id)
    if guard:
        return guard
    database.set_notify_times(user_id, [])
    return "定刻通知をオフにしました。再開は `/通知時間 初期化` または `/通知時間 設定` です。"


def notify_time_reset_text(user_id: int) -> str:
    guard = _guard(user_id)
    if guard:
        return guard
    database.set_notify_times(user_id, None)
    return f"定刻通知を初期設定（毎日 {' / '.join(database.get_notify_times(user_id))}）に戻しました。"


# ---- 通知する期間 ----
_PERIOD_NOTE = (
    "\n※期間を広げても、カレンダーURLを発行したときの期間（Moodleのエクスポート範囲）"
    "より先の予定は取得できません。"
)


def period_text(user_id: int) -> str:
    guard = _guard(user_id)
    if guard:
        return guard
    days = database.get_period_days(user_id)
    if days:
        return (
            f"通知する予定の期間: 今後 __{days}__ 日以内\n"
            "※変更: `/期間 設定`　解除: `/期間 解除`" + _PERIOD_NOTE
        )
    return (
        "通知する予定の期間: 【制限なし】（カレンダーにある今後の予定すべて）\n"
        "※絞り込む場合: `/期間 設定`（例: 7日）" + _PERIOD_NOTE
    )


def set_period_text(user_id: int, days) -> str:
    guard = _guard(user_id)
    if guard:
        return guard
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 365:
        return "日数は1〜365の数字で指定してください。\n例: 7"
    database.set_period_days(user_id, days)
    return f"🟢 通知する予定を今後 __{days}__ 日以内に絞りました。" + _PERIOD_NOTE


def clear_period_text(user_id: int) -> str:
    guard = _guard(user_id)
    if guard:
        return guard
    database.set_period_days(user_id, None)
    return "期間の制限を解除しました。"


# --------------------------------------------------
# 提出済み機能（除外・セレクトメニュー・永続ビュー・/提出済みコマンド）
# --------------------------------------------------
SUBMIT_SELECT_CUSTOM_ID = "submit_select_v1"


def filter_unsubmitted(user_id: int, events: list[moodle.MoodleEvent]) -> list[moodle.MoodleEvent]:
    """提出済みの予定を除外する"""
    submitted = database.get_submitted_hashes(user_id)
    if not submitted:
        return events
    return [
        e
        for e in events
        if not (moodle.requires_action(e.summary) and database.hash_uid(e.uid) in submitted)
    ]


def _event_due_dt(ev: moodle.MoodleEvent, now: datetime.datetime) -> datetime.datetime:
    return ev.due_at(now) or ev.start


def _event_label(ev: moodle.MoodleEvent) -> str:
    if ev.course:
        return f"【{ev.course}】{ev.summary}"[:100]
    return ev.summary[:100]


def _format_due_jst(dt: datetime.datetime, all_day: bool = False) -> str:
    jst = dt.astimezone(moodle.JST)
    return jst.strftime("%m/%d 終日") if all_day else jst.strftime("%m/%d %H:%M")


def _build_action_options(
    user_id: int,
    action_events: list[moodle.MoodleEvent],
    now: datetime.datetime,
) -> list[discord.SelectOption]:
    options = []
    for ev in action_events[:25]:
        due_dt = _event_due_dt(ev, now)
        due_utc = due_dt.astimezone(timezone.utc).strftime(database._TS)
        uid_hash = database.hash_uid(ev.uid)
        label_db = _event_label(ev)
        ref_id = database.create_pending_action(user_id, uid_hash, label_db, due_utc)
        due_str = _format_due_jst(due_dt, ev.all_day)
        desc = f"{ev.course} / {due_str}" if ev.course else due_str
        options.append(
            discord.SelectOption(
                label=(ev.summary or "予定")[:100],
                description=desc[:100],
                value=ref_id,
            )
        )
    return options


class SubmitSelectView(discord.ui.View):
    """通知メッセージに付与する提出済み選択メニュー（永続ビュー）"""

    def __init__(self, options: Optional[list[discord.SelectOption]] = None):
        super().__init__(timeout=None)
        opts = options or [discord.SelectOption(label="placeholder", value="__placeholder__")]
        select = discord.ui.Select(
            custom_id=SUBMIT_SELECT_CUSTOM_ID,
            placeholder="提出・回答が済んだ予定を選択",
            min_values=1,
            max_values=len(opts),
            options=opts,
        )
        select.callback = self._on_select
        self.add_item(select)

    async def _on_select(self, interaction: discord.Interaction):
        values = list(interaction.data.get("values", [])) if interaction.data else []
        count = database.consume_pending_actions(interaction.user.id, values)
        if count > 0:
            await interaction.response.send_message(
                f"🟢 __{count}__ 件を提出済みにしました。取り消すには `/提出済み 取り消し`",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "⚪ 期限が切れたメニューです。`/予定` または `/提出済み 追加` から選び直してください。",
                ephemeral=True,
            )


def prepare_notification_payload(
    user_id: int,
    events: list[moodle.MoodleEvent],
    now: datetime.datetime,
    header: str,
) -> tuple[list[str], Optional[discord.ui.View]]:
    """通知メッセージのチャンク群と、必要な場合は提出済みセレクトメニューを返す"""
    chunks = moodle.format_events(events, now, header=header)
    action_events = sorted(
        (ev for ev in events if moodle.requires_action(ev.summary)),
        key=lambda ev: _event_due_dt(ev, now),
    )
    if not action_events:
        return chunks, None

    options = _build_action_options(user_id, action_events, now)
    view = SubmitSelectView(options=options)
    overflow = len(action_events) - 25
    if overflow > 0 and chunks:
        note = f"\nほかに __{overflow}__ 件あります。`/提出済み 追加` で選べます"
        if len(chunks[-1]) + len(note) <= 2000:
            chunks[-1] += note
        else:
            chunks.append(note.lstrip())
    return chunks, view


# --------------------------------------------------
# DM通知の送信
# --------------------------------------------------
async def deliver_chunks(
    user_id: int,
    chunks: list[str],
    now: datetime.datetime,
    *,
    last_view: Optional[discord.ui.View] = None,
) -> bool:
    """ユーザーにDMで通知する（複数チャンク対応）。成功したらTrue。

    DMを拒否されている場合は DM_RETRY_HOURS 時間後まで再送を見送る。
    """
    try:
        user = bot.get_user(user_id) or await bot.fetch_user(user_id)
        for idx, chunk in enumerate(chunks):
            is_last = idx == len(chunks) - 1
            if is_last and last_view is not None:
                await user.send(chunk, view=last_view)
            else:
                await user.send(chunk)
        database.record_delivery("discord_dm", True, now)
    except discord.Forbidden:
        database.record_delivery("discord_dm", False, now)
        retry_after = now + datetime.timedelta(hours=DM_RETRY_HOURS)
        database.block_dm(user_id, retry_after)
        log.warning(
            "ユーザー %s はDMを受け付けていません。%s 以降に再試行します。",
            user_id,
            retry_after.strftime("%Y-%m-%d %H:%M"),
        )
        return False
    except Exception as e:
        log.warning("ユーザー %s への送信失敗: %s", user_id, redact(str(e)))
        return False
    database.clear_dm_block(user_id)
    return True


async def deliver(user_id: int, header: str, lines: list, now: datetime.datetime) -> bool:
    return await deliver_chunks(user_id, chunk_lines(header, lines), now)


# --------------------------------------------------
# 定期実行ループ①：新着・期限間近の通知
# --------------------------------------------------
async def check_user(user_id: int, target_url: str, now: datetime.datetime):
    """1人分の自動チェック"""
    # DM拒否中のユーザーは、再送予定日時まで取得も通知も見送る
    if database.is_dm_blocked(user_id, now):
        return

    # 1. Moodleから取得
    prefs = load_prefs(user_id)
    result = await fetch_for_user_with_health(user_id, target_url, prefs, now)
    if result is None:
        return

    # 2. 提出期限が近い予定（未リマインド・未提出のもの）があれば、この回はそれだけ通知する
    reminded = database.get_reminded_keys(user_id)
    due_soon = [
        ev
        for ev in result.events
        if ev.is_due_soon(now, REMINDER_BEFORE_MINUTES)
        and ev.reminder_key(now) not in reminded
    ]
    due_soon = filter_unsubmitted(user_id, due_soon)
    if due_soon:
        chunks, view = prepare_notification_payload(
            user_id,
            due_soon,
            now,
            header=f"【提出期限が近い予定（{REMINDER_BEFORE_MINUTES}分以内）】",
        )
        ok = await deliver_chunks(user_id, chunks, now, last_view=view)
        if ok:
            database.mark_reminded(user_id, [ev.reminder_key(now) for ev in due_soon])
            # 新着として重複通知しないよう、通知済みにもしておく
            database.mark_notified(user_id, [ev.key for ev in due_soon])
        return  # 新着の通知は次回のチェックに回す

    # 3. 通常の新着通知（通知済み・提出済みを除外）
    notified = database.get_notified_keys(user_id)
    new_events = [ev for ev in result.events if ev.key not in notified]
    new_events = filter_unsubmitted(user_id, new_events)
    if not new_events:
        return

    # 成功したときだけ通知済みとして記録する
    chunks, view = prepare_notification_payload(
        user_id,
        new_events,
        now,
        header="【定期通知：Moodle 新しい予定】",
    )
    if await deliver_chunks(user_id, chunks, now, last_view=view):
        database.mark_notified(user_id, [ev.key for ev in new_events])


# 同時リクエスト数制限のためのセマフォ
_fetch_semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)


async def check_user_limited(user_id: int, target_url: str, now: datetime.datetime):
    async with _fetch_semaphore:
        await check_user(user_id, target_url, now)


@tasks.loop(minutes=CHECK_INTERVAL_MINUTES)
async def auto_check_moodle():
    now = datetime.datetime.now(moodle.JST)
    tasks = [
        check_user_limited(user_id, target_url, now)
        for user_id, target_url in list(user_urls.items())
    ]
    if tasks:
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for r, (uid, _) in zip(results, list(user_urls.items())):
            if isinstance(r, Exception):
                log_unexpected(f"ユーザー {uid} の自動チェック", r)

    # シラバス障害（解析失敗の連続）があれば、管理者に1回だけ知らせる
    try:
        alert = syllabus.syllabus_health.consume_alert(now)
        if alert:
            await notify_admin(alert)
    except Exception as e:
        log_unexpected("シラバス管理者アラート", e)


# --------------------------------------------------
# 定期実行ループ②：定刻通知（毎日、設定した時刻に今後の予定一覧を送る）
# 上の新着・期限間近の通知とは独立して動く（通知済み管理も別）。
# --------------------------------------------------
def due_slots(user_id: int, now: datetime.datetime) -> list:
    """今送るべき定刻通知を [(slot, 'HH:MM'), ...] で返す。

    定刻を過ぎても DIGEST_GRACE_MINUTES 分以内なら対象にする（再起動・障害からの復帰用）。
    日付をまたぐ場合（23:50設定で0:10に起動など）も拾えるよう、前日分も見る。
    """
    sent = database.get_digest_sent(user_id)
    grace = datetime.timedelta(minutes=DIGEST_GRACE_MINUTES)
    result = []
    for hhmm in database.get_notify_times(user_id):
        hour, minute = map(int, hhmm.split(":"))
        for day_offset in (0, 1):
            base = now - datetime.timedelta(days=day_offset)
            scheduled = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if scheduled <= now < scheduled + grace:
                slot = f"{base:%Y-%m-%d} {hhmm}"
                if slot not in sent:
                    result.append((slot, hhmm))
    return result


async def digest_user(user_id: int, target_url: str, now: datetime.datetime):
    """1人分の定刻通知"""
    if database.is_dm_blocked(user_id, now):
        return

    due = due_slots(user_id, now)
    if not due:
        return
    # 失敗直後は、DIGEST_RETRY_MINUTES 分あけてから再試行する（Moodleを連打しない）
    if now < _digest_retry_at.get(user_id, now):
        return

    prefs = load_prefs(user_id)
    result = await fetch_for_user_with_health(user_id, target_url, prefs, now)
    if result is None:
        # 失敗、またはヘルスチェックによる取得見送り。少し待ってから再試行する
        _digest_retry_at[user_id] = now + datetime.timedelta(minutes=DIGEST_RETRY_MINUTES)
        return

    # 定刻通知に載せるのは「今後 days 日以内」の予定（提出済みを除外）
    days = min(prefs.max_days, DIGEST_MAX_DAYS) if prefs.max_days else DIGEST_MAX_DAYS
    horizon = now + datetime.timedelta(days=days)
    events = filter_unsubmitted(user_id, [ev for ev in result.events if ev.start <= horizon])

    # 予定が1件もない回は送らない（空の通知で煩わせない）。その回は送信済みとして扱う
    if events:
        latest_hhmm = max(hhmm for _, hhmm in due)
        chunks, view = prepare_notification_payload(
            user_id,
            events,
            now,
            header=f"【定刻通知 {latest_hhmm}：今後{days}日間の予定】",
        )
        ok = await deliver_chunks(user_id, chunks, now, last_view=view)
        if not ok:
            if database.is_dm_blocked(user_id, now):
                pass  # DM拒否 → 再送は120時間後。この回は諦める
            else:
                # Discord側の一時的な不調など。少し待って再試行する
                _digest_retry_at[user_id] = now + datetime.timedelta(
                    minutes=DIGEST_RETRY_MINUTES
                )
                return

    database.mark_digest_sent(user_id, [slot for slot, _ in due])
    _digest_retry_at.pop(user_id, None)


async def digest_user_limited(user_id: int, target_url: str, now: datetime.datetime):
    async with _fetch_semaphore:
        await digest_user(user_id, target_url, now)


@tasks.loop(minutes=1)
async def scheduled_digest():
    now = datetime.datetime.now(moodle.JST)
    tasks = [
        digest_user_limited(user_id, target_url, now)
        for user_id, target_url in list(user_urls.items())
    ]
    if tasks:
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for r, (uid, _) in zip(results, list(user_urls.items())):
            if isinstance(r, Exception):
                log_unexpected(f"ユーザー {uid} の定刻通知", r)
                _digest_retry_at[uid] = now + datetime.timedelta(minutes=DIGEST_RETRY_MINUTES)


# --------------------------------------------------
# 定期実行ループ③：日次メンテナンス（午前3:30 JST）
# 古い通知履歴・ログのクリーンアップ、DBバックアップを実行
# --------------------------------------------------
_MAINTENANCE_TIME = datetime.time(hour=3, minute=30, tzinfo=moodle.JST)


@tasks.loop(time=_MAINTENANCE_TIME)
async def daily_maintenance():
    log.info("日次メンテナンスを開始します...")
    now = datetime.datetime.now(moodle.JST)

    # 1. 古いレコードの削除
    try:
        await asyncio.to_thread(database.cleanup_old_records, now)
        log.info("古いDBレコードのクリーンアップ完了")
    except Exception as e:
        log_unexpected("日次メンテナンス: DBクリーンアップ", e)

    # 2. DBバックアップ
    try:
        backup_path = await asyncio.to_thread(database.backup_db)
        if backup_path:
            log.info("日次DBバックアップ完了: %s", backup_path)
    except Exception as e:
        log_unexpected("日次メンテナンス: DBバックアップ", e)

    # 3. シラバスヘルスのアラート通知確認
    try:
        alert = syllabus.syllabus_health.consume_alert(now)
        if alert:
            await notify_admin(alert)
    except Exception as e:
        log_unexpected("日次メンテナンス: シラバスアラート", e)


# --------------------------------------------------
# イベント
# --------------------------------------------------
@bot.event
async def on_ready():
    print(f"Botが開通しました: {bot.user.name}")
    # Botのステータス欄に「/使い方 で使い方を表示」を常時表示する
    await bot.change_presence(activity=discord.Game(name=STATUS_MESSAGE))
    # Bot起動時に定期タスクを開始
    if not auto_check_moodle.is_running():
        auto_check_moodle.start()
    if not scheduled_digest.is_running():
        scheduled_digest.start()
    if not daily_maintenance.is_running():
        daily_maintenance.start()
    if RESEARCH_MODE_ENABLED and not daily_survey_check.is_running():
        daily_survey_check.start()


@bot.event
async def on_message(message):
    """BotへのDMに反応する。

    ・初めてDMを送ってきたユーザーに、使い方を一度だけ自動で送る
    ・昔の「!」から始まるコマンドには、「/」に変わったことを案内する
    （コマンド自体は、スラッシュコマンドで処理される）
    """
    if message.author.bot or not isinstance(message.channel, discord.DMChannel):
        return

    user_id = message.author.id
    content = (message.content or "").strip()
    first = not database.has_seen_guide(user_id)
    if first:
        database.mark_guide_shown(user_id)

    texts = []
    if content.startswith("!"):
        texts.append(LEGACY_TEXT)
    if first:
        texts.extend(help_texts(user_id))

    if first:
        try:
            await message.channel.send(
                embed=build_guide_embed(GUIDE_PAGES, 0),
                view=GuidePagerView(GUIDE_PAGES, user_id=user_id),
            )
            texts = [t for t in texts if t not in help_texts(user_id)]
        except Exception as e:
            log.warning("ユーザー %s への初回ガイド送信に失敗: %s", user_id, type(e).__name__)

    try:
        for text in texts:
            await message.channel.send(text)
    except Exception as e:
        log.warning("ユーザー %s へのDM返信に失敗: %s", user_id, type(e).__name__)


# --------------------------------------------------
# スラッシュコマンド
# --------------------------------------------------
@everywhere
@tree.command(name="開始", description="BotとのDMの開き方を確認します")
async def cmd_start(interaction: discord.Interaction):
    if not is_bot_dm(interaction):
        embed = build_guide_embed(START_GUIDE_PAGES, 0)
        view = GuidePagerView(START_GUIDE_PAGES, user_id=interaction.user.id)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        return
    text = start_response_text(interaction.user.id, True)
    await send(interaction, text, ephemeral=True)


@everywhere
@tree.command(name="使い方", description="Botの使い方を表示します")
async def cmd_help(interaction: discord.Interaction):
    embed = build_guide_embed(GUIDE_PAGES, 0)
    view = GuidePagerView(GUIDE_PAGES, user_id=interaction.user.id)
    await interaction.response.send_message(embed=embed, view=view, ephemeral=use_ephemeral(interaction))


@dm_only
@tree.command(name="予定", description="今後の予定を今すぐ確認します（Bot DM専用）")
async def cmd_schedule(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    user_id = interaction.user.id
    url = user_urls.get(user_id)
    if not url:
        await send(interaction, NEED_REGISTER_TEXT, ephemeral=True)
        return

    # 取得に時間がかかることがあるので、いったん「処理中」にしてから本人のみに返信する
    await interaction.response.defer(ephemeral=True, thinking=True)

    prefs = load_prefs(user_id)
    try:
        result = await fetch_for_user(url, prefs)
    except moodle.MoodleError as e:
        # 手動コマンドなので、失敗はその場で本人に伝える
        await send(interaction, f"🔴 {e}", ephemeral=True)
        return

    now = datetime.datetime.now(moodle.JST)
    events = filter_unsubmitted(user_id, result.events)
    if not events:
        if result.events:
            await send(interaction, "⚪ 対象期間内の未提出の予定はありません。", ephemeral=True)
        else:
            await send(interaction, explain_empty(result, prefs), ephemeral=True)
        return
    chunks, view = prepare_notification_payload(user_id, events, now, header="【Moodle 予定一覧】")
    for idx, chunk in enumerate(chunks):
        is_last = idx == len(chunks) - 1
        await send(interaction, chunk, ephemeral=True, view=view if is_last else None)


# ---- /登録・/登録解除 ----
class UrlModal(discord.ui.Modal, title="MoodleカレンダーURLの登録"):
    """URLを入力するポップアップ。入力内容は他の人に見えない。"""

    url = discord.ui.TextInput(
        label="カレンダーURL",
        placeholder="https://… （Moodleで取得したURLを貼り付け）",
        max_length=MAX_URL_LENGTH,
    )

    async def on_submit(self, interaction: discord.Interaction):
        if not await ensure_bot_dm(interaction):
            return
        ok, message, is_new = register_url(interaction.user.id, self.url.value)
        await send(interaction, message)
        if not ok:
            return
        if is_new:
            await send(interaction, format_initial_settings_summary(interaction.user.id))
            await send(interaction, COMMANDS_GUIDE_TEXT)
        if RESEARCH_MODE_ENABLED and should_prompt_research_consent(interaction.user.id):
            await send(interaction, research_consent_message(), view=ResearchConsentView())

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        log_unexpected("URL登録", error)
        try:
            await send(interaction, "🔴 予期しないエラーが発生しました。もう一度お試しください。", ephemeral=True)
        except Exception:
            pass


@dm_only
@tree.command(name="登録", description="MoodleのカレンダーURLを登録・更新します（Bot DM専用）")
async def cmd_register(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    await interaction.response.send_modal(UrlModal())


class UnregisterView(discord.ui.View):
    """登録解除の確認ボタン"""

    def __init__(self, user_id: int, *, has_consent: bool = False):
        super().__init__(timeout=180)
        self.user_id = user_id

        btn_unregister = discord.ui.Button(
            label="解除する",
            style=discord.ButtonStyle.danger,
        )
        btn_unregister.callback = self._on_unregister
        self.add_item(btn_unregister)

        if has_consent:
            btn_unregister_all = discord.ui.Button(
                label="研究データも削除して解除する",
                style=discord.ButtonStyle.danger,
            )
            btn_unregister_all.callback = self._on_unregister_with_research
            self.add_item(btn_unregister_all)

        btn_cancel = discord.ui.Button(
            label="やめる",
            style=discord.ButtonStyle.secondary,
        )
        btn_cancel.callback = self._on_cancel
        self.add_item(btn_cancel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("他の人の操作ボタンは使えません。", ephemeral=True)
            return False
        return True

    async def _on_unregister(self, interaction: discord.Interaction):
        deleted = unregister_user(self.user_id, delete_research=False)
        msg = (
            "🟢 登録されていたURLと各種設定を削除しました。"
            if deleted
            else "⚪ 登録されているURLはありません。"
        )
        await interaction.response.edit_message(content=msg, view=None)

    async def _on_unregister_with_research(self, interaction: discord.Interaction):
        deleted = unregister_user(self.user_id, delete_research=True)
        msg = (
            "🟢 登録されていたURL・設定・研究データを削除しました。"
            if deleted
            else "⚪ 登録されているURLはありません。"
        )
        await interaction.response.edit_message(content=msg, view=None)

    async def _on_cancel(self, interaction: discord.Interaction):
        await interaction.response.edit_message(content="⚪ 登録解除を取り消しました。", view=None)


@dm_only
@tree.command(name="登録解除", description="登録したURLと設定を削除します（Bot DM専用）")
async def cmd_unregister(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    user_id = interaction.user.id
    if user_id not in user_urls:
        await send(interaction, "登録されているURLはありません。")
        return
    view = UnregisterView(user_id, has_consent=has_research_consent(user_id))
    await send(
        interaction,
        "【登録解除の確認】\n登録されているMoodleのカレンダーURL、各種設定、通知履歴を削除します。よろしいですか？",
        view=view,
    )


# ---- /フィルター ----
filter_group = dm_only(
    app_commands.Group(name="フィルター", description="通知する予定のキーワード（未設定なら全予定）")
)


@filter_group.command(name="一覧", description="登録中のフィルターを表示します")
async def cmd_filter_list(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    await send(interaction, words_list_text(FILTER_KIND, interaction.user.id))


@filter_group.command(name="追加", description="その単語を含む予定だけを通知します")
@app_commands.describe(単語="授業名や「課題」「小テスト」など（50文字まで）")
async def cmd_filter_add(interaction: discord.Interaction, 単語: str):
    if not await ensure_bot_dm(interaction):
        return
    await send(interaction, add_word_text(FILTER_KIND, interaction.user.id, 単語))


@filter_group.command(name="削除", description="フィルターの単語を削除します")
@app_commands.describe(単語="削除する単語")
async def cmd_filter_delete(interaction: discord.Interaction, 単語: str):
    if not await ensure_bot_dm(interaction):
        return
    await send(interaction, delete_word_text(FILTER_KIND, interaction.user.id, 単語))


@cmd_filter_delete.autocomplete("単語")
async def ac_filter_delete(interaction: discord.Interaction, current: str):
    words = word_choices(FILTER_KIND, interaction.user.id, current)
    return [app_commands.Choice(name=w, value=w) for w in words]


# ---- /除外 ----
exclude_group = dm_only(
    app_commands.Group(name="除外", description="通知しない予定のキーワード（フィルターより優先）")
)


@exclude_group.command(name="一覧", description="登録中の除外ワードを表示します")
async def cmd_exclude_list(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    await send(interaction, words_list_text(EXCLUDE_KIND, interaction.user.id))


@exclude_group.command(name="追加", description="その単語を含む予定を通知しません")
@app_commands.describe(単語="通知したくない単語（50文字まで）")
async def cmd_exclude_add(interaction: discord.Interaction, 単語: str):
    if not await ensure_bot_dm(interaction):
        return
    await send(interaction, add_word_text(EXCLUDE_KIND, interaction.user.id, 単語))


@exclude_group.command(name="削除", description="除外ワードを削除します")
@app_commands.describe(単語="削除する単語")
async def cmd_exclude_delete(interaction: discord.Interaction, 単語: str):
    if not await ensure_bot_dm(interaction):
        return
    await send(interaction, delete_word_text(EXCLUDE_KIND, interaction.user.id, 単語))


@cmd_exclude_delete.autocomplete("単語")
async def ac_exclude_delete(interaction: discord.Interaction, current: str):
    words = word_choices(EXCLUDE_KIND, interaction.user.id, current)
    return [app_commands.Choice(name=w, value=w) for w in words]


# ---- /通知時間 ----
notify_group = dm_only(
    app_commands.Group(name="通知時間", description="毎日の定刻通知（予定のまとめ）の時刻")
)


@notify_group.command(name="確認", description="現在の定刻通知の設定を表示します")
async def cmd_notify_show(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    await send(interaction, notify_time_text(interaction.user.id))


@notify_group.command(name="設定", description="定刻通知の時刻を変更します（最大4つ）")
@app_commands.describe(時刻="例: 8:30 18:00 （複数はスペース区切り・日本時間）")
async def cmd_notify_set(interaction: discord.Interaction, 時刻: str):
    if not await ensure_bot_dm(interaction):
        return
    await send(interaction, set_notify_times_text(interaction.user.id, 時刻))


@notify_group.command(name="オフ", description="毎日の定刻通知を止めます")
async def cmd_notify_off(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    await send(interaction, notify_time_off_text(interaction.user.id))


@notify_group.command(name="初期化", description="定刻通知を初期設定（8:30 / 18:00）に戻します")
async def cmd_notify_reset(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    await send(interaction, notify_time_reset_text(interaction.user.id))


# ---- /期間 ----
period_group = dm_only(
    app_commands.Group(name="期間", description="通知する予定の期間（今後何日以内か）")
)


@period_group.command(name="確認", description="現在の期間の設定を表示します")
async def cmd_period_show(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    await send(interaction, period_text(interaction.user.id))


@period_group.command(name="設定", description="通知する予定を、今後◯日以内に絞ります")
@app_commands.describe(日数="今後何日以内か（1〜365）")
async def cmd_period_set(interaction: discord.Interaction, 日数: app_commands.Range[int, 1, 365]):
    if not await ensure_bot_dm(interaction):
        return
    await send(interaction, set_period_text(interaction.user.id, 日数))


@period_group.command(name="解除", description="期間の制限をなくします")
async def cmd_period_clear(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    await send(interaction, clear_period_text(interaction.user.id))


class PagedSubmitAddView(discord.ui.View):
    """/提出済み 追加 用（25件ずつページ送り）"""

    def __init__(self, user_id: int, action_events: list[moodle.MoodleEvent], now: datetime.datetime, page: int = 0):
        super().__init__(timeout=180)
        self.user_id = user_id
        self.action_events = action_events
        self.now = now
        self.page = page
        self.total_pages = max(1, (len(action_events) + 24) // 25)
        self._build_items()

    def _build_items(self):
        self.clear_items()
        start = self.page * 25
        slice_events = self.action_events[start : start + 25]
        options = _build_action_options(self.user_id, slice_events, self.now)
        select = discord.ui.Select(
            placeholder=f"提出済みにする予定を選択（{self.page + 1}/{self.total_pages}ページ）",
            min_values=1,
            max_values=len(options),
            options=options,
        )
        select.callback = self._on_select
        self.add_item(select)

        if self.total_pages > 1:
            prev_btn = discord.ui.Button(label="前へ", style=discord.ButtonStyle.secondary, disabled=self.page <= 0)
            prev_btn.callback = self._on_prev
            next_btn = discord.ui.Button(
                label="次へ",
                style=discord.ButtonStyle.secondary,
                disabled=self.page >= self.total_pages - 1,
            )
            next_btn.callback = self._on_next
            self.add_item(prev_btn)
            self.add_item(next_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("他の人の操作メニューは使えません。", ephemeral=True)
            return False
        return True

    async def _on_select(self, interaction: discord.Interaction):
        values = list(interaction.data.get("values", [])) if interaction.data else []
        count = database.consume_pending_actions(self.user_id, values)
        if count > 0:
            await interaction.response.edit_message(
                content=f"🟢 __{count}__ 件を提出済みにしました。取り消すには `/提出済み 取り消し`",
                view=None,
            )
        else:
            await interaction.response.edit_message(
                content="⚪ 期限が切れたメニューです。もう一度 `/提出済み 追加` を実行してください。",
                view=None,
            )

    async def _on_prev(self, interaction: discord.Interaction):
        self.page = max(0, self.page - 1)
        self._build_items()
        await interaction.response.edit_message(view=self)

    async def _on_next(self, interaction: discord.Interaction):
        self.page = min(self.total_pages - 1, self.page + 1)
        self._build_items()
        await interaction.response.edit_message(view=self)


class SubmitRemoveView(discord.ui.View):
    """/提出済み 取り消し 用（25件ずつページ送り）"""

    def __init__(self, user_id: int, items: list[dict], page: int = 0):
        super().__init__(timeout=180)
        self.user_id = user_id
        self.items = items
        self.page = page
        self.total_pages = max(1, (len(items) + 24) // 25)
        self._build_items()

    def _build_items(self):
        self.clear_items()
        start = self.page * 25
        slice_items = self.items[start : start + 25]
        options = []
        for item in slice_items:
            due_dt = datetime.datetime.strptime(item["due_utc"], database._TS).replace(tzinfo=timezone.utc)
            due_str = _format_due_jst(due_dt)
            options.append(
                discord.SelectOption(
                    label=item["label"][:100],
                    description=f"期限: {due_str}"[:100],
                    value=item["uid_hash"],
                )
            )
        select = discord.ui.Select(
            placeholder=f"取り消す予定を選択（{self.page + 1}/{self.total_pages}ページ）",
            min_values=1,
            max_values=len(options),
            options=options,
        )
        select.callback = self._on_select
        self.add_item(select)

        if self.total_pages > 1:
            prev_btn = discord.ui.Button(label="前へ", style=discord.ButtonStyle.secondary, disabled=self.page <= 0)
            prev_btn.callback = self._on_prev
            next_btn = discord.ui.Button(
                label="次へ",
                style=discord.ButtonStyle.secondary,
                disabled=self.page >= self.total_pages - 1,
            )
            next_btn.callback = self._on_next
            self.add_item(prev_btn)
            self.add_item(next_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("他の人の操作メニューは使えません。", ephemeral=True)
            return False
        return True

    async def _on_select(self, interaction: discord.Interaction):
        values = list(interaction.data.get("values", [])) if interaction.data else []
        removed = database.unmark_submitted(self.user_id, values)
        await interaction.response.edit_message(
            content=f"⚪ __{removed}__ 件の提出済みを取り消しました。",
            view=None,
        )

    async def _on_prev(self, interaction: discord.Interaction):
        self.page = max(0, self.page - 1)
        self._build_items()
        await interaction.response.edit_message(view=self)

    async def _on_next(self, interaction: discord.Interaction):
        self.page = min(self.total_pages - 1, self.page + 1)
        self._build_items()
        await interaction.response.edit_message(view=self)


# ---- /提出済み ----
submitted_group = dm_only(
    app_commands.Group(name="提出済み", description="提出・回答済みの予定を管理します（Bot DM専用）")
)


@submitted_group.command(name="一覧", description="提出済みにした予定の一覧を表示します")
async def cmd_submitted_list(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    user_id = interaction.user.id
    if user_id not in user_urls:
        await send(interaction, NEED_REGISTER_TEXT, ephemeral=True)
        return
    items = database.get_submitted_list(user_id)
    if not items:
        await send(interaction, "⚪ 提出済みの予定はありません。", ephemeral=True)
        return
    lines = ["【提出済みの予定一覧】"]
    for item in items:
        due_dt = datetime.datetime.strptime(item["due_utc"], database._TS).replace(tzinfo=timezone.utc)
        lines.append(f"・{item['label']}（期限: {_format_due_jst(due_dt)}）")
    for chunk in chunk_lines(lines[0], lines[1:]):
        await send(interaction, chunk, ephemeral=True)


@submitted_group.command(name="追加", description="提出・回答が済んだ予定を一覧から選びます")
async def cmd_submitted_add(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    user_id = interaction.user.id
    url = user_urls.get(user_id)
    if not url:
        await send(interaction, NEED_REGISTER_TEXT, ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    prefs = load_prefs(user_id)
    try:
        result = await fetch_for_user(url, prefs)
    except moodle.MoodleError as e:
        await send(interaction, f"🔴 {e}", ephemeral=True)
        return

    now = datetime.datetime.now(moodle.JST)
    unsubmitted = filter_unsubmitted(user_id, result.events)
    action_events = sorted(
        (ev for ev in unsubmitted if moodle.requires_action(ev.summary)),
        key=lambda ev: _event_due_dt(ev, now),
    )
    if not action_events:
        await send(interaction, "⚪ 提出・取り組みが必要な未提出の予定はありません。", ephemeral=True)
        return

    view = PagedSubmitAddView(user_id, action_events, now)
    await send(
        interaction,
        f"【提出済みにする予定の選択】（全 __{len(action_events)}__ 件）",
        ephemeral=True,
        view=view,
    )


@submitted_group.command(name="取り消し", description="提出済みにした予定を取り消します")
async def cmd_submitted_remove(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    user_id = interaction.user.id
    if user_id not in user_urls:
        await send(interaction, NEED_REGISTER_TEXT, ephemeral=True)
        return
    items = database.get_submitted_list(user_id)
    if not items:
        await send(interaction, "⚪ 取り消せる提出済みの予定はありません。", ephemeral=True)
        return
    view = SubmitRemoveView(user_id, items)
    await send(
        interaction,
        f"【提出済みの取り消し】（全 __{len(items)}__ 件）",
        ephemeral=True,
        view=view,
    )


# --------------------------------------------------
# 研究用機能（同意フロー・/研究協力・/管理・アンケート送信）
# --------------------------------------------------
def should_prompt_research_consent(user_id: int) -> bool:
    """研究モード有効時、未回答またはバージョン更新後の再同意が必要ならTrue"""
    if not RESEARCH_MODE_ENABLED:
        return False
    row = database.get_research_consent(user_id)
    if row is None:
        return True
    return row["status"] == "agreed" and row["version"] != RESEARCH_CONSENT_VERSION


def research_consent_message() -> str:
    info_url = RESEARCH_INFO_URL.strip() or "（準備中）"
    return RESEARCH_CONSENT_TEXT.format(RESEARCH_INFO_URL=info_url)


def format_survey_url(template: str, user_id: int) -> str:
    if not template:
        return ""
    pid = research.compute_pid(user_id)
    return template.replace("{pid}", pid)


class ResearchConsentView(discord.ui.View):
    """研究協力の同意ボタン（永続ビュー）"""

    def __init__(self):
        super().__init__(timeout=None)
        agree_btn = discord.ui.Button(
            label="協力する",
            style=discord.ButtonStyle.success,
            custom_id="research_consent_agree_v1",
        )
        agree_btn.callback = self._on_agree
        decline_btn = discord.ui.Button(
            label="協力しない",
            style=discord.ButtonStyle.secondary,
            custom_id="research_consent_decline_v1",
        )
        decline_btn.callback = self._on_decline
        self.add_item(agree_btn)
        self.add_item(decline_btn)

    async def _on_agree(self, interaction: discord.Interaction):
        if not RESEARCH_MODE_ENABLED:
            await interaction.response.send_message("⚪ 現在、研究協力の受付は停止しています。", ephemeral=True)
            return
        uid = interaction.user.id
        database.set_research_consent(uid, "agreed", RESEARCH_CONSENT_VERSION)
        research.record_event(uid, "consent_change", status="agreed")
        msg = "🟢 研究へのご協力に同意いただき、ありがとうございます。"
        if SURVEY_ENTRY_URL and not database.has_survey_sent(uid, "entry"):
            url = format_survey_url(SURVEY_ENTRY_URL, uid)
            msg += f"\n\n【利用開始時アンケートのお願い】\n{url}"
            database.mark_survey_sent(uid, "entry")
            research.record_event(uid, "survey_sent", key="entry")
        await interaction.response.send_message(msg, ephemeral=True)

    async def _on_decline(self, interaction: discord.Interaction):
        if not RESEARCH_MODE_ENABLED:
            await interaction.response.send_message("⚪ 現在、研究協力の受付は停止しています。", ephemeral=True)
            return
        uid = interaction.user.id
        database.set_research_consent(uid, "declined", RESEARCH_CONSENT_VERSION)
        await interaction.response.send_message(
            "⚪ 承知しました。研究データの記録は行いません。Botの機能はすべてそのままご利用いただけます。",
            ephemeral=True,
        )


class WithdrawConfirmView(discord.ui.View):
    """研究協力撤回時の過去データ削除確認"""

    def __init__(self, user_id: int):
        super().__init__(timeout=180)
        self.user_id = user_id
        del_btn = discord.ui.Button(label="削除する", style=discord.ButtonStyle.danger)
        del_btn.callback = self._on_delete
        keep_btn = discord.ui.Button(label="残す", style=discord.ButtonStyle.secondary)
        keep_btn.callback = self._on_keep
        self.add_item(del_btn)
        self.add_item(keep_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("他の人の操作ボタンは使えません。", ephemeral=True)
            return False
        return True

    async def _on_delete(self, interaction: discord.Interaction):
        delete_research_data(self.user_id)
        await interaction.response.edit_message(
            content="🟢 研究への協力を撤回し、過去の研究データを削除しました。",
            view=None,
        )

    async def _on_keep(self, interaction: discord.Interaction):
        await interaction.response.edit_message(
            content="⚪ 研究への協力を撤回し、今後の記録を停止しました（過去データは仮名のまま保持されます）。",
            view=None,
        )


_survey_failures: dict[tuple[int, str], int] = {}


async def run_survey_dispatch(now_utc: Optional[datetime.datetime] = None) -> int:
    """同意済みユーザーへのアンケート送信判定・送信を実行し、送信件数を返す"""
    if not RESEARCH_MODE_ENABLED:
        return 0
    if now_utc is None:
        now_utc = datetime.datetime.now(timezone.utc)
    now_jst_date = now_utc.astimezone(moodle.JST).strftime("%Y-%m-%d")
    sent_count = 0

    for row in database.get_agreed_users(RESEARCH_CONSENT_VERSION):
        uid = row["user_id"]
        try:
            decided_dt = datetime.datetime.strptime(row["decided_at"], database._TS).replace(tzinfo=timezone.utc)
        except Exception:
            continue

        targets: list[tuple[str, str]] = []
        if SURVEY_2WEEK_URL and (now_utc - decided_dt) >= datetime.timedelta(days=14):
            if not database.has_survey_sent(uid, "2week"):
                targets.append(("2week", SURVEY_2WEEK_URL))

        if SURVEY_TERM_URL:
            for d_str in SURVEY_TERM_DATES:
                if now_jst_date >= d_str:
                    s_key = f"term-{d_str}"
                    if not database.has_survey_sent(uid, s_key):
                        targets.append((s_key, SURVEY_TERM_URL))

        for s_key, tmpl in targets:
            fail_key = (uid, s_key)
            if _survey_failures.get(fail_key, 0) >= 3:
                continue
            url = format_survey_url(tmpl, uid)
            try:
                user = bot.get_user(uid) or await bot.fetch_user(uid)
                await user.send(f"【アンケートのお願い】\nよろしければアンケートにご協力ください。\n{url}")
                database.mark_survey_sent(uid, s_key, sent_at=now_utc)
                research.record_event(uid, "survey_sent", key=s_key)
                _survey_failures.pop(fail_key, None)
                sent_count += 1
            except discord.Forbidden:
                _survey_failures[fail_key] = _survey_failures.get(fail_key, 0) + 1
            except Exception as e:
                log.warning("アンケート送信失敗 (key=%s): %s", s_key, type(e).__name__)
    return sent_count


@tasks.loop(hours=24)
async def daily_survey_check():
    await run_survey_dispatch()


# ---- /研究協力 ----
research_group = dm_only(
    app_commands.Group(name="研究協力", description="研究への協力状態の確認・同意・撤回（Bot DM専用）")
)


@research_group.command(name="状態", description="現在の研究協力の同意状態を表示します")
async def cmd_research_status(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    if not RESEARCH_MODE_ENABLED:
        await send(interaction, "⚪ 現在、研究モードは無効です。", ephemeral=True)
        return
    row = database.get_research_consent(interaction.user.id)
    if not row:
        await send(interaction, "⚪ 研究協力: 未回答です。`/研究協力 同意` から回答できます。", ephemeral=True)
        return
    status_map = {"agreed": "🟢 協力中", "declined": "⚪ 協力しない", "withdrawn": "⚪ 撤回済み"}
    label = status_map.get(row["status"], row["status"])
    await send(interaction, f"【研究協力の状態】\n・状態: {label}（版: {row['version']}）", ephemeral=True)


@research_group.command(name="同意", description="研究協力の案内を表示して同意・辞退を選択します")
async def cmd_research_agree(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    if not RESEARCH_MODE_ENABLED:
        await send(interaction, "⚪ 現在、研究モードは無効です。", ephemeral=True)
        return
    await send(interaction, research_consent_message(), ephemeral=True, view=ResearchConsentView())


@research_group.command(name="撤回", description="研究への協力を撤回し、記録を停止します")
async def cmd_research_withdraw(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    if not RESEARCH_MODE_ENABLED:
        await send(interaction, "⚪ 現在、研究モードは無効です。", ephemeral=True)
        return
    uid = interaction.user.id
    research.record_event(uid, "consent_change", status="withdrawn")
    database.set_research_consent(uid, "withdrawn", RESEARCH_CONSENT_VERSION)
    await send(
        interaction,
        "【研究協力の撤回】\n今後の記録を停止しました。過去の研究データも削除しますか？",
        ephemeral=True,
        view=WithdrawConfirmView(uid),
    )


# ---- /管理 ----
admin_group = dm_only(
    app_commands.Group(name="管理", description="運営・管理者用コマンド（Bot DM専用）")
)


@admin_group.command(name="統計", description="研究・運用の集計統計を表示します（管理者のみ）")
async def cmd_admin_stats(interaction: discord.Interaction):
    if not await ensure_bot_dm(interaction):
        return
    if interaction.user.id not in ADMIN_USER_IDS:
        await send(interaction, "🔴 権限がありません。", ephemeral=True)
        return
    stats = research.compute_stats()
    text = research.format_stats_text(stats)
    for chunk in chunk_lines(text.splitlines()[0], text.splitlines()[1:]):
        await send(interaction, chunk, ephemeral=True)


for _group in (filter_group, exclude_group, notify_group, period_group, submitted_group, research_group, admin_group):
    tree.add_command(_group)


@tree.error
async def on_app_command_error(interaction: discord.Interaction, error):
    """コマンド実行中の想定外のエラー。詳細はターミナルにだけ出し（URL・トークンは伏せる）、
    ユーザーには簡単なお知らせだけを返す。"""
    name = getattr(getattr(interaction, "command", None), "qualified_name", "?")
    log_unexpected(f"コマンド /{name}（ユーザー {interaction.user.id}）", error)
    try:
        await send(interaction, "🔴 予期しないエラーが発生しました。時間をおいて、もう一度お試しください。", ephemeral=True)
    except Exception:
        pass


def main() -> None:
    """Bot起動エントリーポイント"""
    try:
        import logging_setup
        _log_dir = os.path.join(DATA_DIR, "logs")
        logging_setup.setup_logging(_log_dir)
    except Exception:
        logging.basicConfig(level=logging.INFO)

    token = require_token()
    require_allowed_hosts()
    require_research_config()

    os.makedirs(DATA_DIR, exist_ok=True)
    instance_lock = SingleInstanceLock(LOCK_FILE)
    try:
        instance_lock.acquire()
    except AlreadyRunningError:
        sys.exit("【エラー】すでに別のプロセスでBotが起動中です。二重起動を防ぐため終了します。")

    user_urls.clear()
    user_urls.update(database.init_db())

    for _uid, _url in user_urls.items():
        if moodle.check_url(_url) is not None:
            log.warning(
                "ユーザー %s の登録URLは許可されていない（https以外、または許可ドメイン外）ため、"
                "通知されません。本人に `/登録` のやり直しを案内してください。",
                _uid,
            )

    try:
        bot.run(token)
    except discord.LoginFailure:
        sys.exit(
            "【エラー】DISCORD_TOKEN が無効です。\n"
            "Discord Developer Portal でトークンを再発行し、.env を更新してください。"
        )
    finally:
        instance_lock.release()


if __name__ == "__main__":
    main()