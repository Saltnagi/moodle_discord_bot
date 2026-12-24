"""LINEからの通知（Webhook）の受け口。

LINEのサーバーが、あなたのBotのURLに向けて「友だち追加された」「メッセージが届いた」を送ってくる。
そのため、このURLはインターネットから届く必要がある（Discord版とは違い、外向きの通信だけでは動かない）。
"""
import asyncio
import json
import logging
from collections import OrderedDict
from typing import Optional

from aiohttp import web

from line_bot import commands, settings, store, texts
from line_bot.line_api import verify_signature

log = logging.getLogger(__name__)

PENDING_TASKS = web.AppKey("pending_tasks", set)


class EventDeduper:
    """同じイベントの再送（LINEは失敗時に再送する）で二重に処理しないための記録。"""

    def __init__(self, capacity: int = 2000):
        self._seen: OrderedDict = OrderedDict()
        self._capacity = capacity

    def seen(self, event_id: str) -> bool:
        if event_id in self._seen:
            return True
        self._seen[event_id] = True
        if len(self._seen) > self._capacity:
            self._seen.popitem(last=False)
        return False


async def process_event(svc: commands.Services, event: dict, deduper: Optional[EventDeduper] = None) -> None:
    """イベント1件を処理して、必要なら返信（無料のReply API）する。"""
    event_id = event.get("webhookEventId")
    if deduper is not None and event_id and deduper.seen(event_id):
        return
    source = event.get("source") or {}
    line_user_id = source.get("userId")
    if source.get("type") != "user" or not line_user_id:
        return  # グループ・ルームでは動かさない

    etype = event.get("type")
    if etype == "unfollow":
        store.set_following(line_user_id, False)
        return

    reply_token = event.get("replyToken")
    try:
        if etype == "follow":
            messages = await commands.handle_follow(svc, line_user_id)
        elif etype == "message":
            message = event.get("message") or {}
            if message.get("type") == "text":
                messages = await commands.handle_text(svc, line_user_id, message.get("text", ""))
            else:
                registered = store.get_url(store.get_or_create_uid(line_user_id, svc.now_fn())) is not None
                messages = commands.to_messages(["テキストで送信してください。「使い方」でコマンドを確認できます。"], registered)
        else:
            return
    except Exception as e:
        log.error("イベント処理で想定外のエラー: %s", type(e).__name__, exc_info=True)
        messages = commands.to_messages(["エラーが発生しました。しばらくしてからもう一度お試しください。"], False)

    if reply_token and messages:
        try:
            await asyncio.to_thread(svc.client.reply, reply_token, messages)
        except Exception as e:
            log.warning("返信に失敗: %s", e)


def create_app(svc: commands.Services, channel_secret: Optional[str] = None) -> web.Application:
    secret = settings.CHANNEL_SECRET if channel_secret is None else channel_secret
    app = web.Application(client_max_size=1_000_000)
    deduper = EventDeduper()
    pending: set = set()
    app[PENDING_TASKS] = pending

    async def callback(request: web.Request) -> web.Response:
        body = await request.read()
        if not verify_signature(secret, body, request.headers.get("X-Line-Signature", "")):
            return web.Response(status=401, text="invalid signature")
        try:
            payload = json.loads(body)
        except ValueError:
            return web.Response(status=400, text="bad request")
        for event in payload.get("events", []):
            # LINEには素早く 200 を返し、処理は裏で行う（返信トークンの有効時間内に終えること）
            task = asyncio.create_task(process_event(svc, event, deduper))
            pending.add(task)
            task.add_done_callback(pending.discard)
        return web.Response(text="OK")

    async def healthz(_request: web.Request) -> web.Response:
        return web.Response(text="ok")

    app.router.add_post(settings.WEBHOOK_PATH, callback)
    app.router.add_get("/healthz", healthz)
    return app
