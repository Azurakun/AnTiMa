import asyncio
from types import SimpleNamespace

from utils import ai_client


def _fake_client():
    seen = []

    async def create(*args, **kwargs):
        seen.append(kwargs)
        return "ok"

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), seen


def test_calls_without_a_limit_get_the_default_cap():
    client, seen = _fake_client()
    ai_client._add_defaults(client, {"reasoning": {"enabled": False}}, 4096)
    asyncio.run(client.chat.completions.create(model="m", messages=[]))
    assert seen[0]["max_tokens"] == 4096
    assert seen[0]["extra_body"] == {"reasoning": {"enabled": False}}


def test_a_callers_own_values_win():
    client, seen = _fake_client()
    ai_client._add_defaults(client, None, 4096)
    asyncio.run(client.chat.completions.create(model="m", messages=[], max_tokens=20, extra_body={"x": 1}))
    assert seen[0]["max_tokens"] == 20
    assert seen[0]["extra_body"] == {"x": 1}


def test_cap_reads_the_environment(monkeypatch):
    monkeypatch.setenv("AI_MAX_TOKENS", "3000")
    assert ai_client._default_max_tokens() == 3000
    monkeypatch.setenv("AI_MAX_TOKENS", "oops")
    assert ai_client._default_max_tokens() == 4096


def test_a_call_that_hangs_is_tried_again_once(monkeypatch):
    monkeypatch.setattr(ai_client, "_call_timeout", lambda: 0.02)
    monkeypatch.setattr(ai_client, "record_usage", lambda *a: None)
    calls = []

    async def create():
        calls.append(1)
        if len(calls) == 1:
            await asyncio.sleep(5)
        return "answer"

    assert asyncio.run(ai_client.throttled_create(lambda: create())) == "answer" and len(calls) == 2
