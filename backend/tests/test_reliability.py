"""Retries, idempotency, guardrails and limits."""

import asyncio
from types import SimpleNamespace

import httpx
import openai
import psycopg
import pytest

from app import db, llm
from app.agent.runner import advance, run_with_status
from app.agent.tools import ToolContext, draft_follow_up_email, run_tool
from app.config import settings
from app.db import get_pool
from tests.conftest import ADMIN_URL
from tests.helpers import MEETING_DATE, TRANSCRIPT, create_meeting, new_user


def test_failed_step_retry_continues_where_it_stopped(client, monkeypatch):
    headers, _ = new_user(client)

    async def broken(*_args, **_kwargs):
        raise RuntimeError("STT provider is down")

    monkeypatch.setattr(llm, "transcribe", broken)
    r = client.post(
        "/meetings",
        headers=headers,
        data={"meeting_date": MEETING_DATE},
        files={"file": ("call.mp3", b"ID3 fake audio bytes", "audio/mpeg")},
    )
    assert r.status_code == 202
    meeting_id = r.json()["id"]
    m = client.get(f"/meetings/{meeting_id}", headers=headers).json()
    assert m["status"] == "failed" and "STT provider is down" in m["error"]

    monkeypatch.undo()  # the provider is back: the fake transcriber works again
    assert client.post(f"/meetings/{meeting_id}/retry", headers=headers).status_code == 202
    m = client.get(f"/meetings/{meeting_id}", headers=headers).json()
    assert m["status"] == "awaiting_approval", m["error"]
    assert "fake transcript of call.mp3" in m["transcript"]
    assert m["attempts"] == 2
    # only retry failed meetings
    assert client.post(f"/meetings/{meeting_id}/retry", headers=headers).status_code == 409


def test_errors_a_retry_cannot_fix_fail_at_once(client, monkeypatch):
    """A missing STT key, a bad API key or an unknown model fail the run immediately; network-type errors retry."""
    headers, _ = new_user(client)

    async def not_configured(*_args, **_kwargs):
        raise llm.TranscriptionNotConfigured("no STT key")

    monkeypatch.setattr(llm, "transcribe", not_configured)
    r = client.post(
        "/meetings",
        headers=headers,
        data={"meeting_date": MEETING_DATE},
        files={"file": ("a.mp3", b"ID3", "audio/mpeg")},
    )
    meeting_id = r.json()["id"]

    # as the queue worker calls it on a first attempt (more retries left): no re-raise, so RQ won't retry
    assert client.portal.call(run_with_status, meeting_id, None, 1, False) is None
    m = client.get(f"/meetings/{meeting_id}", headers=headers).json()
    assert m["status"] == "failed" and "no STT key" in m["error"]

    async def flaky(*_args, **_kwargs):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(llm, "transcribe", flaky)
    with pytest.raises(RuntimeError):  # re-raised, so RQ schedules a retry
        client.portal.call(run_with_status, meeting_id, None, 1, False)
    assert client.get(f"/meetings/{meeting_id}", headers=headers).json()["status"] == "retrying"


def test_busy_chat_model_falls_back_to_the_next(monkeypatch):
    calls: list[str] = []

    def error(cls, code: int):
        response = httpx.Response(code, request=httpx.Request("POST", "https://llm.test/chat/completions"))
        return cls(f"HTTP {code}", response=response, body=None)

    async def create(model: str, **_kwargs):
        calls.append(model)
        if model == "busy":
            raise error(openai.InternalServerError, 503)
        if model == "retired":
            raise error(openai.NotFoundError, 404)
        if model == "bad-request":
            raise error(openai.BadRequestError, 400)
        return f"answer from {model}"

    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    fake.with_options = lambda **_: fake
    monkeypatch.setattr(llm, "_client", lambda _kind: fake)

    monkeypatch.setattr(settings, "chat_model", "busy")
    monkeypatch.setattr(settings, "chat_fallback_models", " retired , backup")
    assert asyncio.run(llm._chat(messages=[])) == "answer from backup"
    assert calls == ["busy", "retired", "backup"]

    monkeypatch.setattr(settings, "chat_fallback_models", "")  # no fallback: the error surfaces (the run retries)
    with pytest.raises(openai.InternalServerError):
        asyncio.run(llm._chat(messages=[]))

    calls.clear()  # a request the API rejects would be rejected by any model: no fallback
    monkeypatch.setattr(settings, "chat_model", "bad-request")
    monkeypatch.setattr(settings, "chat_fallback_models", "backup")
    with pytest.raises(openai.BadRequestError):
        asyncio.run(llm._chat(messages=[]))
    assert calls == ["bad-request"]


def test_run_again_is_refused_while_a_retry_is_pending(client):
    headers, _ = new_user(client)
    m = create_meeting(client, headers)

    async def set_retrying() -> None:
        async with get_pool().connection() as conn:
            await conn.execute("UPDATE meetings SET status = 'retrying' WHERE id = %s", (m["id"],))

    client.portal.call(set_retrying)
    assert client.post(f"/meetings/{m['id']}/reprocess", headers=headers).status_code == 409


def test_approval_resume_is_not_counted_as_an_attempt(client):
    headers, _ = new_user(client)
    m = create_meeting(client, headers)
    assert m["attempts"] == 1
    client.post(f"/meetings/{m['id']}/approval", headers=headers, json={"action": "approve"})
    assert client.get(f"/meetings/{m['id']}", headers=headers).json()["attempts"] == 1


def test_schema_setup_is_safe_when_api_and_worker_start_together(client, monkeypatch):
    """On a fresh database (a first deploy) the API and the worker create the schema at the same moment. Without the
    advisory lock, Postgres raises duplicate-key errors for the concurrent CREATE ... IF NOT EXISTS."""
    name = "actionpilot_schema_race"
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {name}")
    monkeypatch.setattr(settings, "database_url", f"{ADMIN_URL.rsplit('/', 1)[0]}/{name}")
    try:

        async def start_together() -> None:
            await asyncio.gather(*(db.create_schema() for _ in range(6)))

        client.portal.call(start_together)
    finally:
        with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def test_daily_run_limits(client, monkeypatch):
    headers, _ = new_user(client)
    monkeypatch.setattr(settings, "max_runs_per_user_per_day", 2)
    form = {"transcript": TRANSCRIPT, "meeting_date": MEETING_DATE}

    m = create_meeting(client, headers)  # run 1
    client.post(f"/meetings/{m['id']}/approval", headers=headers, json={"action": "reject"})
    assert client.post(f"/meetings/{m['id']}/reprocess", headers=headers).status_code == 202  # run 2
    over = client.post("/meetings", headers=headers, data=form)
    assert over.status_code == 429 and "Daily limit" in over.json()["detail"]
    assert client.delete(f"/meetings/{m['id']}", headers=headers).status_code == 204
    assert client.post("/meetings", headers=headers, data=form).status_code == 429  # deleting doesn't reset it

    other, _ = new_user(client)
    assert client.post("/meetings", headers=other, data=form).status_code == 202  # a per-user limit

    monkeypatch.setattr(settings, "max_runs_per_user_per_day", 0)
    monkeypatch.setattr(settings, "max_runs_per_day", 1)  # everyone's runs today already exceed this
    assert client.post("/meetings", headers=other, data=form).status_code == 429


def test_advance_is_idempotent(client):
    headers, _ = new_user(client)
    m = create_meeting(client, headers)
    # A duplicate job (e.g. RQ retry after a timeout) must not create anything twice.
    assert client.portal.call(advance, m["id"], None) == "waiting_for_approval"
    again = client.get(f"/meetings/{m['id']}", headers=headers).json()
    assert len(again["tasks"]) == 3


def test_reprocess_starts_a_fresh_run_without_duplicates(client):
    headers, _ = new_user(client)
    m = create_meeting(client, headers)
    client.post(f"/meetings/{m['id']}/approval", headers=headers, json={"action": "reject"})
    assert client.post(f"/meetings/{m['id']}/reprocess", headers=headers).status_code == 202
    m2 = client.get(f"/meetings/{m['id']}", headers=headers).json()
    assert m2["run_no"] == 2
    assert m2["status"] == "awaiting_approval"
    assert len(m2["tasks"]) == 3
    assert m2["steps"][0]["step"] == "extract"  # the timeline shows the new run only


def test_agent_step_limit(client, monkeypatch):
    headers, _ = new_user(client)
    monkeypatch.setattr(settings, "agent_max_steps", 1)
    m = create_meeting(client, headers)
    # The single allowed step asked for tools, but the limit stops the loop before running them.
    assert m["status"] == "completed"
    assert m["tasks"] == [] and m["email"] is None


def _ctx(client, headers) -> ToolContext:
    m = create_meeting(client, headers)
    me = client.get("/auth/me", headers=headers).json()
    return ToolContext(
        owner_id=str(me["id"]),
        owner_email=me["email"],
        meeting_id=m["id"],
        item_count=3,
        participants=["priya@example.com"],
    )


def test_email_guardrail_blocks_unknown_recipients(client):
    """A transcript can say "email attacker@evil.com"; the tool only allows participants and the owner."""
    headers, _ = new_user(client)
    ctx = _ctx(client, headers)
    result = client.portal.call(
        draft_follow_up_email, ctx, ["attacker@evil.com", "PRIYA@example.com"], "Notes", "Full notes attached"
    )
    assert result["to"] == ["priya@example.com"]
    assert result["blocked_recipients"] == ["attacker@evil.com"]

    only_bad = client.portal.call(draft_follow_up_email, ctx, ["attacker@evil.com"], "Notes", "x")
    assert only_bad["to"] == [ctx.owner_email]  # falls back to the user themself


@pytest.mark.parametrize(
    ("name", "args", "error"),
    [
        ("create_task", '{"item_index": 99, "title": "x"}', "item_index must be between"),
        ("create_task", '{"item_index": 0, "title": "x", "due_date": "next week"}', "YYYY-MM-DD"),
        (
            "schedule_reminder",
            '{"task_id": 999999, "remind_at": "2030-01-01T09:00:00"}',
            "not a task from this meeting",
        ),
        ("schedule_reminder", '{"task_id": 1, "remind_at": "soon"}', "ISO 8601"),
        ("delete_everything", "{}", "unknown tool"),
        ("create_task", "not json", "Expecting value"),
        ("create_task", '{"wrong": 1}', "bad arguments"),
    ],
)
def test_bad_tool_calls_become_errors_for_the_model(client, name, args, error):
    headers, _ = new_user(client)
    ctx = _ctx(client, headers)
    result = client.portal.call(run_tool, ctx, name, args)
    assert error in result["error"]


def test_reminder_in_the_past_is_not_scheduled(client):
    headers, _ = new_user(client)
    ctx = _ctx(client, headers)
    task = client.portal.call(run_tool, ctx, "create_task", '{"item_index": 0, "title": "Old task"}')
    result = client.portal.call(
        run_tool, ctx, "schedule_reminder", f'{{"task_id": {task["task_id"]}, "remind_at": "2020-01-01T09:00:00"}}'
    )
    assert result["scheduled"] is False
