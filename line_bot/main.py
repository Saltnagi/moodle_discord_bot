"""LINE版Botの起動。  python -m line_bot"""
import asyncio
import datetime
import logging
import re
import sys
import time

from line_bot import settings  # 先に読み込む（DATA_DIR を切り替えるため）
import config
import database
import moodle
import single_instance
import syllabus
from line_bot import store
from line_bot.commands import Services
from line_bot.jobs import Runner
from line_bot.line_api import LineClient

log = logging.getLogger("line_bot")

_URL_RE = re.compile(r"https?://[^\s'\")>]+")
_TOKEN_RE = re.compile(r"(authtoken=)[^&\s'\")]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9+/=_\-.]+")


class RedactFilter(logging.Filter):
    """ログにURL（認証トークン入り）やアクセストークンが出ないよう、必ず伏せる。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        msg = _URL_RE.sub("[URL]", msg)
        msg = _TOKEN_RE.sub(r"\1[REDACTED]", msg)
        msg = _BEARER_RE.sub(r"\1[REDACTED]", msg)
        record.msg, record.args = msg, ()
        if record.exc_info:  # 例外の詳細にURLが混ざらないよう、文字列化して伏せる
            import traceback
            tb = "".join(traceback.format_exception(*record.exc_info))
            record.exc_text = _BEARER_RE.sub(r"\1[REDACTED]", _TOKEN_RE.sub(r"\1[REDACTED]", _URL_RE.sub("[URL]", tb)))
            record.exc_info = None
        return True


def setup_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactFilter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)


def require_settings() -> None:
    problems = []
    if not settings.ACCESS_TOKEN:
        problems.append("LINE_CHANNEL_ACCESS_TOKEN（チャネルアクセストークン）")
    if settings.WEBHOOK_ENABLED and not settings.CHANNEL_SECRET:
        problems.append("LINE_CHANNEL_SECRET（チャネルシークレット）")
    if problems:
        sys.exit("【エラー】次の設定が .env にありません: " + "、".join(problems))
    config.require_allowed_hosts()


def make_services() -> tuple:
    resolver = syllabus.CourseNameResolver(syllabus.YamanashiSyllabusClient())

    def fetch(url, prefs, now):
        return moodle.fetch_events(url, prefs.words, now, prefs.excludes, prefs.max_days, resolver)

    return Services(client=LineClient(settings.ACCESS_TOKEN), fetch=fetch), resolver


async def loop_every(seconds: float, fn, name: str) -> None:
    while True:
        started = time.monotonic()
        try:
            await fn()
        except Exception:
            log.error("%s で想定外のエラー", name, exc_info=True)
        await asyncio.sleep(max(1.0, seconds - (time.monotonic() - started)))


async def maintenance_loop(runner: Runner) -> None:
    while True:
        now = datetime.datetime.now(moodle.JST)
        target = now.replace(hour=3, minute=30, second=0, microsecond=0)
        if target <= now:
            target += datetime.timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            await runner.run_maintenance()
        except Exception:
            log.error("日次メンテナンスで想定外のエラー", exc_info=True)


async def amain() -> None:
    from aiohttp import web

    from line_bot.webhook import create_app

    svc, _ = make_services()
    runner = Runner(svc)
    await runner.sync_quota(svc.now_fn())  # 起動時に、トークンの確認と送信数の同期を兼ねる

    tasks = [
        asyncio.create_task(loop_every(config.CHECK_INTERVAL_MINUTES * 60, runner.run_check_cycle, "新着・リマインド")),
        asyncio.create_task(loop_every(60, runner.run_digest_cycle, "定刻通知")),
        asyncio.create_task(maintenance_loop(runner)),
    ]

    web_runner = None
    if settings.WEBHOOK_ENABLED:
        web_runner = web.AppRunner(create_app(svc))
        await web_runner.setup()
        await web.TCPSite(web_runner, settings.WEBHOOK_HOST, settings.WEBHOOK_PORT).start()
        log.info("Webhookを待ち受けています: %s:%s%s", settings.WEBHOOK_HOST, settings.WEBHOOK_PORT, settings.WEBHOOK_PATH)
    else:
        log.warning("Webhookは無効です（友だち追加・登録・コマンドは受け付けません。通知の送信のみ動きます）")

    log.info("LINE版Botが起動しました（登録者 %s 人）", len(store.active_users()))
    try:
        await asyncio.gather(*tasks)
    finally:
        if web_runner:
            await web_runner.cleanup()


def main() -> None:
    setup_logging()
    require_settings()
    lock = single_instance.SingleInstanceLock(config.LOCK_FILE)
    try:
        lock.acquire()
    except single_instance.AlreadyRunningError:
        sys.exit("【エラー】LINE版Botは、すでに別のプロセスで起動しています。")
    try:
        database.init_db()
        store.ensure_schema()
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass
    finally:
        lock.release()


if __name__ == "__main__":
    main()
