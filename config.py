# 設定を管理するファイル
import os
import sys
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

DISCORD_TOKEN = os.environ.get("DISCORD_TOKEN")


def _parse_hosts(raw) -> list:
    """'a.example.jp, B.example.jp' → ['a.example.jp', 'b.example.jp']"""
    return [h.strip().lower() for h in (raw or "").split(",") if h.strip()]


# Botがアクセスしてよいドメイン（.env の MOODLE_ALLOWED_HOSTS で設定。カンマ区切りで複数可）。
# ここに無いサイトのURLは、登録も取得もできない（SSRF対策）。
MOODLE_ALLOWED_HOSTS = frozenset(_parse_hosts(os.environ.get("MOODLE_ALLOWED_HOSTS")))

# データ置き場（DB / logs / backups / lock の置き場）
DATA_DIR = os.environ.get("DATA_DIR", ".")
DB_FILE = os.path.join(DATA_DIR, "moodle_bot.db")
LOCK_FILE = os.path.join(DATA_DIR, "moodle_bot.lock")

# 初回登録時にDBへ保存される初期設定
DEFAULT_FILTER_WORDS = []                       # フィルターなし（全予定が対象）
DEFAULT_EXCLUDE_WORDS = ["開始", "フィードバック"]
DEFAULT_PERIOD_DAYS = 7
DEFAULT_DIGEST_ENABLED = True                   # 定刻通知ON

# 定期チェック（新着通知・期限間近の通知）の間隔（分）
CHECK_INTERVAL_MINUTES = 3

# 提出期限の何分前から「期限間近」として通知するか
REMINDER_BEFORE_MINUTES = 60

# DMを拒否しているユーザーに再送を試みる間隔（時間）
DM_RETRY_HOURS = 120

# Moodleへのリクエストのタイムアウト（秒）
REQUEST_TIMEOUT = 10
FETCH_TOTAL_TIMEOUT_SEC = 20  # 全体のタイムアウト（秒）
MAX_ICS_BYTES = 5 * 1024 * 1024  # 取得するICSファイルの最大サイズ（5MB）

# --- 入力・通信の上限（悪用や誤入力の対策） ---
MAX_WORD_LENGTH = 50  # フィルター／除外ワード1つあたりの最大文字数
MAX_WORDS_PER_LIST = 30  # フィルター／除外ワードそれぞれの最大登録数
MAX_URL_LENGTH = 2000  # 登録できるURLの最大文字数
MAX_REDIRECTS = 3  # Moodleからのリダイレクトを追う最大回数（毎回、許可ドメインか検査する）

# --- 定刻通知（毎日この時刻に、今後の予定一覧を送る） ---
# 初期値。ユーザーごとに !通知時間 で変更できる（時刻は日本時間）
DEFAULT_NOTIFY_TIMES = ["08:30", "18:00"]
# 1人が登録できる定刻の数
MAX_NOTIFY_TIMES = 4
# 定刻を過ぎても、この時間内なら送る（再起動やMoodle障害からの復帰用）
DIGEST_GRACE_MINUTES = 60
# 定刻通知の取得・送信に失敗したときの再試行間隔（分）
DIGEST_RETRY_MINUTES = 5
# 定刻通知に載せる予定の範囲（今後何日分か）。ユーザーの !期間 設定がこれより短ければそちらを優先
DIGEST_MAX_DAYS = 7

# --- ヘルスチェック・通知監視 ---
HEALTH_INVALID_AFTER_MIN = 180        # INVALID が継続したら案内（分）
HEALTH_ANY_AFTER_HOURS = 24           # 種別を問わず継続したら案内（時間）
HEALTH_PROBE_INTERVAL_MIN = 360       # 案内後の再試行間隔（分）
HEALTH_SUSPECT_AFTER_HOURS = 12     # SUSPECT が継続したら案内（時間）

# --- 並行制御・運用 ---
FETCH_CONCURRENCY = 5
RETENTION_DAYS = 30
BACKUP_KEEP = 7
def _parse_int_set(raw) -> frozenset[int]:
    result = set()
    for part in (raw or "").split(","):
        part = part.strip()
        if part.isdigit():
            result.add(int(part))
    return frozenset(result)


ADMIN_USER_ID = int(os.environ["ADMIN_USER_ID"]) if os.environ.get("ADMIN_USER_ID") else None
_admin_ids = set(_parse_int_set(os.environ.get("ADMIN_USER_IDS")))
if ADMIN_USER_ID is not None:
    _admin_ids.add(ADMIN_USER_ID)
ADMIN_USER_IDS = frozenset(_admin_ids)

# --- 研究用機能（倫理審査承認までは False のまま運用） ---
RESEARCH_MODE_ENABLED = os.environ.get("RESEARCH_MODE_ENABLED", "").strip().lower() in ("1", "true", "yes")
PSEUDONYM_SALT = os.environ.get("PSEUDONYM_SALT", "")
RESEARCH_CONSENT_VERSION = os.environ.get("RESEARCH_CONSENT_VERSION", "v1")
RESEARCH_INFO_URL = os.environ.get("RESEARCH_INFO_URL", "")
SURVEY_ENTRY_URL = os.environ.get("SURVEY_ENTRY_URL", "")
SURVEY_2WEEK_URL = os.environ.get("SURVEY_2WEEK_URL", "")
SURVEY_TERM_URL = os.environ.get("SURVEY_TERM_URL", "")
SURVEY_TERM_DATES = [d.strip() for d in os.environ.get("SURVEY_TERM_DATES", "").split(",") if d.strip()]
RESEARCH_PLATFORM = os.environ.get("RESEARCH_PLATFORM", "discord")

RESEARCH_CONSENT_TEXT = (
    "【研究へのご協力のお願い】\n"
    "このBotは、【大学名・研究室名】の研究として運用しています。Botの利用状況（コマンドの使用回数など）を、"
    "個人が特定されない形で記録し、「通知がどのくらい役に立つか」を調べる研究に使います。\n"
    "協力は任意です。協力しなくても、Botの機能はすべて同じように使えます。いつでも、協力をやめられます。\n"
    "詳しい説明: {RESEARCH_INFO_URL}"
)

# --- シラバス連携 ---
SYLLABUS_CA_BUNDLE = os.environ.get("SYLLABUS_CA_BUNDLE")  # 任意
SYLLABUS_PARSE_FAIL_THRESHOLD = 5
ADMIN_ALERT_COOLDOWN_HOURS = 24

# Botのステータス欄に常時表示するメッセージ
STATUS_MESSAGE = "/使い方 で使い方を表示"
GUIDE_IMAGE_BASE_URL = os.environ.get("GUIDE_IMAGE_BASE_URL", "")

# --- スラッシュコマンド ---
# コマンドの名前・説明・引数を変更したら、この値を書き換える。
# 起動時に、前回と値が違えばDiscordへコマンドを再登録（同期）する。
# （毎回の起動で同期するとDiscordのレート制限に当たるため、変更時だけ行う）
COMMANDS_VERSION = "2026-12-v2-3"

# 提出・取り組みが必要な予定の末尾パターン（requires_action で使用）
ACTION_SUFFIX_PATTERNS = [
    "の提出期限",
    "の受験可能期間の終了",
    "終了",
]
# .env に SYNC_COMMANDS=1 を書くと、値に関わらず、起動時に必ず同期する
SYNC_COMMANDS = os.environ.get("SYNC_COMMANDS", "").strip().lower() in ("1", "true", "yes")


def require_token() -> str:
    """トークンが未設定なら、原因と対処をコンソールに出力して終了する"""
    token = (DISCORD_TOKEN or "").strip()
    if not token:
        sys.exit(
            "【エラー】DISCORD_TOKEN が設定されていません。\n"
            "  ・プロジェクト直下の .env ファイルに  DISCORD_TOKEN=あなたのトークン  と記述する\n"
            "  ・または環境変数 DISCORD_TOKEN を設定する\n"
            "のいずれかを行ってから、もう一度起動してください。"
        )
    return token


def require_allowed_hosts() -> frozenset:
    """許可ドメインが未設定・不正なら、原因と対処をコンソールに出力して終了する"""
    hosts = _parse_hosts(os.environ.get("MOODLE_ALLOWED_HOSTS"))
    if not hosts:
        sys.exit(
            "【エラー】MOODLE_ALLOWED_HOSTS が設定されていません。\n"
            "  ・.env ファイルに  MOODLE_ALLOWED_HOSTS=大学のMoodleのドメイン  を1行追加してください。\n"
            "    （例: MOODLE_ALLOWED_HOSTS=moodle.example.ac.jp）\n"
            "  ・ドメインは、MoodleのカレンダーURL（https://◯◯◯/…）の ◯◯◯ の部分です。\n"
            "Botは、ここに書いたサイト以外のURLにはアクセスしません（セキュリティ対策）。"
        )
    bad = [h for h in hosts if any(c in h for c in "/:@ ?#")]
    if bad:
        sys.exit(
            "【エラー】MOODLE_ALLOWED_HOSTS には、https:// やパスを付けず、ドメイン名だけを書いてください。\n"
            "  誤: https://moodle.example.ac.jp/\n"
            "  正: moodle.example.ac.jp\n"
            "  問題のある値: " + ", ".join(bad)
        )
    return frozenset(hosts)


def require_research_config() -> None:
    """RESEARCH_MODE_ENABLED が True のとき、PSEUDONYM_SALT が必須"""
    if RESEARCH_MODE_ENABLED and not PSEUDONYM_SALT.strip():
        sys.exit(
            "【エラー】RESEARCH_MODE_ENABLED=true ですが PSEUDONYM_SALT が設定されていません。\n"
            "  .env ファイルに PSEUDONYM_SALT=十分な長さのランダム文字列 を設定してください。"
        )