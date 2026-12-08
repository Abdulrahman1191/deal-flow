"""
D3 ("why we passed" CRM note, purpose unqual_reason) on a Reem organization key, behind
LLM_REEM_PURPOSES. Empty (the default) changes nothing: every call stays on DeepSeek. Listed, the
call goes to Reem's /v1/org/messages and comes back in the OpenAI shape the callers read; any Reem
failure falls back to DeepSeek without touching DeepSeek's breaker. No network: Reem is an
httpx.MockTransport, DeepSeek a fake client.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from app.config import settings
from app.services import claude_agent, llm_breaker, llm_usage, reem_llm

ORG_KEY = "rk_org_AbCdEfGhIj_" + "x" * 43


class _FakeDeepSeek:
    def __init__(self, content):
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
        self._content = content

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self._content))],
            usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7, total_tokens=18),
        )


@pytest.fixture
def env(monkeypatch):
    rows, seen = [], []
    deepseek = _FakeDeepSeek(json.dumps({"reasons": [list(claude_agent.UNQUAL_REASON_OPTIONS)[0]], "detail": "from deepseek"}))
    monkeypatch.setattr(claude_agent, "_get_client", lambda: deepseek)
    monkeypatch.setattr(llm_breaker, "check", lambda: None)
    opened = []
    monkeypatch.setattr(llm_breaker, "open_breaker", lambda reason: opened.append(reason))
    monkeypatch.setattr(llm_usage, "record", lambda **kw: rows.append(kw))
    monkeypatch.setattr(settings, "reem_api_key", ORG_KEY)
    monkeypatch.setattr(settings, "reem_api_base", "https://reem.test")
    monkeypatch.setattr(settings, "llm_reem_purposes", "")

    state = {"handler": None}
    real_client = httpx.Client

    def factory(*args, **kwargs):
        def handle(request):
            seen.append(request)
            return state["handler"](request)
        return real_client(transport=httpx.MockTransport(handle))

    monkeypatch.setattr(reem_llm.httpx, "Client", factory)
    return SimpleNamespace(rows=rows, seen=seen, deepseek=deepseek, state=state, opened=opened)


def _reem_ok(reply, cost=0.0004):
    def handler(_request):
        return httpx.Response(200, json={
            "object": "org.message", "id": "omsg_1", "status": "completed", "model": "gpt-5.5",
            "reply": reply, "usage": {"input_tokens": 120, "output_tokens": 30, "cost_usd": cost},
        })
    return handler


def _call():
    return claude_agent.generate_unqualification_reason(
        "Dune Harbor Logistics", "no", summary="Invented lead for a test.", red_flags=["no tech", "pre-idea"],
    )


def test_empty_setting_keeps_every_call_on_deepseek(env):
    env.state["handler"] = _reem_ok("{}")
    out = _call()
    assert env.seen == []
    assert len(env.deepseek.calls) == 1
    assert out["detail_text"] == "from deepseek"
    assert [r["status"] for r in env.rows] == ["ok"]


def test_listed_purpose_goes_to_reem_with_the_same_prompt(env, monkeypatch):
    monkeypatch.setattr(settings, "llm_reem_purposes", "linkedin_pick, unqual_reason")
    label = list(claude_agent.UNQUAL_REASON_OPTIONS)[1]
    env.state["handler"] = _reem_ok(json.dumps({"reasons": [label], "detail": "from reem"}))
    out = _call()
    assert env.deepseek.calls == []
    assert len(env.seen) == 1
    req = env.seen[0]
    assert str(req.url) == "https://reem.test/v1/org/messages"
    assert req.headers["authorization"] == f"Bearer {ORG_KEY}"
    body = json.loads(req.content)
    assert body["response_format"] == "json_object"
    assert body["temperature"] == 0.0
    assert "max_tokens" not in body and "model" not in body
    assert "Dune Harbor Logistics" in body["input"] and "no tech, pre-idea" in body["input"]
    assert label in body["instructions"]
    assert out == {"reason_option_ids": [claude_agent.UNQUAL_REASON_OPTIONS[label]], "detail_text": "from reem"}
    assert env.rows == [{
        "purpose": "unqual_reason", "lead_id": None, "model": "reem:gpt-5.5", "status": "ok",
        "duration_ms": env.rows[0]["duration_ms"], "prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150,
    }]


@pytest.mark.parametrize("handler", [
    lambda _r: httpx.Response(401, json={"error": {"code": "invalid_key"}}),
    lambda _r: httpx.Response(429, json={"error": {"code": "spend_limit_reached"}}),
    lambda _r: httpx.Response(503, json={"error": {"code": "api_disabled"}}),
    lambda _r: httpx.Response(200, json={"status": "failed", "error": {"code": "invalid_json"}, "reply": "x"}),
    lambda _r: httpx.Response(200, json={"status": "completed", "reply": ""}),
    lambda _r: httpx.Response(502, text="<html>bad gateway</html>"),
])
def test_any_reem_failure_falls_back_to_deepseek_and_leaves_its_breaker_alone(env, monkeypatch, handler):
    monkeypatch.setattr(settings, "llm_reem_purposes", "unqual_reason")
    env.state["handler"] = handler
    out = _call()
    assert len(env.seen) == 1 and len(env.deepseek.calls) == 1
    assert out["detail_text"] == "from deepseek"
    assert [(r["model"], r["status"]) for r in env.rows] == [("reem", "reem_error"), ("deepseek-chat", "ok")]
    assert env.opened == []


def test_network_error_and_a_personal_key_fall_back_too(env, monkeypatch):
    monkeypatch.setattr(settings, "llm_reem_purposes", "unqual_reason")

    def boom(_r):
        raise httpx.ConnectError("down")

    env.state["handler"] = boom
    assert _call()["detail_text"] == "from deepseek"
    monkeypatch.setattr(settings, "reem_api_key", "rk_live_AbCdEfGhIj_" + "x" * 43)
    env.state["handler"] = _reem_ok("{}")
    n = len(env.seen)
    assert _call()["detail_text"] == "from deepseek"
    assert len(env.seen) == n  # a personal key is never sent
    assert [r["status"] for r in env.rows] == ["reem_error", "ok", "reem_error", "ok"]


def test_other_purposes_stay_on_deepseek_when_one_is_listed(env, monkeypatch):
    monkeypatch.setattr(settings, "llm_reem_purposes", "unqual_reason")
    assert reem_llm.routes_to_reem("unqual_reason")
    for p in ("assess", "verify_deck", "draft_regen", "linkedin_pick", "briefing", "unqual_reason_x", ""):
        assert not reem_llm.routes_to_reem(p)


def test_body_mapping_keeps_history_and_every_system_message_whole():
    long_system = "S" * 20000
    body = reem_llm.build_body({
        "model": "deepseek-chat", "max_tokens": 50, "temperature": 0.2,
        "messages": [
            {"role": "system", "content": long_system},
            {"role": "system", "content": "second"},
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": [{"type": "text", "text": "q2"}]},
        ],
    })
    assert body == {
        "input": "q2",
        "messages": [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}],
        "instructions": long_system + "\n\nsecond",
        "temperature": 0.2,
    }
    with pytest.raises(reem_llm.ReemLLMError):
        reem_llm.build_body({"messages": [{"role": "system", "content": "s"}]})
