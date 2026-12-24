import asyncio
import json

import pytest

from darter.webhooks import WebhookDispatcher, sign, verify

SECRET = "endpoint-secret"


def no_sleep(delays):
    async def sleeper(delay):
        delays.append(delay)
    return sleeper


def test_sign_verify_roundtrip_and_replay_window():
    body = b'{"order_id":42}'
    header = f"t=1000,v1={sign(SECRET, body, 1000)}"
    assert verify(SECRET, body, header, now=1100) is True
    assert verify(SECRET, body, header, now=1000 + 301) is False  # replay
    assert verify(SECRET, b'{"order_id":43}', header, now=1100) is False
    assert verify("wrong", body, header, now=1100) is False
    assert verify(SECRET, body, "garbage", now=1100) is False
    assert verify(SECRET, body, "", now=1100) is False


async def test_deliver_success_signs_headers():
    seen = {}

    async def sender(url, headers, body):
        seen.update(url=url, headers=headers, body=body)
        return 200

    hooks = WebhookDispatcher(sender, clock=lambda: 1000.0)
    delivery = await hooks.deliver(
        "https://example.com/hook", event="order.paid",
        payload={"order_id": 42}, secret=SECRET)
    assert delivery.status == "delivered" and delivery.attempts == 1
    assert seen["headers"]["x-darter-event"] == "order.paid"
    assert seen["headers"]["x-darter-delivery"] == delivery.id
    assert json.loads(seen["body"]) == {"order_id": 42}
    assert verify(SECRET, seen["body"],
                  seen["headers"]["x-darter-signature"], now=1000)
    assert hooks.metrics == {"attempted": 1, "delivered": 1,
                             "dead": 0, "retried": 0}


async def test_retry_on_5xx_and_network_then_success():
    statuses = [500, ConnectionError("down"), 204]
    delays = []

    def sender(url, headers, body):
        result = statuses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    hooks = WebhookDispatcher(sender, retry_schedule=(5.0, 30.0),
                              sleeper=no_sleep(delays))
    delivery = await hooks.deliver("https://example.com/h", event="e",
                                   payload={}, secret=SECRET)
    assert delivery.status == "delivered" and delivery.attempts == 3
    assert delays == [5.0, 30.0]
    assert hooks.metrics["retried"] == 2


async def test_permanent_4xx_dead_letters_immediately():
    delays = []
    hooks = WebhookDispatcher(lambda u, h, b: 404,
                              sleeper=no_sleep(delays))
    delivery = await hooks.deliver("https://example.com/h", event="e",
                                   payload={}, secret=SECRET)
    assert delivery.status == "dead" and delivery.attempts == 1
    assert delays == [] and list(hooks.dead_letters) == [delivery]
    assert delivery.last_error == "HTTP 404"


async def test_retry_exhaustion_dead_letters():
    delays = []
    hooks = WebhookDispatcher(lambda u, h, b: (503, {}, b"busy"),
                              retry_schedule=(1.0, 2.0),
                              sleeper=no_sleep(delays))
    delivery = await hooks.deliver("https://example.com/h", event="e",
                                   payload={}, secret=SECRET)
    assert delivery.status == "dead" and delivery.attempts == 3
    assert delays == [1.0, 2.0]
    assert hooks.metrics["dead"] == 1


async def test_enqueue_process_due_reschedules():
    now = [1000.0]
    statuses = [500, 200]
    hooks = WebhookDispatcher(lambda u, h, b: statuses.pop(0),
                              retry_schedule=(60.0,),
                              clock=lambda: now[0])
    delivery = hooks.enqueue("https://example.com/h", event="e",
                             payload={}, secret=SECRET)
    assert await hooks.process_due() == 1
    assert delivery.status == "pending"
    assert delivery.next_attempt_at == 1060.0
    assert await hooks.process_due() == 0       # not due yet
    now[0] = 1060.0
    assert await hooks.process_due() == 1
    assert delivery.status == "delivered" and hooks.pending == []


async def test_run_forever_until_stop():
    hooks = WebhookDispatcher(lambda u, h, b: 200)
    hooks.enqueue("https://example.com/h", event="e", payload={},
                  secret=SECRET)
    stop = asyncio.Event()
    runner = asyncio.create_task(hooks.run_forever(poll_interval=0.01,
                                                   stop=stop))
    for _ in range(100):
        if hooks.metrics["delivered"]:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(runner, 5)
    assert hooks.metrics["delivered"] == 1


async def test_validation_and_bounded_log():
    hooks = WebhookDispatcher(lambda u, h, b: 200, log_limit=3,
                              dlq_limit=2)
    with pytest.raises(ValueError):
        await hooks.deliver("ftp://example.com", event="e", payload={},
                            secret=SECRET)
    with pytest.raises(ValueError):
        await hooks.deliver("https://example.com", event="e", payload={},
                            secret="")
    with pytest.raises(ValueError):
        await hooks.deliver("https://example.com", event="e",
                            payload={"blob": "x" * 300_000}, secret=SECRET)
    for i in range(5):
        await hooks.deliver("https://example.com/h", event="e",
                            payload={"i": i}, secret=SECRET)
    assert len(hooks.log) == 3                  # bounded


async def test_concurrent_deliveries():
    async def sender(url, headers, body):
        await asyncio.sleep(0.001)
        return 200

    hooks = WebhookDispatcher(sender)
    deliveries = await asyncio.gather(*(
        hooks.deliver("https://example.com/h", event="e",
                      payload={"i": i}, secret=SECRET)
        for i in range(25)))
    assert all(d.status == "delivered" for d in deliveries)
    assert len({d.id for d in deliveries}) == 25
    assert hooks.metrics["delivered"] == 25
