"""
Who may assert X-Auth-Email (app/services/auth.py caller_gate, wired in app/main.py).

Before this, deal-flow trusted X-Auth-Email from anything on the raed_platform
network (17 containers on 2026-10-02, incl. analyst prototypes), so any of them
could act as any partner, /approve and /send included. Reem now reads deal-flow
directly with a service token restricted to four routes; the platform proxy's
own secret header closes the forged-header path for everyone else.
"""
from __future__ import annotations
import uuid

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.config import settings
from app.main import app
from app.services import auth

TOKEN = "t" * 64
PROXY = "p" * 64
LEAD = str(uuid.uuid4())


@pytest.fixture(autouse=True)
def _secrets(monkeypatch):
    monkeypatch.setattr(settings, "dealflow_service_token", TOKEN)
    monkeypatch.setattr(settings, "raed_proxy_secret", "")


def _req(method, path, headers=None):
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "method": method, "path": path, "headers": raw, "query_string": b""})


def _svc(email="analyst@raed.vc", token=TOKEN):
    return {"X-Service-Token": token, "X-Auth-Email": email}


# --- service token: allowlist -----------------------------------------------------

@pytest.mark.parametrize("method,path", [
    ("GET", "/api/v1/leads"),
    ("GET", f"/api/v1/leads/{LEAD}"),
    ("GET", f"/api/v1/assessments/{LEAD}"),
    ("POST", f"/api/v1/assessments/{LEAD}/rate"),
])
def test_service_token_allows_exactly_the_four_reem_routes(method, path):
    assert auth.caller_gate(_req(method, path, _svc())) is None


@pytest.mark.parametrize("method,path", [
    ("POST", f"/api/v1/assessments/{LEAD}/approve"),
    ("POST", f"/api/v1/assessments/{LEAD}/send"),
    ("POST", f"/api/v1/assessments/{LEAD}/mark-sent"),
    ("POST", f"/api/v1/assessments/{LEAD}/override"),
    ("POST", f"/api/v1/assessments/{LEAD}/reassess"),
    ("POST", "/api/v1/leads/bulk-archive"),
    ("POST", f"/api/v1/leads/{LEAD}/archive-no-reply"),
    ("GET", "/api/v1/leads/export"),
    ("GET", "/api/v1/leads/orphans"),
    ("GET", "/api/v1/leads/failed-summary"),
    ("GET", "/api/v1/leads/archive/list"),
    ("GET", f"/api/v1/leads/{LEAD}/events"),
    ("GET", "/api/v1/assessments/send-queue"),
    ("GET", "/api/v1/leads/"),               # trailing slash is not the allowlisted path
    ("DELETE", f"/api/v1/leads/{LEAD}"),
    ("POST", "/api/v1/leads"),
])
def test_service_token_is_refused_everywhere_else(method, path):
    assert auth.caller_gate(_req(method, path, _svc()))[0] == 403


def test_wrong_or_empty_service_token_is_401():
    assert auth.caller_gate(_req("GET", "/api/v1/leads", _svc(token="nope")))[0] == 401
    assert auth.caller_gate(_req("GET", "/api/v1/leads", _svc(token="")))[0] == 401


def test_service_token_is_refused_when_none_is_configured(monkeypatch):
    monkeypatch.setattr(settings, "dealflow_service_token", "")
    assert auth.caller_gate(_req("GET", "/api/v1/leads", _svc(token="")))[0] == 401


@pytest.mark.parametrize("email", ["", "someone@gmail.com", "@raed.vc", "x@raed.vc.evil.com"])
def test_service_calls_must_act_as_a_raed_user(email):
    assert auth.caller_gate(_req("GET", "/api/v1/leads", _svc(email=email)))[0] == 403


def test_reem_qa_seat_is_allowed():
    assert auth.caller_gate(_req("GET", "/api/v1/leads", _svc(email="reem-qa@raed.vc"))) is None


# --- proxy secret (part b) --------------------------------------------------------

def test_without_a_proxy_secret_configured_behaviour_is_unchanged():
    assert auth.caller_gate(_req("POST", f"/api/v1/assessments/{LEAD}/send", {"X-Auth-Email": "p@raed.vc"})) is None


def test_with_a_proxy_secret_a_forged_direct_header_is_refused(monkeypatch):
    monkeypatch.setattr(settings, "raed_proxy_secret", PROXY)
    forged = _req("POST", f"/api/v1/assessments/{LEAD}/send", {"X-Auth-Email": "partner@raed.vc"})
    assert auth.caller_gate(forged)[0] == 401
    wrong = _req("GET", "/api/v1/leads", {"X-Auth-Email": "partner@raed.vc", "X-Raed-Proxy": "guess"})
    assert auth.caller_gate(wrong)[0] == 401


def test_with_a_proxy_secret_proxied_users_and_reem_still_get_in(monkeypatch):
    monkeypatch.setattr(settings, "raed_proxy_secret", PROXY)
    proxied = _req("POST", f"/api/v1/assessments/{LEAD}/send", {"X-Auth-Email": "p@raed.vc", "X-Raed-Proxy": PROXY})
    assert auth.caller_gate(proxied) is None
    assert auth.caller_gate(_req("GET", "/api/v1/leads", _svc())) is None


def test_requests_without_an_identity_are_untouched(monkeypatch):
    """Copper's webhook and health checks assert no identity; they're unaffected."""
    monkeypatch.setattr(settings, "raed_proxy_secret", PROXY)
    assert auth.caller_gate(_req("POST", "/api/v1/leads/ingest", {"X-Copper-Webhook-Token": "x"})) is None
    assert auth.caller_gate(_req("GET", "/api/v1/health")) is None


# --- wired into the app -----------------------------------------------------------

client = TestClient(app, raise_server_exceptions=False)


def test_app_rejects_service_token_on_send_before_any_route_runs():
    r = client.post(f"/api/v1/assessments/{LEAD}/send", headers=_svc())
    assert r.status_code == 403
    assert "not allowed" in r.json()["detail"]
    assert r.headers["X-Content-Type-Options"] == "nosniff"  # security headers still applied


def test_app_rejects_forged_header_when_proxy_secret_set(monkeypatch):
    monkeypatch.setattr(settings, "raed_proxy_secret", PROXY)
    r = client.get("/api/v1/leads", headers={"X-Auth-Email": "partner@raed.vc"})
    assert r.status_code == 401
    assert "platform proxy" in r.json()["detail"]


def test_app_lets_an_allowlisted_service_call_through_to_the_route():
    from app.services.auth import get_current_user
    from app.database import get_db

    seen = {}

    async def _user():
        seen["route_reached"] = True
        raise RuntimeError("stop here: the gate let us through")

    async def _db():
        yield None

    app.dependency_overrides[get_current_user] = _user
    app.dependency_overrides[get_db] = _db
    try:
        r = client.get(f"/api/v1/leads/{LEAD}", headers=_svc())
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)
    assert seen.get("route_reached") is True
    assert r.status_code not in (401, 403)


# --- bound per-caller tokens (DEALFLOW_BOUND_TOKENS) ------------------------------
# A bound token carries its own identity server-side: the caller cannot pick whom it
# acts as, and one caller can be revoked without touching Reem's shared token.

import hashlib

AGENT = "a" * 48
AGENT_EMAIL = "agent-owner@raed.vc"


def _bound(monkeypatch, entries):
    monkeypatch.setattr(settings, "dealflow_bound_tokens", entries)


def _sha(tok):
    return hashlib.sha256(tok.encode()).hexdigest()


def _hdr(req, name):
    return dict((k.decode(), v.decode()) for k, v in req.scope["headers"]).get(name)


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/v1/leads"),
    ("GET", f"/api/v1/leads/{LEAD}"),
    ("GET", f"/api/v1/assessments/{LEAD}"),
    ("POST", f"/api/v1/assessments/{LEAD}/rate"),
])
def test_bound_token_acts_as_its_bound_user_whatever_email_it_sends(monkeypatch, method, path):
    _bound(monkeypatch, f"agent:{_sha(AGENT)}:{AGENT_EMAIL}")
    req = _req(method, path, {"X-Service-Token": AGENT, "X-Auth-Email": "partner@raed.vc",
                              "X-Auth-Name": "Partner", "X-Auth-Slack-Id": "U123"})
    assert auth.caller_gate(req) is None
    assert _hdr(req, "x-auth-email") == AGENT_EMAIL
    assert _hdr(req, "x-auth-name") is None and _hdr(req, "x-auth-slack-id") is None
    assert req.headers.get("X-Auth-Email") == AGENT_EMAIL


def test_bound_token_without_any_email_header_still_gets_its_identity(monkeypatch):
    _bound(monkeypatch, f"agent:{_sha(AGENT)}:{AGENT_EMAIL}")
    req = _req("GET", "/api/v1/leads", {"X-Service-Token": AGENT})
    assert auth.caller_gate(req) is None
    assert _hdr(req, "x-auth-email") == AGENT_EMAIL


@pytest.mark.parametrize("method,path", [
    ("POST", f"/api/v1/assessments/{LEAD}/send"),
    ("POST", f"/api/v1/assessments/{LEAD}/approve"),
    ("DELETE", f"/api/v1/leads/{LEAD}"),
    ("GET", "/api/v1/leads/export"),
])
def test_bound_token_has_the_same_route_allowlist(monkeypatch, method, path):
    _bound(monkeypatch, f"agent:{_sha(AGENT)}:{AGENT_EMAIL}")
    assert auth.caller_gate(_req(method, path, {"X-Service-Token": AGENT}))[0] == 403


def test_revoked_or_unknown_bound_token_is_401(monkeypatch):
    _bound(monkeypatch, f"other:{_sha('b' * 48)}:{AGENT_EMAIL}")
    assert auth.caller_gate(_req("GET", "/api/v1/leads", {"X-Service-Token": AGENT}))[0] == 401
    _bound(monkeypatch, "")
    assert auth.caller_gate(_req("GET", "/api/v1/leads", {"X-Service-Token": AGENT}))[0] == 401


def test_the_stored_digest_is_not_itself_a_token(monkeypatch):
    _bound(monkeypatch, f"agent:{_sha(AGENT)}:{AGENT_EMAIL}")
    assert auth.caller_gate(_req("GET", "/api/v1/leads", {"X-Service-Token": _sha(AGENT)}))[0] == 401


@pytest.mark.parametrize("entry", [
    f"agent:{_sha(AGENT)}:someone@gmail.com",
    f"agent:{_sha(AGENT)}:@raed.vc",
    f"agent:{_sha(AGENT)}:x@raed.vc.evil.com",
    f"agent:{_sha(AGENT)}:a@b@raed.vc",
    f"agent:{_sha(AGENT)[:-1]}:{AGENT_EMAIL}",
    f"agent:{_sha(AGENT)}",
    f"bad label:{_sha(AGENT)}:{AGENT_EMAIL}",
])
def test_malformed_entries_are_ignored_not_widened(monkeypatch, entry):
    _bound(monkeypatch, entry)
    assert auth.caller_gate(_req("GET", "/api/v1/leads", {"X-Service-Token": AGENT}))[0] == 401


def test_one_bad_entry_does_not_disable_the_good_one(monkeypatch):
    _bound(monkeypatch, f"junk ; agent:{_sha(AGENT)}:{AGENT_EMAIL.upper()} ;")
    req = _req("GET", "/api/v1/leads", {"X-Service-Token": AGENT})
    assert auth.caller_gate(req) is None
    assert _hdr(req, "x-auth-email") == AGENT_EMAIL


def test_reems_shared_token_is_unchanged_by_bound_tokens(monkeypatch):
    _bound(monkeypatch, f"agent:{_sha(AGENT)}:{AGENT_EMAIL}")
    req = _req("GET", "/api/v1/leads", _svc(email="analyst@raed.vc"))
    assert auth.caller_gate(req) is None
    assert _hdr(req, "x-auth-email") == "analyst@raed.vc"
    assert auth.caller_gate(_req("GET", "/api/v1/leads", _svc(email="someone@gmail.com")))[0] == 403


def test_app_pins_the_bound_identity_before_routes_run(monkeypatch):
    """End to end through the middleware: the route sees the bound email, not the forged one."""
    _bound(monkeypatch, f"agent:{_sha(AGENT)}:{AGENT_EMAIL}")
    seen = {}
    from app.services import auth as auth_mod

    def fake_extract(request):
        seen["email"] = request.headers.get("X-Auth-Email")
        return None   # -> 401 from get_current_user, no DB needed

    monkeypatch.setattr(auth_mod, "_extract_email", fake_extract)
    r = client.get("/api/v1/leads", headers={"X-Service-Token": AGENT, "X-Auth-Email": "partner@raed.vc"})
    assert seen.get("email") == AGENT_EMAIL
    assert r.status_code == 401


# --- public edge (X-Dealflow-Edge, set by the platform proxy on the public service routes) ---

@pytest.mark.parametrize("value", ["public", "", "anything"])
def test_shared_token_is_refused_from_the_public_edge(value):
    r = _req("GET", "/api/v1/leads", {**_svc(), "X-Dealflow-Edge": value})
    assert auth.caller_gate(r)[0] == 401


def test_shared_token_still_works_on_the_internal_path():
    assert auth.caller_gate(_req("GET", "/api/v1/leads", _svc())) is None


def test_bound_token_works_from_the_public_edge(monkeypatch):
    _bound(monkeypatch, f"agent:{_sha(AGENT)}:{AGENT_EMAIL}")
    req = _req("POST", f"/api/v1/assessments/{LEAD}/rate",
               {"X-Service-Token": AGENT, "X-Dealflow-Edge": "public", "X-Auth-Email": "partner@raed.vc"})
    assert auth.caller_gate(req) is None
    assert _hdr(req, "x-auth-email") == AGENT_EMAIL


def test_app_refuses_shared_token_from_the_edge_before_any_route_runs():
    r = client.get("/api/v1/leads", headers={**_svc(), "X-Dealflow-Edge": "public"})
    assert r.status_code == 401
    assert "public edge" in r.json()["detail"]
