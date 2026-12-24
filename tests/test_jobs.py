import asyncio
import threading

import pytest

from darter.jobs import JobQueue, JobWorker, backoff_delay


def queue(tmp_path=None, **kw):
    kw.setdefault("jitter", False)
    kw.setdefault("backoff_base", 10.0)
    path = str(tmp_path / "jobs.db") if tmp_path else ":memory:"
    return JobQueue(path, **kw)


def test_enqueue_claim_complete_and_priority():
    q = queue()
    low = q.enqueue("a", {"n": 1}, priority=0)
    high = q.enqueue("a", {"n": 2}, priority=10)
    job = q.claim("w1")
    assert job.id == high and job.attempts == 1 and job.status == "running"
    assert q.complete(job.id, "other-worker") is False  # not the lease holder
    assert q.complete(job.id, "w1") is True
    assert q.get(job.id).status == "done"
    assert q.claim("w1").id == low
    assert q.metrics()["running"] == 1


def test_delay_and_idempotency_key():
    now = [1000.0]
    q = queue(clock=lambda: now[0])
    first = q.enqueue("a", delay=60, idempotency_key="k1")
    again = q.enqueue("a", {"different": True}, idempotency_key="k1")
    assert first == again
    assert q.claim("w") is None          # not due yet
    assert q.metrics()["scheduled"] == 1
    now[0] += 61
    assert q.claim("w").id == first


def test_fail_backoff_then_dead_letter_and_requeue():
    now = [1000.0]
    q = queue(clock=lambda: now[0])
    job_id = q.enqueue("flaky", max_attempts=2)
    job = q.claim("w")
    assert q.fail(job.id, "boom", "w") == "pending"
    assert q.get(job_id).run_at == 1010.0        # base backoff, no jitter
    assert q.claim("w") is None
    now[0] = 1010.0
    job = q.claim("w")
    assert job.attempts == 2
    assert q.fail(job.id, "boom again", "w") == "dead"
    assert [j.id for j in q.dead_letters()] == [job_id]
    assert q.metrics()["dead"] == 1
    assert q.requeue_dead(job_id) is True
    assert q.claim("w").attempts == 1            # fresh budget


def test_lease_expiry_reclaims_and_final_attempt_dies():
    now = [1000.0]
    q = queue(clock=lambda: now[0], lease_seconds=30)
    job_id = q.enqueue("a", max_attempts=2)
    assert q.claim("w1").id == job_id
    assert q.claim("w2") is None                 # leased, invisible
    now[0] += 31                                  # w1 died; lease expired
    reclaimed = q.claim("w2")
    assert reclaimed.id == job_id and reclaimed.attempts == 2
    now[0] += 31                                  # died on final attempt
    assert q.claim("w3") is None
    assert q.get(job_id).status == "dead"


def test_extend_lease_and_validation_and_purge():
    now = [1000.0]
    q = queue(clock=lambda: now[0], lease_seconds=30)
    job_id = q.enqueue("a")
    q.claim("w1")
    assert q.extend_lease(job_id, "w1", 100) is True
    now[0] += 50
    assert q.claim("w2") is None
    q.complete(job_id, "w1")
    now[0] += 8 * 86400
    assert q.purge(done_older_than=7 * 86400) == 1
    assert q.get(job_id) is None

    with pytest.raises(ValueError):
        q.enqueue("")
    with pytest.raises(ValueError):
        q.enqueue("a", {"blob": "x" * 300_000})
    with pytest.raises(ValueError):
        q.enqueue("a", max_attempts=0)


def test_backoff_delay_caps_and_jitters():
    assert backoff_delay(1, base=1, jitter=False) == 1
    assert backoff_delay(3, base=1, jitter=False) == 4
    assert backoff_delay(99, base=1, maximum=60, jitter=False) == 60
    assert backoff_delay(3, base=1, rand=lambda: 0.5) == 2.0


def test_concurrent_claims_never_double_claim(tmp_path):
    path = str(tmp_path / "jobs.db")
    producer = JobQueue(path)
    ids = {producer.enqueue("a", {"i": i}) for i in range(60)}
    claimed: list[str] = []
    lock = threading.Lock()

    def drain(worker):
        q = JobQueue(path)  # separate connection, like another process
        while True:
            job = q.claim(worker)
            if job is None:
                break
            with lock:
                claimed.append(job.id)
            q.complete(job.id, worker)
        q.close()

    threads = [threading.Thread(target=drain, args=(f"w{i}",))
               for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(claimed) == sorted(ids)        # each exactly once
    assert producer.metrics()["done"] == 60


async def test_worker_runs_sync_and_async_handlers():
    q = queue()
    seen = []
    worker = JobWorker(q, concurrency=2, poll_interval=0.01)

    @worker.handler("sync_job")
    def sync_job(payload):
        seen.append(("sync", payload))

    @worker.handler("async_job")
    async def async_job(payload, job):
        seen.append(("async", payload, job.name))

    q.enqueue("sync_job", 1)
    q.enqueue("async_job", 2)
    assert await worker.run_once() is True
    assert await worker.run_once() is True
    assert await worker.run_once() is False
    assert ("sync", 1) in seen and ("async", 2, "async_job") in seen
    assert worker.metrics == {"claimed": 2, "completed": 2,
                              "failed": 0, "dead": 0}


async def test_worker_failure_retries_to_dlq_and_unknown_handler():
    now = [1000.0]
    q = queue(clock=lambda: now[0], backoff_base=0.0)
    worker = JobWorker(q)

    @worker.handler("bad")
    async def bad(payload):
        raise RuntimeError("nope")

    q.enqueue("bad", max_attempts=2)
    q.enqueue("missing-handler", max_attempts=1)
    for _ in range(3):
        assert await worker.run_once() is True
    assert q.metrics()["dead"] == 2
    assert worker.metrics["dead"] == 2
    errors = {j.name: j.last_error for j in q.dead_letters()}
    assert "RuntimeError: nope" in errors["bad"]
    assert "no handler" in errors["missing-handler"]


async def test_worker_run_forever_graceful_stop(tmp_path):
    q = queue(tmp_path)
    done = []
    worker = JobWorker(q, concurrency=3, poll_interval=0.01)

    @worker.handler("a")
    async def handle(payload):
        await asyncio.sleep(0.01)
        done.append(payload)

    for i in range(9):
        q.enqueue("a", i)
    runner = asyncio.create_task(worker.run_forever())
    for _ in range(200):
        if len(done) == 9:
            break
        await asyncio.sleep(0.01)
    await worker.stop(timeout=5)
    await asyncio.wait_for(runner, 5)
    assert sorted(done) == list(range(9))
    assert q.metrics()["done"] == 9


async def test_worker_heartbeat_keeps_long_job_leased():
    q = JobQueue(":memory:", lease_seconds=0.3, jitter=False)
    worker = JobWorker(q, poll_interval=0.01)

    @worker.handler("slow")
    async def slow(payload):
        await asyncio.sleep(0.7)   # > lease; heartbeat must extend it

    job_id = q.enqueue("slow")
    runner = asyncio.create_task(worker.run_once())
    await asyncio.sleep(0.45)      # original lease would have expired
    assert q.claim("thief") is None
    assert await runner is True
    assert q.get(job_id).status == "done"
