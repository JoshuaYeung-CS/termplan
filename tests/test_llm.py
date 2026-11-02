"""Retry behaviour of the Token Factory client: 429 and 5xx are retried with backoff, other errors are not."""

from __future__ import annotations

import httpx
import pytest

import termplan.llm as llm_mod
from termplan.llm import ChatClient, LLMError

SCHEMA = {"type": "object", "properties": {}}
MESSAGES = [{"role": "user", "content": "hi"}]


def _ok() -> httpx.Response:
    return httpx.Response(200, json={
        "id": "x", "object": "chat.completion", "created": 0, "model": "m",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": '{"ok": true}'}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    })


def _client(statuses: list[int], max_retries: int = 3) -> tuple[ChatClient, list[int]]:
    """A client whose server answers with each status in turn, then 200."""
    seen: list[int] = []
    queue = list(statuses)

    def handler(request: httpx.Request) -> httpx.Response:
        status = queue.pop(0) if queue else 200
        seen.append(status)
        if status == 200:
            return _ok()
        return httpx.Response(status, json={"error": {"message": f"status {status}"}})

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://mock.local")
    client = ChatClient(api_key="k", base_url="http://mock.local/v1/", http_client=http, max_retries=max_retries)
    return client, seen


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    slept: list[float] = []
    monkeypatch.setattr(llm_mod.time, "sleep", slept.append)
    return slept


@pytest.mark.parametrize("status", [429, 500, 503])
def test_retries_then_succeeds(status, sleeps):
    client, seen = _client([status, status])
    out = client.complete(model="m", messages=MESSAGES, schema=SCHEMA)
    assert out.text == '{"ok": true}' and out.usage["total_tokens"] == 5
    assert seen == [status, status, 200]
    assert sleeps == [1.0, 2.0]  # exponential backoff
    assert client.calls == 1


@pytest.mark.parametrize("status", [429, 503])
def test_gives_up_after_max_retries(status, sleeps):
    client, seen = _client([status] * 5, max_retries=2)
    with pytest.raises(LLMError):
        client.complete(model="m", messages=MESSAGES, schema=SCHEMA)
    assert len(seen) == 3 and len(sleeps) == 2


def test_auth_error_is_not_retried(sleeps):
    client, seen = _client([401])
    with pytest.raises(LLMError, match="HTTP 401"):
        client.complete(model="m", messages=MESSAGES, schema=SCHEMA)
    assert seen == [401] and sleeps == []
