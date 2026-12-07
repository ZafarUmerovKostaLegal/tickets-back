import asyncio
import json

import pytest

from presentation import notify_jobs


@pytest.mark.asyncio
async def test_enqueue_without_worker_returns_before_mail_finishes(monkeypatch):
    """Approve must not wait for the mail: without a job worker the mail runs as a background task."""
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[dict] = []

    async def slow_handler(**kwargs):
        started.set()
        await release.wait()
        calls.append(kwargs)

    monkeypatch.setattr(notify_jobs, "worker_running", lambda: False)
    monkeypatch.setitem(notify_jobs._HANDLERS, "expenses.author_decision", slow_handler)

    await asyncio.wait_for(
        notify_jobs.enqueue("expenses.author_decision", expense_id="KL1", decision="approved"),
        timeout=0.5,
    )
    await asyncio.wait_for(started.wait(), timeout=0.5)
    assert calls == []

    release.set()
    await asyncio.gather(*list(notify_jobs._inflight))
    assert calls == [{"expense_id": "KL1", "decision": "approved"}]


@pytest.mark.asyncio
async def test_enqueue_with_worker_defers_to_queue(monkeypatch):
    deferred: list[tuple[str, dict]] = []

    async def fake_defer(name, /, **kwargs):
        deferred.append((name, kwargs))

    monkeypatch.setattr(notify_jobs, "worker_running", lambda: True)
    monkeypatch.setattr(notify_jobs, "defer", fake_defer)

    await notify_jobs.enqueue(
        "expenses.paid",
        authorization="Bearer x",
        expense_id="KL2",
        paid_by_user_id=7,
        paid_by_display_name="Mod",
        paid_by_email=None,
        personal_payout=True,
    )

    assert [name for name, _ in deferred] == ["expenses.paid"]
    json.dumps(deferred[0][1])  # job payloads go to Redis as JSON


@pytest.mark.asyncio
async def test_handler_failure_is_logged_not_raised(monkeypatch):
    async def broken(**_kwargs):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(notify_jobs, "worker_running", lambda: False)
    monkeypatch.setitem(notify_jobs._HANDLERS, "expenses.moderation_mail", broken)

    await notify_jobs.enqueue("expenses.moderation_mail", expense_id="KL3", actor={}, authorization=None)
    await asyncio.gather(*list(notify_jobs._inflight))


def test_every_handler_is_a_registered_job():
    from backend_common import jobs

    for name, handler in notify_jobs._HANDLERS.items():
        assert jobs._handlers[name] is handler


def test_actor_payload_is_json():
    actor = notify_jobs.actor_of({"id": 1, "email": "a@b.c", "display_name": "A", "authorization": "secret", "role": "x"})
    assert actor == {"id": 1, "email": "a@b.c", "display_name": "A"}
    json.dumps(actor)
