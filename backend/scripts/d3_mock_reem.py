"""Offline run of d3_sidebyside.py against a MOCKED Reem and a MOCKED DeepSeek: no socket is opened, no key is real.

    nonet python3 -I backend/scripts/d3_mock_reem.py . backend/scripts/d3_leads_invented.json <out dir>

It loads d3_sidebyside.py from beside this file, replaces its one HTTP function (`post`) with an in-process router,
and runs its main() unchanged, so the request bodies, the post-processing and SUMMARY.md are exactly the real
script's. What the mocks answer is fixed and invented (a keyword map from red flags to labels), so the numbers
measure the harness and the hardening, not any model. Every result row carries "mock": true.

Faults injected on purpose, so the summary shows each check catching them:
  - L05: the Reem mock answers a label outside the allow-list -> schema_mismatch (as Reem's own check reports it),
    the app would fall back to DeepSeek. The DeepSeek mock answers the same off-list label: its post-processing
    drops it, as the live program does today.
  - L09: the Reem run reports usage.calls = 2 and a web_read step -> counted under "calls>1" and "web_read".
The mock also refuses (400) a Reem request without the json_schema response_format or without the no-web line, so
a regression in the request shape shows up as errors on every lead.
"""
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

KEYWORDS = [
    ("employed full-time", "Dedication and focus"), ("paying customers", "Lack of traction"), ("stage", "Out of our stage"),
    ("mena", "Out of our region"), ("region", "Out of our region"), ("unlicensed", "Regulations and Legislation"),
    ("regulat", "Regulations and Legislation"), ("prohibited", "Regulations and Legislation"),
    ("venture scale", "Market size"), ("addressable market", "Market size"), ("exit", "Exit potential"),
    ("flat growth", "Lack of traction"), ("revenue decline", "Lack of traction"), ("cap table", "Ownership structure"),
    ("unit economics", "Business Model"), ("services revenue", "Business Model"), ("gross margin", "Business Model"),
    ("churn", "Business Model"), ("cac", "Business Model"), ("hit-driven", "Business Model"),
    ("capital", "Out of our stage"), ("portfolio company", "Conflict of interest"), ("ip not owned", "Technology and IP"),
    ("outsourced technology", "Technology and IP"), ("founder", "Founder(s)"), ("leadership", "Founder(s)"),
    ("crowded market", "Market size"), ("placeholder", "Other"),
]
NO_WEB_MARK = "Do not use web_read"


def labels_for(user_text, options):
    t = user_text.lower()
    out = []
    for kw, label in KEYWORDS:
        if kw in t and label in options and label not in out:
            out.append(label)
    return (out or ["Other"])[:3]


def lead_id_of(user_text, leads):
    for lead in leads:
        if f"Company: {lead['company_name']}\n" in user_text:
            return lead["id"]
    return None


def make_router(options, leads):
    def post(url, headers, body, timeout=120):
        if url.endswith("/chat/completions"):
            user = body["messages"][-1]["content"]
            lid = lead_id_of(user, leads)
            labels = ["Competition"] if lid == "L05" else labels_for(user, options)
            reply = {"reasons": labels, "detail": f"Mock DeepSeek note for {lid}: passed on {', '.join(labels).lower()}."}
            return 200, {"choices": [{"message": {"content": json.dumps(reply)}}],
                         "usage": {"prompt_tokens": 400, "completion_tokens": 40}}, 5
        if url.endswith("/v1/org/messages"):
            rf = body.get("response_format")
            if not (isinstance(rf, dict) and rf.get("type") == "json_schema" and rf["json_schema"]["name"] == "unqual_reason"):
                return 400, {"error": {"code": "invalid_request", "message": "mock: json_schema response_format missing"}}, 1
            if NO_WEB_MARK not in body.get("instructions", ""):
                return 400, {"error": {"code": "invalid_request", "message": "mock: no-web line missing"}}, 1
            enum = rf["json_schema"]["schema"]["properties"]["reasons"]["items"]["enum"]
            lid = lead_id_of(body["input"], leads)
            labels = ["Competition"] if lid == "L05" else labels_for(body["input"], options)
            value = {"reasons": labels, "detail": f"Mock Reem note for {lid}: passed on {', '.join(labels).lower()}."}
            errs = [f"$.reasons[{i}]: not one of the allowed labels" for i, l in enumerate(labels) if l not in enum]
            calls = 2 if lid == "L09" else 1
            steps = [{"type": "tool", "name": "web_read", "url": "https://example.invalid/"}] if lid == "L09" else []
            return 200, {
                "object": "org.message", "id": f"omsg_mock_{lid}", "status": "completed", "model": "mock",
                "reply": json.dumps(value), "steps": steps, "json": value, "schema_errors": errs,
                "error": {"code": "schema_mismatch", "message": "mock schema check"} if errs else None,
                "usage": {"calls": calls, "input_tokens": 420, "output_tokens": 45, "cost_usd": 0.0002 * calls,
                          "cost_pending": False, "tainted": False},
            }, 7
        raise AssertionError(f"mock: unexpected url {url}")
    return post


def main():
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    clone, leads_path, out = sys.argv[1:]
    spec = importlib.util.spec_from_file_location("d3_sidebyside", os.path.join(HERE, "d3_sidebyside.py"))
    sbs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sbs)
    options = sbs.load_prompt(clone)["UNQUAL_REASON_OPTIONS"]
    leads = json.load(open(leads_path, encoding="utf-8"))
    sbs.post = make_router(options, leads)
    # Placeholders only: the legs check a key is set and has the org prefix; nothing leaves this process.
    os.environ["DEEPSEEK_API_KEY"] = "mock-not-a-key"
    os.environ["REEM_API_KEY"] = "rk_org_MOCK_not_a_key"
    os.environ["REEM_API_BASE"] = "https://reem.mock.invalid"
    os.environ["DEEPSEEK_API_BASE"] = "https://deepseek.mock.invalid"
    sys.argv = [sys.argv[0], clone, leads_path, out]
    sbs.main()
    path = os.path.join(out, "results.json")
    rows = json.load(open(path, encoding="utf-8"))
    for r in rows:
        r["mock"] = True
    json.dump(rows, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
