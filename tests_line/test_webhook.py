import asyncio
import base64
import hashlib
import hmac
import json

from aiohttp.test_utils import TestClient, TestServer

from line_bot import store, webhook
from line_bot.line_api import verify_signature
from conftest import LINE_ID, NOW, VALID_URL, register_user

SECRET = "topsecret"


def sign(body: bytes, secret: str = SECRET) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def test_verify_signature():
    body = b'{"events":[]}'
    assert verify_signature(SECRET, body, sign(body))
    assert not verify_signature(SECRET, body, sign(body, "other"))
    assert not verify_signature(SECRET, body, "")
    assert not verify_signature("", body, sign(body))


def event(etype="message", text="使い方", eid="e1", user=LINE_ID, src="user"):
    ev = {"type": etype, "webhookEventId": eid, "replyToken": "tok-" + eid,
          "source": {"type": src, "userId": user}}
    if etype == "message":
        ev["message"] = {"type": "text", "text": text}
    return ev


async def post(client, events, secret=SECRET, signature=None):
    body = json.dumps({"events": events}).encode()
    headers = {"X-Line-Signature": signature if signature is not None else sign(body, secret)}
    return await client.post("/callback", data=body, headers=headers)


async def run(svc, fn):
    app = webhook.create_app(svc, channel_secret=SECRET)
    async with TestClient(TestServer(app)) as client:
        await fn(client)
        if app[webhook.PENDING_TASKS]:
            await asyncio.gather(*list(app[webhook.PENDING_TASKS]))


async def test_bad_signature_rejected(svc, client):
    async def go(c):
        r = await post(c, [event()], signature="bad")
        assert r.status == 401
    await run(svc, go)
    assert client.replies == []


async def test_verify_ping_with_no_events(svc):
    async def go(c):
        assert (await post(c, [])).status == 200
        assert (await c.get("/healthz")).status == 200
    await run(svc, go)


async def test_follow_and_message_get_replies(svc, client):
    async def go(c):
        assert (await post(c, [event("follow", eid="f1")])).status == 200
        assert (await post(c, [event(text="使い方", eid="m1")])).status == 200
    await run(svc, go)
    tokens = [t for t, _ in client.replies]
    assert tokens == ["tok-f1", "tok-m1"]
    assert "友だち追加" in client.replies[0][1][0]["text"]


async def test_registration_via_webhook(svc, client, holder):
    async def go(c):
        await post(c, [event(text=VALID_URL, eid="r1")])
    await run(svc, go)
    uid = store.get_or_create_uid(LINE_ID, NOW)
    assert store.get_url(uid) == VALID_URL
    assert "登録しました" in client.replies[0][1][0]["text"]


async def test_redelivery_is_ignored(svc, client):
    async def go(c):
        await post(c, [event(eid="same")])
        await post(c, [event(eid="same")])
    await run(svc, go)
    assert len(client.replies) == 1


async def test_unfollow_stops_notifications(svc):
    register_user()
    async def go(c):
        await post(c, [event("unfollow", eid="u1")])
    await run(svc, go)
    uid = store.get_or_create_uid(LINE_ID, NOW)
    assert not store.is_following(uid) and store.active_users() == {}


async def test_groups_and_stickers(svc, client):
    async def go(c):
        await post(c, [event(src="group", eid="g1")])
        sticker = event(eid="s1")
        sticker["message"] = {"type": "sticker"}
        await post(c, [sticker])
    await run(svc, go)
    assert len(client.replies) == 1 and "テキストで送信" in client.replies[0][1][0]["text"]


async def test_error_in_handler_still_replies(svc, client, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(webhook.commands, "handle_text", boom)
    async def go(c):
        await post(c, [event(eid="x1")])
    await run(svc, go)
    assert "エラーが発生しました" in client.replies[0][1][0]["text"]
