"""LINE版だけの設定値（環境変数／.env）。config.py には手を入れない。"""
import os


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


# --- LINE Messaging API ---
CHANNEL_SECRET = os.environ.get("LINE_CHANNEL_SECRET", "").strip()
ACCESS_TOKEN = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
ADMIN_LINE_USER_ID = os.environ.get("LINE_ADMIN_USER_ID", "").strip()  # 任意。運用アラートの送り先

# --- Webhook（外部から届く受け口）---
WEBHOOK_ENABLED = _bool("LINE_WEBHOOK_ENABLED", True)
WEBHOOK_HOST = os.environ.get("LINE_WEBHOOK_HOST", "127.0.0.1")
WEBHOOK_PORT = _int("LINE_WEBHOOK_PORT", 8080)
WEBHOOK_PATH = os.environ.get("LINE_WEBHOOK_PATH", "/callback")

# --- 送信数の節約（LINEは Push の通数に上限・課金がある）---
# 月の送信上限（無料プランは200）。API から取得できた場合はそちらを優先する。0以下なら上限なし扱い。
MONTHLY_PUSH_LIMIT = _int("LINE_MONTHLY_PUSH_LIMIT", 200)
QUOTA_WARN_RATIO = 0.8       # これを超えたら管理者に1回知らせる
QUOTA_CRITICAL_RATIO = 0.95  # これを超えたら、期限リマインドと運用連絡以外は止める

# 新着予定の扱い: digest=定刻通知にまとめる / urgent=期限が近いものだけ即時通知（残りは定刻通知へ）/ all=すべて即時
NEW_EVENT_PUSH = os.environ.get("LINE_NEW_EVENT_PUSH", "urgent").strip().lower()
URGENT_HOURS = _int("LINE_URGENT_HOURS", 24)
# その日2回目以降の定刻通知は、「新着」か「期限が近い予定」があるときだけ送る
CONDITIONAL_LATER_DIGEST = _bool("LINE_CONDITIONAL_LATER_DIGEST", True)

# --- メッセージの大きさ（LINEは1通5000文字・1回のリクエストで最大5通）---
MAX_BUBBLE_CHARS = 4800
MAX_BUBBLES_PER_REQUEST = 5
MAX_REPLY_BUBBLES = 5

# 状態（「解除する」の確認待ちなど）の有効時間（分）
STATE_TTL_MIN = 10
