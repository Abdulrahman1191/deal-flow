"""
Reem organization key as a second LLM route for chosen `purpose`s (D3 first).

`claude_agent._chat_completion` sends a call here only when its `purpose` is listed in
settings.llm_reem_purposes (env LLM_REEM_PURPOSES, comma separated). Empty, the default, means
every call goes to DeepSeek exactly as before. Switching back is emptying the setting.

The call goes to Reem's POST /v1/org/messages with the organization's key (env REEM_API_KEY, an
rk_org_ key made by Raed's admin under Admin > Developer keys). That key reaches no person's chat,
mail or memory, and its cost is charged to the organization's balance.

What this returns has the shape callers read from the OpenAI SDK today:
`response.choices[0].message.content` and `response.usage.prompt_tokens / completion_tokens /
total_tokens`, so no caller changes.

Mapping from the OpenAI-style kwargs:
  - every system message -> `instructions` (joined by a blank line, whole)
  - the last user message -> `input`; earlier user/assistant turns -> `messages`
  - response_format {"type": "json_object"} -> "json_object"; temperature passed as given
    (Reem's current model accepts and ignores it)
  - max_tokens is not sent: Reem has no output cap to set, and nothing is cut.

Per-call options from `_chat_completion` (never sent to DeepSeek):
  - reem_schema {name, schema}: sent as response_format {type: json_schema, json_schema: ...}; Reem checks the reply
    against it server-side (error schema_mismatch -> ReemLLMError -> DeepSeek fallback), and the reply is then the
    schema-checked JSON value Reem returns in `json`.
  - no_web: one line is added to `instructions` telling the model not to use web_read (Reem always offers it to org
    keys; there is no per-request off switch). `usage.calls` above 1 or a web_read step in the run is then an anomaly,
    and `observe()` logs a warning for it.
  - The cost Reem reports (usage.cost_usd, from the organization ledger) is returned as reem_cost_usd and logged by
    `observe()` on the same `[llm_usage]` log line family llm_usage.py writes; llm_usage has no cost column and this
    route adds none.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Optional

import httpx

from app.config import settings

REEM_TIMEOUT_SECONDS = 60.0

NO_WEB_INSTRUCTION = (
    "Do not use web_read or any other tool. Everything you need is in this message; answer from it alone, "
    "in one reply."
)


class ReemLLMError(Exception):
    """Reem answered with an error or something this route cannot use."""

    def __init__(self, message: str, status: Optional[int] = None, code: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.code = code


def reem_purposes() -> set[str]:
    raw = settings.llm_reem_purposes or ""
    return {p.strip() for p in raw.split(",") if p.strip()}


def routes_to_reem(purpose: str) -> bool:
    return purpose in reem_purposes()


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return "" if content is None else str(content)


def build_body(kwargs: dict, *, reem_schema: Optional[dict] = None, no_web: bool = False) -> dict:
    messages = kwargs.get("messages") or []
    system = [_text(m.get("content")) for m in messages if m.get("role") == "system"]
    turns = [m for m in messages if m.get("role") in ("user", "assistant")]
    if not turns or turns[-1].get("role") != "user":
        raise ReemLLMError("the last message must be a user message")
    body: dict[str, Any] = {"input": _text(turns[-1].get("content"))}
    history = [{"role": m["role"], "content": _text(m.get("content"))} for m in turns[:-1]]
    if history:
        body["messages"] = history
    if no_web:
        system = system + [NO_WEB_INSTRUCTION]
    if system:
        body["instructions"] = "\n\n".join(system)
    if "temperature" in kwargs and kwargs["temperature"] is not None:
        body["temperature"] = kwargs["temperature"]
    rf = kwargs.get("response_format")
    if isinstance(rf, dict) and rf.get("type") == "json_object":
        body["response_format"] = "json_object"
    elif isinstance(rf, dict) and rf.get("type") == "json_schema":
        body["response_format"] = rf
    if reem_schema is not None:
        body["response_format"] = {"type": "json_schema", "json_schema": reem_schema}
    return body


def _used_web_read(steps: Any) -> bool:
    try:
        return "web_read" in json.dumps(steps or [])
    except (TypeError, ValueError):
        return False


def observe(purpose: str, response: Any) -> list[str]:
    """Log what one Reem run cost and flag the anomalies. Returns the warnings (empty when the run looked right).

    Never raises: it reads attributes chat_completion() set, with defaults."""
    calls = getattr(response, "reem_calls", None)
    cost = getattr(response, "reem_cost_usd", None)
    pending = getattr(response, "reem_cost_pending", False)
    web = getattr(response, "reem_web_read", False)
    print(
        f"[llm_usage] reem purpose={purpose} id={getattr(response, 'id', None)} model={getattr(response, 'model', None)} "
        f"calls={calls} cost_usd={cost} cost_pending={bool(pending)}"
    )
    warnings = []
    if isinstance(calls, int) and calls > 1:
        warnings.append(f"run made {calls} model calls (expected 1)")
    if web:
        warnings.append("run used web_read although it was told not to")
    for w in warnings:
        print(f"[reem_llm] WARNING purpose={purpose} id={getattr(response, 'id', None)}: {w}")
    return warnings


def chat_completion(
    *, client: Optional[httpx.Client] = None, reem_schema: Optional[dict] = None, no_web: bool = False, **kwargs
) -> SimpleNamespace:
    key = settings.reem_api_key
    if not key.startswith("rk_org_"):
        raise ReemLLMError("REEM_API_KEY is not an organization key (rk_org_...)")
    body = build_body(kwargs, reem_schema=reem_schema, no_web=no_web)
    url = settings.reem_api_base.rstrip("/") + "/v1/org/messages"
    headers = {"authorization": f"Bearer {key}", "content-type": "application/json"}
    own = client is None
    c = client or httpx.Client(timeout=REEM_TIMEOUT_SECONDS)
    try:
        res = c.post(url, headers=headers, content=json.dumps(body))
    except httpx.HTTPError as exc:
        raise ReemLLMError(f"network error: {type(exc).__name__}") from exc
    finally:
        if own:
            c.close()
    try:
        data = res.json()
    except ValueError:
        raise ReemLLMError(f"http {res.status_code}: not JSON", status=res.status_code)
    if res.status_code != 200:
        err = data.get("error") or {}
        raise ReemLLMError(f"http {res.status_code}: {err.get('code', 'error')}", status=res.status_code, code=err.get("code"))
    if data.get("status") not in (None, "completed") or data.get("error"):
        err = data.get("error") or {}
        raise ReemLLMError(f"run {data.get('status')}: {err.get('code', 'error')}", status=200, code=err.get("code"))
    reply = data.get("reply")
    if not isinstance(reply, str) or not reply:
        raise ReemLLMError("empty reply", status=200)
    if reem_schema is not None:
        # Reem checked the reply against the schema and returns the value it read (fences removed) in `json`.
        if data.get("json") is None or data.get("schema_errors"):
            raise ReemLLMError("reply does not match the schema", status=200, code="schema_mismatch")
        reply = json.dumps(data["json"], ensure_ascii=False)
    u = data.get("usage") or {}
    calls = u.get("calls")
    pt, ct = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
    return SimpleNamespace(
        id=data.get("id"),
        model="reem:" + str(data.get("model") or "org"),
        choices=[SimpleNamespace(index=0, finish_reason="stop", message=SimpleNamespace(role="assistant", content=reply))],
        usage=SimpleNamespace(prompt_tokens=pt, completion_tokens=ct, total_tokens=pt + ct),
        reem_cost_usd=u.get("cost_usd"),
        reem_cost_pending=bool(u.get("cost_pending")),
        reem_calls=int(calls) if isinstance(calls, (int, float)) else None,
        reem_web_read=_used_web_read(data.get("steps")),
    )
