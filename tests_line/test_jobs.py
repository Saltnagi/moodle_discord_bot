import datetime
from datetime import timedelta

import database
from errors import FailureKind, MoodleError
from line_bot import jobs, settings, store
from line_bot.jobs import PushResult, Runner, due_slots
from line_bot.line_api import LineApiError
from conftest import LINE_ID, NOW, make_event, make_result, register_user


def key_of(ev):
    return ev.key


async def test_reminder_sent_once(svc, holder, client):
    uid = register_user()
    holder.result = make_result([make_event("e1", "「課題」の提出期限", NOW + timedelta(minutes=30))])
    runner = Runner(svc)
    await runner.run_check_cycle(NOW)
    assert len(client.pushes) == 1 and "提出期限が近い" in client.pushed_texts()[0]
    await runner.run_check_cycle(NOW + timedelta(minutes=3))
    assert len(client.pushes) == 1                              # 2回目は送らない
    assert store.month_by_kind(NOW) == {"reminder": 1}


async def test_new_event_urgent_now_others_wait_for_digest(svc, holder, client):
    uid = register_user()
    urgent = make_event("u", "「急ぎ」の提出期限", NOW + timedelta(hours=10))
    later = make_event("l", "「先」の提出期限", NOW + timedelta(days=5))
    holder.result = make_result([urgent, later])
    runner = Runner(svc)
    await runner.run_check_cycle(NOW)
    texts = client.pushed_texts()
    assert len(texts) == 1 and "急ぎ" in texts[0] and "先" not in texts[0]
    assert urgent.key in database.get_notified_keys(uid) and later.key not in database.get_notified_keys(uid)

    # 定刻通知にまとめて、新着には【新】が付く
    await runner.run_digest_cycle(NOW)
    digest = "\n".join(client.pushed_texts()[1:])
    assert "定刻通知" in digest and "先" in digest and "【新】" in digest
    assert later.key in database.get_notified_keys(uid)


async def test_digest_mode_never_pushes_new_immediately(svc, holder, client, monkeypatch):
    monkeypatch.setattr(settings, "NEW_EVENT_PUSH", "digest")
    register_user()
    holder.result = make_result([make_event("u", "急ぎ", NOW + timedelta(hours=2, minutes=5))])
    await Runner(svc).run_check_cycle(NOW)
    assert client.pushes == []


async def test_all_mode_pushes_every_new_event(svc, holder, client, monkeypatch):
    monkeypatch.setattr(settings, "NEW_EVENT_PUSH", "all")
    register_user()
    holder.result = make_result([make_event("l", "先", NOW + timedelta(days=5))])
    await Runner(svc).run_check_cycle(NOW)
    assert len(client.pushes) == 1


async def test_digest_second_slot_only_when_needed(svc, holder, client):
    uid = register_user()
    ev = make_event("e1", "「課題」の提出期限", NOW + timedelta(days=3))
    holder.result = make_result([ev])
    runner = Runner(svc)
    await runner.run_digest_cycle(NOW)                          # 8:30 → 送る
    assert len(client.pushes) == 1

    evening = NOW.replace(hour=18, minute=0)
    await runner.run_digest_cycle(evening)                      # 18:00 → 新着も期限間近も無いので送らない
    assert len(client.pushes) == 1
    assert "2026-12-18 18:00" in database.get_digest_sent(uid)  # 済みとして記録（再試行しない）

    # 別の日の18:00に、新着があれば送る
    uid2_event = make_event("e2", "新しい課題", NOW + timedelta(days=4))
    holder.result = make_result([ev, uid2_event])
    holder.now = evening
    await runner.run_digest_cycle(evening + timedelta(days=1) - timedelta(days=1))
    # （同じ日の18:00は記録済みのため、新規の slot は無い。翌日の朝に新着として載ることを確認する）
    nextday = NOW + timedelta(days=1)
    await runner.run_digest_cycle(nextday)
    assert "【新】" in client.pushed_texts()[-1] and "新しい課題" in client.pushed_texts()[-1]


async def test_digest_second_slot_sends_when_urgent_exists(svc, holder, client):
    register_user()
    ev = make_event("e1", "「課題」の提出期限", NOW + timedelta(hours=20))
    holder.result = make_result([ev])
    runner = Runner(svc)
    await runner.run_digest_cycle(NOW)
    n = len(client.pushes)
    await runner.run_digest_cycle(NOW.replace(hour=18, minute=0))
    assert len(client.pushes) == n + 1                          # 24時間以内の予定があるので送る


async def test_digest_not_sent_without_events_but_marked(svc, holder, client):
    uid = register_user()
    holder.result = make_result([])
    await Runner(svc).run_digest_cycle(NOW)
    assert client.pushes == [] and "2026-12-18 08:30" in database.get_digest_sent(uid)


async def test_digest_respects_period_horizon(svc, holder, client):
    uid = register_user()
    database.set_period_days(uid, 2)
    holder.result = make_result([make_event("a", "近い", NOW + timedelta(days=1)), make_event("b", "遠い", NOW + timedelta(days=4))])
    await Runner(svc).run_digest_cycle(NOW)
    body = client.pushed_texts()[0]
    assert "今後2日間" in body and "近い" in body and "遠い" not in body


def test_due_slots_grace(db):
    uid = register_user()
    assert [s for s, _ in due_slots(uid, NOW)] == ["2026-12-18 08:30"]
    assert due_slots(uid, NOW + timedelta(minutes=61)) == []    # 猶予（60分）を過ぎたら対象外
    assert due_slots(uid, NOW - timedelta(minutes=1)) == []     # 定刻前


async def test_failed_push_retries_later(svc, holder, client):
    uid = register_user()
    holder.result = make_result([make_event("e1", "課題", NOW + timedelta(days=1))])
    client.push_error = LineApiError(500, "boom")
    runner = Runner(svc)
    await runner.run_digest_cycle(NOW)
    assert database.get_digest_sent(uid) == set()               # 記録しない
    client.push_error = None
    await runner.run_digest_cycle(NOW + timedelta(minutes=1))   # 待ち時間（5分）中は再試行しない
    assert client.pushes == []
    await runner.run_digest_cycle(NOW + timedelta(minutes=6))
    assert len(client.pushes) == 1


async def test_unreachable_user_is_blocked_but_auth_error_is_not(svc, holder, client):
    uid = register_user()
    holder.result = make_result([make_event("e1", "課題", NOW + timedelta(minutes=20))])
    client.push_error = LineApiError(401, "bad token")
    pusher = jobs.Pusher(svc)
    assert await pusher.send(uid, ["x"], "digest", NOW) == PushResult.FAILED
    assert not database.is_dm_blocked(uid, NOW)                 # 設定の問題でユーザーを止めない
    client.push_error = LineApiError(400, "not a friend")
    assert await pusher.send(uid, ["x"], "digest", NOW) == PushResult.BLOCKED
    assert database.is_dm_blocked(uid, NOW)
    client.push_error = None
    await Runner(svc).run_check_cycle(NOW)                      # 見送り中は取得も送信もしない
    assert client.pushes == []


async def test_unfollowed_user_gets_nothing(svc, holder, client):
    register_user()
    holder.result = make_result([make_event("e1", "課題", NOW + timedelta(minutes=20))])
    store.set_following(LINE_ID, False)
    await Runner(svc).run_check_cycle(NOW)
    assert client.pushes == []


async def test_quota_blocks_low_priority_first(svc, client, db):
    uid = register_user()
    database.set_meta("line_quota_limit", "10")
    pusher = jobs.Pusher(svc)
    store.add_pushed("digest", 9, NOW)
    assert await pusher.send(uid, ["a"], "new", NOW) == PushResult.QUOTA      # 10通目は95%超 → 新着は止める
    assert await pusher.send(uid, ["a"], "digest", NOW) == PushResult.QUOTA   # 定刻通知も止める
    assert await pusher.send(uid, ["a"], "reminder", NOW) == PushResult.OK    # 期限リマインドは送る（10通目）
    assert await pusher.send(uid, ["a"], "reminder", NOW) == PushResult.QUOTA # 上限を超える分は全て止める
    assert store.month_total(NOW) == 10 and len(client.pushes) == 1


async def test_quota_is_per_month_and_unlimited_when_zero(svc, client, db):
    uid = register_user()
    pusher = jobs.Pusher(svc)
    database.set_meta("line_quota_limit", "1")
    assert await pusher.send(uid, ["a"], "reminder", NOW) == PushResult.OK
    assert await pusher.send(uid, ["a"], "reminder", NOW) == PushResult.QUOTA
    next_month = NOW + timedelta(days=20)
    assert await pusher.send(uid, ["a"], "reminder", next_month) == PushResult.OK
    database.set_meta("line_quota_limit", "0")
    assert await pusher.send(uid, ["a"] * 5, "digest", next_month) == PushResult.OK


async def test_chunks_are_split_into_requests_of_five(svc, client, db):
    uid = register_user()
    await jobs.Pusher(svc).send(uid, [f"c{i}" for i in range(7)], "digest", NOW)
    assert [len(m) for _, m in client.pushes] == [5, 2] and store.month_total(NOW) == 2


async def test_admin_warning_sent_once(svc, client, db, monkeypatch):
    uid = register_user()
    monkeypatch.setattr(settings, "ADMIN_LINE_USER_ID", "Uadmin")
    database.set_meta("line_quota_limit", "10")
    pusher = jobs.Pusher(svc)
    store.add_pushed("digest", 7, NOW)
    await pusher.send(uid, ["a"], "digest", NOW)                              # 8通=80% → 警告を1回
    await pusher.send(uid, ["a"], "digest", NOW)                              # 9通目は95%超で停止 → 停止の連絡を1回
    await pusher.send(uid, ["a"], "digest", NOW)                              # 以降は連絡を繰り返さない
    admin = [p[1][0]["text"] for p in client.pushes if p[0] == "Uadmin"]
    assert len([x for x in admin if "80%" in x]) == 1
    assert len([x for x in admin if "停止しました" in x]) == 1


async def test_sync_quota_reads_line_side(svc, client, db):
    client.limit, client.used = 200, 57
    await Runner(svc).sync_quota(NOW)
    assert database.get_meta("line_quota_limit") == "200" and store.month_total(NOW) == 57
    client.used = 40                                            # 手元の記録を下回る値では下げない
    await Runner(svc).sync_quota(NOW)
    assert store.month_total(NOW) == 57


async def test_health_invalid_notice_and_recovery(svc, holder, client):
    uid = register_user()
    runner = Runner(svc)
    holder.error = MoodleError("無効", FailureKind.INVALID)
    holder.result = make_result([])
    t = NOW
    for _ in range(4):                                          # 失敗が3時間以上続いたら案内する
        await runner.run_check_cycle(t)
        t += timedelta(minutes=70)
    assert any("無効になっている可能性" in x for x in client.pushed_texts())
    holder.error = None
    await runner.run_check_cycle(t + timedelta(hours=7))        # 案内後の再試行間隔を過ぎてから復旧
    assert any("再開しました" in x for x in client.pushed_texts())
