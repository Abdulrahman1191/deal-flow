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
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Optional

import httpx

from app.config import settings

REEM_TIMEOUT_SECONDS = 60.0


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


def build_body(kwargs: dict) -> dict:
    messages = kwargs.get("messages") or []
    system = [_text(m.get("content")) for m in messages if m.get("role") == "system"]
    turns = [m for m in messages if m.get("role") in ("user", "assistant")]
    if not turns or turns[-1].get("role") != "user":
        raise ReemLLMError("the last message must be a user message")
    body: dict[str, Any] = {"input": _text(turns[-1].get("content"))}
    history = [{"role": m["role"], "content": _text(m.get("content"))} for m in turns[:-1]]
    if history:
        body["messages"] = history
    if system:
        body["instructions"] = "\n\n".join(system)
    if "temperature" in kwargs and kwargs["temperature"] is not None:
        body["temperature"] = kwargs["temperature"]
    rf = kwargs.get("response_format")
    if isinstance(rf, dict) and rf.get("type") == "json_object":
        body["response_format"] = "json_object"
    elif isinstance(rf, dict) and rf.get("type") == "json_schema":
        body["response_format"] = rf
    return body


def chat_completion(*, client: Optional[httpx.Client] = None, **kwargs) -> SimpleNamespace:
    key = settings.reem_api_key
    if not key.startswith("rk_org_"):
        raise ReemLLMError("REEM_API_KEY is not an organization key (rk_org_...)")
    body = build_body(kwargs)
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
    u = data.get("usage") or {}
    pt, ct = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
    return SimpleNamespace(
        id=data.get("id"),
        model="reem:" + str(data.get("model") or "org"),
        choices=[SimpleNamespace(index=0, finish_reason="stop", message=SimpleNamespace(role="assistant", content=reply))],
        usage=SimpleNamespace(prompt_tokens=pt, completion_tokens=ct, total_tokens=pt + ct),
        reem_cost_usd=u.get("cost_usd"),
    )
