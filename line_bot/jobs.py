"""定期処理（新着・期限リマインド・定刻通知・日次メンテナンス）と、送信数の管理。

Discord版 bot.py の check_user / digest_user をLINE向けに移したもの。
LINEは Push の通数に上限・課金があるため、次の工夫で送信数を減らしている:
  ・新着は、期限が近いものだけ即時に送る。残りは次の定刻通知にまとめる（LINE_NEW_EVENT_PUSH=urgent）
  ・その日2回目以降の定刻通知は、新着か期限が近い予定があるときだけ送る
  ・予定が無い回は送らない
  ・1通に詰められるだけ詰める（4800文字まで）
  ・月の上限に近づいたら、優先度の低い通知から止める（期限リマインド > 定刻通知 > 新着）
  ・コマンドへの返信は Reply API（無料）を使う
"""
import asyncio
import datetime
import logging
from enum import Enum
from typing import Optional

import database
import health as health_module
import syllabus
from config import (
    BACKUP_KEEP,
    CHECK_INTERVAL_MINUTES,
    DIGEST_GRACE_MINUTES,
    DIGEST_MAX_DAYS,
    DIGEST_RETRY_MINUTES,
    DM_RETRY_HOURS,
    FETCH_CONCURRENCY,
    REMINDER_BEFORE_MINUTES,
)
import moodle
from errors import MoodleError
from line_bot import format_line, settings, store, texts
from line_bot.commands import Services, load_prefs
from line_bot.line_api import LineApiError, text_message

log = logging.getLogger(__name__)

# 送信の優先度（小さいほど優先）
PRIORITY = {"system": 0, "reminder": 1, "digest": 2, "new": 3}


class PushResult(Enum):
    OK = "ok"
    QUOTA = "quota"      # 月の上限（または節約ライン）のため送らなかった。再試行しても同じ
    BLOCKED = "blocked"  # 相手に届かない（ブロック・退会など）。一定時間、送信を見送る
    FAILED = "failed"    # 一時的な失敗。後で再試行する


class Pusher:
    """Pushの送信と、月間の送信数の管理を一手に引き受ける。"""

    def __init__(self, svc: Services):
        self.svc = svc

    # ---- 上限の判定 ----
    def limit(self) -> int:
        stored = database.get_meta("line_quota_limit")
        try:
            return int(stored) if stored is not None else settings.MONTHLY_PUSH_LIMIT
        except ValueError:
            return settings.MONTHLY_PUSH_LIMIT

    def allowed(self, kind: str, n: int, now: datetime.datetime) -> bool:
        limit = self.limit()
        if limit <= 0:
            return True
        used = store.month_total(now)
        if used + n > limit:
            return False
        if used + n > limit * settings.QUOTA_CRITICAL_RATIO and PRIORITY.get(kind, 9) > PRIORITY["reminder"]:
            return False
        return True

    # ---- 送信 ----
    async def send(self, uid: int, chunks: list, kind: str, now: datetime.datetime) -> PushResult:
        """chunks（文章のリスト）をPushする。1リクエスト=1通として数える。"""
        if not chunks:
            return PushResult.OK
        to = store.line_id_of(uid)
        if not to or not store.is_following(uid):
            return PushResult.BLOCKED
        size = settings.MAX_BUBBLES_PER_REQUEST
        requests_count = (len(chunks) + size - 1) // size
        if not self.allowed(kind, requests_count, now):
            await self._note_quota(kind, now)
            return PushResult.QUOTA

        for i in range(0, len(chunks), size):
            group = chunks[i : i + size]
            try:
                await asyncio.to_thread(self.svc.client.push, to, [text_message(t) for t in group])
            except LineApiError as e:
                database.record_delivery(kind, False, now)
                return self._on_error(uid, e, now)
            store.add_pushed(kind, 1, now)
            database.record_delivery(kind, True, now)

        database.clear_dm_block(uid)
        await self._maybe_warn(now)
        return PushResult.OK

    def _on_error(self, uid: int, e: LineApiError, now: datetime.datetime) -> PushResult:
        if e.status in (401, 403):
            # 全員に影響する設定の問題（トークン不正など）。ユーザーを「届かない」扱いにはしない
            log.error("LINEの認証エラー（アクセストークンを確認してください）: %s", e)
            return PushResult.FAILED
        if e.status == 429 or e.status >= 500 or e.status == 0:
            log.warning("LINE送信の一時的な失敗 (user=%s): %s", uid, e)
            return PushResult.FAILED
        # その他の4xx（ブロックされている、存在しないユーザー等）
        retry_after = now + datetime.timedelta(hours=DM_RETRY_HOURS)
        database.block_dm(uid, retry_after)
        log.warning("ユーザー %s には届かないため、%s 以降に再試行します: %s", uid, retry_after.strftime("%m-%d %H:%M"), e)
        return PushResult.BLOCKED

    # ---- 上限に関する運用連絡 ----
    async def _note_quota(self, kind: str, now: datetime.datetime) -> None:
        key = f"line_quota_block_{store.month_key(now)}_{kind}"
        if store.flag_once(key):
            log.warning("月の送信上限（または節約ライン）のため、%s の通知を送っていません", kind)
            await self._admin(f"🔴 LINEの月間送信数が上限に近いため、「{kind}」の通知を停止しました。", now)

    async def _maybe_warn(self, now: datetime.datetime) -> None:
        limit = self.limit()
        if limit <= 0:
            return
        used = store.month_total(now)
        if used >= limit * settings.QUOTA_WARN_RATIO and store.flag_once(f"line_quota_warn_{store.month_key(now)}"):
            await self._admin(f"🟡 LINEの今月の送信数が上限の{int(settings.QUOTA_WARN_RATIO * 100)}%に達しました（{used}/{limit}通）。", now)

    async def _admin(self, text: str, now: datetime.datetime) -> None:
        to = settings.ADMIN_LINE_USER_ID
        if not to:
            return
        try:
            await asyncio.to_thread(self.svc.client.push, to, [text_message(text)])
            store.add_pushed("system", 1, now)
        except Exception as e:
            log.warning("管理者への通知に失敗: %s", type(e).__name__)


def is_urgent(ev: "moodle.MoodleEvent", now: datetime.datetime) -> bool:
    horizon = now + datetime.timedelta(hours=settings.URGENT_HOURS)
    if ev.all_day:
        return ev.start.date() <= horizon.date()
    due = ev.due_at(now)
    return due is not None and due <= horizon


def due_slots(uid: int, now: datetime.datetime) -> list:
    """今送るべき定刻通知を [(slot, 'HH:MM')] で返す（Discord版と同じ。猶予時間内なら再起動後も送る）"""
    sent = database.get_digest_sent(uid)
    grace = datetime.timedelta(minutes=DIGEST_GRACE_MINUTES)
    result = []
    for hhmm in database.get_notify_times(uid):
        hour, minute = map(int, hhmm.split(":"))
        for day_offset in (0, 1):
            base = now - datetime.timedelta(days=day_offset)
            scheduled = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if scheduled <= now < scheduled + grace:
                slot = f"{base:%Y-%m-%d} {hhmm}"
                if slot not in sent:
                    result.append((slot, hhmm))
    return result


class Runner:
    def __init__(self, svc: Services, resolver=None):
        self.svc = svc
        self.pusher = Pusher(svc)
        self.resolver = resolver
        self._sem = asyncio.Semaphore(FETCH_CONCURRENCY)
        self._digest_retry_at: dict = {}

    # ---- 取得（ヘルス管理つき）----
    async def _fetch(self, uid: int, url: str, now: datetime.datetime) -> Optional["moodle.FetchResult"]:
        now_utc = now.astimezone(datetime.timezone.utc)
        if not health_module.should_fetch(uid, now_utc):
            return None
        try:
            result = await asyncio.to_thread(self.svc.fetch, url, load_prefs(uid), now)
        except MoodleError as e:
            log.warning("ユーザー %s の取得に失敗 (%s): %s", uid, e.kind.value, e)
            await self._health(uid, health_module.record_failure(uid, e.kind, now_utc), now)
            return None
        await self._health(uid, health_module.record_success(uid, now_utc), now)
        return result

    async def _health(self, uid: int, action, now: datetime.datetime) -> None:
        if action == health_module.HealthAction.NOTIFY_INVALID:
            await self.pusher.send(uid, [texts.HEALTH_INVALID], "system", now)
        elif action == health_module.HealthAction.NOTIFY_RECOVERED:
            await self.pusher.send(uid, [texts.HEALTH_RECOVERED], "system", now)

    # ---- ① 新着・期限リマインド ----
    async def check_user(self, uid: int, url: str, now: datetime.datetime) -> None:
        if database.is_dm_blocked(uid, now):
            return
        result = await self._fetch(uid, url, now)
        if result is None:
            return

        reminded = database.get_reminded_keys(uid)
        due_soon = [
            ev for ev in result.events
            if ev.is_due_soon(now, REMINDER_BEFORE_MINUTES) and ev.reminder_key(now) not in reminded
        ]
        if due_soon:
            chunks = format_line.format_events(due_soon, now, header=f"【提出期限が近い予定（{REMINDER_BEFORE_MINUTES}分以内）】")
            res = await self.pusher.send(uid, chunks, "reminder", now)
            if res == PushResult.OK:
                database.mark_reminded(uid, [ev.reminder_key(now) for ev in due_soon])
                database.mark_notified(uid, [ev.key for ev in due_soon])
            return  # 新着は次回のチェックに回す（Discord版と同じ）

        mode = settings.NEW_EVENT_PUSH
        if mode == "digest":
            return
        notified = database.get_notified_keys(uid)
        new_events = [ev for ev in result.events if ev.key not in notified]
        if mode == "urgent":
            new_events = [ev for ev in new_events if is_urgent(ev, now)]
        if not new_events:
            return
        chunks = format_line.format_events(new_events, now, header="【Moodle 新しい予定】")
        if await self.pusher.send(uid, chunks, "new", now) == PushResult.OK:
            database.mark_notified(uid, [ev.key for ev in new_events])

    # ---- ② 定刻通知 ----
    async def digest_user(self, uid: int, url: str, now: datetime.datetime) -> None:
        if database.is_dm_blocked(uid, now):
            return
        due = due_slots(uid, now)
        if not due:
            return
        if now < self._digest_retry_at.get(uid, now):
            return

        result = await self._fetch(uid, url, now)
        if result is None:
            self._digest_retry_at[uid] = now + datetime.timedelta(minutes=DIGEST_RETRY_MINUTES)
            return

        prefs = load_prefs(uid)
        days = min(prefs.max_days, DIGEST_MAX_DAYS) if prefs.max_days else DIGEST_MAX_DAYS
        horizon = now + datetime.timedelta(days=days)
        events = [ev for ev in result.events if ev.start <= horizon]

        notified = database.get_notified_keys(uid)
        new_keys = frozenset(ev.key for ev in events if ev.key not in notified)

        send_it = bool(events)
        if send_it and settings.CONDITIONAL_LATER_DIGEST:
            sent = database.get_digest_sent(uid)
            earlier_today = any(s.startswith(f"{now:%Y-%m-%d}") for s in sent)
            if earlier_today and not new_keys and not any(is_urgent(ev, now) for ev in events):
                send_it = False  # 2回目以降は、知らせることが無ければ送らない（送信数の節約）

        if send_it:
            latest = max(hhmm for _, hhmm in due)
            chunks = format_line.format_events(
                events, now, header=f"【定刻通知 {latest}：今後{days}日間の予定】", new_keys=new_keys
            )
            res = await self.pusher.send(uid, chunks, "digest", now)
            if res == PushResult.FAILED:
                self._digest_retry_at[uid] = now + datetime.timedelta(minutes=DIGEST_RETRY_MINUTES)
                return
            if res == PushResult.OK:
                database.mark_notified(uid, [ev.key for ev in events])  # 載せた予定は「通知済み」

        # 送った・送る必要がない・上限や拒否で諦めた、のいずれも、この回は済みとする
        database.mark_digest_sent(uid, [slot for slot, _ in due])
        self._digest_retry_at.pop(uid, None)

    # ---- ループ1回分 ----
    async def _guarded(self, coro_fn, uid: int, url: str, now: datetime.datetime) -> None:
        async with self._sem:
            try:
                await coro_fn(uid, url, now)
            except Exception as e:  # 1人の失敗で全体を止めない
                log.error("ユーザー %s の処理で想定外のエラー: %s", uid, type(e).__name__, exc_info=True)

    async def run_check_cycle(self, now: Optional[datetime.datetime] = None) -> None:
        now = now or self.svc.now_fn()
        users = store.active_users()
        await asyncio.gather(*[self._guarded(self.check_user, uid, url, now) for uid, url in users.items()])

    async def run_digest_cycle(self, now: Optional[datetime.datetime] = None) -> None:
        now = now or self.svc.now_fn()
        users = store.active_users()
        await asyncio.gather(*[self._guarded(self.digest_user, uid, url, now) for uid, url in users.items()])

    async def run_maintenance(self, now: Optional[datetime.datetime] = None) -> None:
        now = now or self.svc.now_fn()
        for name, fn in (
            ("古い記録の削除", lambda: database.cleanup_old_records(now)),
            ("研究用生ログの削除", lambda: database.cleanup_old_research_events(90)),
            ("DBバックアップ", lambda: database.backup_db(BACKUP_KEEP)),
        ):
            try:
                await asyncio.to_thread(fn)
            except Exception as e:
                log.error("日次メンテナンス（%s）に失敗: %s", name, type(e).__name__)
        await self.sync_quota(now)

    async def sync_quota(self, now: datetime.datetime) -> None:
        """LINE側の上限と今月の使用数を取得して反映する（取得できなければ手元の記録のまま）。"""
        try:
            limit = await asyncio.to_thread(self.svc.client.quota_limit)
            if limit:
                database.set_meta("line_quota_limit", str(limit))
            used = await asyncio.to_thread(self.svc.client.quota_consumption)
            if used is not None:
                store.sync_month_total(used, now)
        except Exception as e:
            log.warning("LINEの送信数の取得に失敗（手元の記録を使います）: %s", type(e).__name__)
        await self.pusher._maybe_warn(now)
