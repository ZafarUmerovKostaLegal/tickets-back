import asyncio

import pytest

from support.service_path import ensure_service_in_path

ensure_service_in_path("legal_hub")


@pytest.fixture
def sent(monkeypatch):
    import office.legal_hub.application.task_mail as task_mail

    calls: list[dict] = []

    class FakeResponse:
        status_code = 201

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, headers=None):
            calls.append({"url": url, "json": json, "headers": headers})
            return FakeResponse()

    monkeypatch.setattr(task_mail.httpx, "AsyncClient", FakeClient)
    return calls


def _settings(**overrides):
    from office.legal_hub.infrastructure.config import Settings

    values = {"ws_internal_secret": "s3cret", "smtp_host": "", "smtp_user": "", "smtp_password": "", **overrides}
    return Settings().model_copy(update=values)


def test_assignee_gets_an_in_app_notification_without_mail(sent):
    from office.legal_hub.application.task_mail import notify_assignee

    asyncio.run(notify_assignee(
        _settings(), authorization="", assignee_user_id=12, actor={"id": 4, "display_name": "Partner P"},
        title="SPA review", project="Falcon", due_on="2026-12-05", kind="assigned",
    ))
    assert len(sent) == 1
    body = sent[0]["json"]
    assert body["recipient_user_id"] == 12 and body["notification_type"] == "legal_hub_assigned"
    assert body["title"] == "Новая задача: SPA review"
    assert "Partner P назначил вам задачу «SPA review»" in body["description"] and "Срок: 2026-12-05" in body["description"]
    assert sent[0]["headers"] == {"X-Internal-Key": "s3cret"}


def test_no_notification_to_yourself_or_without_secret(sent):
    from office.legal_hub.application.task_mail import notify_assignee

    asyncio.run(notify_assignee(
        _settings(), authorization="", assignee_user_id=4, actor={"id": 4}, title="x", project="", due_on=None, kind="assigned",
    ))
    asyncio.run(notify_assignee(
        _settings(ws_internal_secret=""), authorization="", assignee_user_id=12, actor={"id": 4}, title="x", project="", due_on=None, kind="assigned",
    ))
    assert sent == []
