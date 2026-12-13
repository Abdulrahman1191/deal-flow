"""
D3 ("why we passed" CRM note, purpose unqual_reason) on a Reem organization key, behind
LLM_REEM_PURPOSES. Empty (the default) changes nothing: every call stays on DeepSeek. Listed, the
call goes to Reem's /v1/org/messages and comes back in the OpenAI shape the callers read; any Reem
failure falls back to DeepSeek without touching DeepSeek's breaker. No network: Reem is an
httpx.MockTransport, DeepSeek a fake client.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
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


def _reem_ok(reply, cost=0.0004, calls=1, steps=None):
    """A completed Reem run. Like Reem in json_schema mode, `json` is the reply's JSON value (null if it is not JSON);
    this mock does NOT check the schema itself, so the client-side check is what is exercised."""
    try:
        value = json.loads(reply)
    except ValueError:
        value = None

    def handler(_request):
        return httpx.Response(200, json={
            "object": "org.message", "id": "omsg_1", "status": "completed", "model": "gpt-5.5",
            "reply": reply, "json": value, "steps": steps or [],
            "usage": {"calls": calls, "input_tokens": 120, "output_tokens": 30, "cost_usd": cost, "cost_pending": False},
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
    assert body["response_format"] == {"type": "json_schema", "json_schema": claude_agent.UNQUAL_REASON_REEM_SCHEMA}
    assert body["instructions"].endswith("\n\n" + reem_llm.NO_WEB_INSTRUCTION)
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


# ---- dealflow-reem-switch-1213: label allow-list, no web_read, cost capture, empty-switch identity ----------------

LABELS = list(claude_agent.UNQUAL_REASON_OPTIONS)
LEADS = Path(__file__).resolve().parents[1] / "scripts" / "d3_leads_invented.json"


def test_reem_schema_is_built_from_the_allow_list_and_matches_the_side_by_side_script():
    schema = claude_agent.UNQUAL_REASON_REEM_SCHEMA["schema"]
    assert schema["properties"]["reasons"]["items"]["enum"] == LABELS
    assert (schema["properties"]["reasons"]["minItems"], schema["properties"]["reasons"]["maxItems"]) == (1, 3)
    assert schema["properties"]["detail"]["maxLength"] == 300
    assert schema["additionalProperties"] is False and schema["required"] == ["reasons", "detail"]
    spec = importlib.util.spec_from_file_location("d3_sidebyside", LEADS.parent / "d3_sidebyside.py")
    sbs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sbs)
    got = sbs.load_prompt(str(LEADS.parents[2]))
    assert got["REEM_SCHEMA"] == claude_agent.UNQUAL_REASON_REEM_SCHEMA
    assert got["NO_WEB_INSTRUCTION"] == reem_llm.NO_WEB_INSTRUCTION


@pytest.mark.parametrize("reply", [
    {"reasons": ["Competition"], "detail": "off-list label"},
    {"reasons": [LABELS[0], "Too early"], "detail": "one good, one off-list"},
    {"reasons": [], "detail": "no label"},
    {"reasons": LABELS[:4], "detail": "four labels"},
    {"reasons": LABELS[0], "detail": "a string, not a list"},
    {"reasons": [LABELS[0]], "detail": None},
    {"reasons": [LABELS[0].lower()], "detail": "label case changed"},
    ["not", "an", "object"],
])
def test_a_reem_reply_outside_the_allow_list_is_refused_and_deepseek_answers(env, monkeypatch, reply):
    monkeypatch.setattr(settings, "llm_reem_purposes", "unqual_reason")
    env.state["handler"] = _reem_ok(json.dumps(reply))
    out = _call()
    assert len(env.seen) == 1 and len(env.deepseek.calls) == 1
    assert out["detail_text"] == "from deepseek"
    assert out["reason_option_ids"] == [claude_agent.UNQUAL_REASON_OPTIONS[LABELS[0]]]
    assert [(r["model"], r["status"]) for r in env.rows] == [("reem:gpt-5.5", "reem_rejected"), ("deepseek-chat", "ok")]
    assert env.rows[0]["total_tokens"] == 150  # the refused run still cost tokens, so its row keeps them
    assert env.opened == []


def test_reem_schema_mismatch_falls_back_to_deepseek(env, monkeypatch):
    monkeypatch.setattr(settings, "llm_reem_purposes", "unqual_reason")
    env.state["handler"] = lambda _r: httpx.Response(200, json={
        "status": "completed", "reply": '{"reasons":["Competition"],"detail":"x"}', "json": {"reasons": ["Competition"], "detail": "x"},
        "schema_errors": ["$.reasons[0]: not one of [...]"], "error": {"code": "schema_mismatch", "message": "m"},
        "usage": {"calls": 1, "cost_usd": 0.0001},
    })
    assert _call()["detail_text"] == "from deepseek"
    assert [(r["model"], r["status"]) for r in env.rows] == [("reem", "reem_error"), ("deepseek-chat", "ok")]


def test_reem_json_value_is_used_when_the_reply_is_fenced(env, monkeypatch):
    monkeypatch.setattr(settings, "llm_reem_purposes", "unqual_reason")
    value = {"reasons": [LABELS[2], LABELS[3]], "detail": "fenced"}
    env.state["handler"] = lambda _r: httpx.Response(200, json={
        "status": "completed", "model": "gpt-5.5", "reply": "```json\n" + json.dumps(value) + "\n```", "json": value,
        "schema_errors": [], "error": None, "usage": {"calls": 1, "input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0001},
    })
    out = _call()
    assert env.deepseek.calls == []
    assert out == {"reason_option_ids": [claude_agent.UNQUAL_REASON_OPTIONS[LABELS[2]], claude_agent.UNQUAL_REASON_OPTIONS[LABELS[3]]], "detail_text": "fenced"}


def test_check_unqual_reply_accepts_every_allowed_label_and_one_to_three():
    for label in LABELS:
        claude_agent._check_unqual_reply(json.dumps({"reasons": [label], "detail": ""}))
    claude_agent._check_unqual_reply(json.dumps({"reasons": LABELS[:3], "detail": "three"}))
    with pytest.raises(ValueError):
        claude_agent._check_unqual_reply("not json")


@pytest.mark.parametrize("purposes", ["", " ", " , ", "assess", "unqual_reason_x"])
def test_empty_or_unrelated_switch_sends_deepseek_exactly_what_it_got_before(env, monkeypatch, purposes):
    monkeypatch.setattr(settings, "llm_reem_purposes", purposes)
    env.state["handler"] = _reem_ok("{}")
    _call()
    assert env.seen == []
    assert len(env.deepseek.calls) == 1
    # The kwargs upstream main 28747247 sends, frozen: no reem_* option and nothing else may reach DeepSeek.
    expected_user = claude_agent.UNQUAL_REASON_USER_TEMPLATE.format(
        company_name="Dune Harbor Logistics", bucket="no", summary="Invented lead for a test.", red_flags="no tech, pre-idea")
    assert env.deepseek.calls[0] == {
        "model": settings.deepseek_model, "max_tokens": 300, "temperature": 0.0,
        "messages": [
            {"role": "system", "content": claude_agent.UNQUAL_REASON_SYSTEM.format(labels=", ".join(LABELS))},
            {"role": "user", "content": expected_user},
        ],
        "response_format": {"type": "json_object"},
    }
    assert [r["status"] for r in env.rows] == ["ok"]


def test_a_fallback_sends_deepseek_the_same_kwargs_as_no_switch(env, monkeypatch):
    env.state["handler"] = lambda _r: httpx.Response(503, json={"error": {"code": "api_disabled"}})
    _call()
    baseline = env.deepseek.calls[-1]
    monkeypatch.setattr(settings, "llm_reem_purposes", "unqual_reason")
    _call()
    assert env.deepseek.calls[-1] == baseline


def test_instructions_forbid_web_read_and_one_call_logs_no_warning(env, monkeypatch, capsys):
    monkeypatch.setattr(settings, "llm_reem_purposes", "unqual_reason")
    env.state["handler"] = _reem_ok(json.dumps({"reasons": [LABELS[1]], "detail": "ok"}), calls=1)
    _call()
    body = json.loads(env.seen[0].content)
    assert "Do not use web_read" in body["instructions"]
    assert "web_read" not in json.dumps({k: v for k, v in body.items() if k != "instructions"})
    assert "WARNING" not in capsys.readouterr().out


@pytest.mark.parametrize("calls,steps,expect", [
    (2, [], ["2 model calls"]),
    (1, [{"type": "tool", "name": "web_read", "input": {"url": "https://example.invalid"}}], ["web_read"]),
    (3, [{"tool": "web_read"}], ["3 model calls", "web_read"]),
])
def test_more_than_one_call_or_a_web_read_logs_a_warning_but_keeps_a_valid_answer(env, monkeypatch, capsys, calls, steps, expect):
    monkeypatch.setattr(settings, "llm_reem_purposes", "unqual_reason")
    env.state["handler"] = _reem_ok(json.dumps({"reasons": [LABELS[1]], "detail": "from reem"}), calls=calls, steps=steps)
    assert _call()["detail_text"] == "from reem"
    warnings = [l for l in capsys.readouterr().out.splitlines() if "[reem_llm] WARNING purpose=unqual_reason" in l]
    assert len(warnings) == len(expect)
    for w, e in zip(warnings, expect):
        assert e in w


def test_reem_cost_is_logged_and_returned_with_no_new_row_field(env, monkeypatch, capsys):
    monkeypatch.setattr(settings, "llm_reem_purposes", "unqual_reason")
    env.state["handler"] = _reem_ok(json.dumps({"reasons": [LABELS[1]], "detail": "x"}), cost=0.00123)
    resp = reem_llm.chat_completion(
        reem_schema=claude_agent.UNQUAL_REASON_REEM_SCHEMA, no_web=True,
        messages=[{"role": "user", "content": "q"}],
    )
    assert resp.reem_cost_usd == 0.00123 and resp.reem_calls == 1 and resp.reem_web_read is False
    capsys.readouterr()
    _call()
    out = capsys.readouterr().out
    assert "[llm_usage] reem purpose=unqual_reason" in out and "cost_usd=0.00123" in out and "calls=1" in out
    # llm_usage.record's signature is unchanged (no cost column, no migration).
    assert set(env.rows[-1]) == {"purpose", "lead_id", "model", "status", "duration_ms", "prompt_tokens", "completion_tokens", "total_tokens"}


def test_the_20_invented_leads_run_through_the_app_route_on_a_mocked_reem(env, monkeypatch):
    monkeypatch.setattr(settings, "llm_reem_purposes", "unqual_reason")
    leads = json.loads(LEADS.read_text(encoding="utf-8"))
    assert len(leads) == 20

    def handler(request):
        body = json.loads(request.content)
        assert body["response_format"]["json_schema"] == claude_agent.UNQUAL_REASON_REEM_SCHEMA
        n = len(env.seen)
        value = {"reasons": [LABELS[n % len(LABELS)]], "detail": f"mock note {n}"}
        return _reem_ok(json.dumps(value))(request)

    env.state["handler"] = handler
    allowed = set(claude_agent.UNQUAL_REASON_OPTIONS.values())
    for lead in leads:
        out = claude_agent.generate_unqualification_reason(
            lead["company_name"], lead["bucket"], summary=lead["summary"], red_flags=lead["red_flags"], lead_id=None)
        assert len(out["reason_option_ids"]) == 1 and set(out["reason_option_ids"]) <= allowed
        assert out["detail_text"].startswith("mock note")
    assert len(env.seen) == 20 and env.deepseek.calls == []
    assert [r["status"] for r in env.rows] == ["ok"] * 20
