"""deal-flow D3 ("why we passed" CRM note) side by side: DeepSeek (today) vs Reem org key (candidate), on INVENTED leads.

    python3 -I backend/scripts/d3_sidebyside.py . backend/scripts/d3_leads_invented.json <out dir> [--only deepseek|reem]

Keys come from the environment only (never argv): DEEPSEEK_API_KEY for the DeepSeek leg, REEM_API_KEY (an rk_org_ key
of the TEST organization) for the Reem leg; REEM_API_BASE optional. Nothing is written anywhere but <out dir>; no
Copper, no deal-flow DB, no live program is touched.

The prompt is read from deal-flow's own source (claude_agent.py: UNQUAL_REASON_OPTIONS, UNQUAL_REASON_SYSTEM,
UNQUAL_REASON_USER_TEMPLATE) so both legs get exactly the prompt the live program sends. The post-processing is the
live one too (labels filtered against the allow-list; detail_text first 300 chars, as deal-flow does today), and the
raw reply is kept WHOLE in results.json beside it.

The Reem leg sends what the app's Reem route sends for unqual_reason (claude_agent.UNQUAL_REASON_REEM_SCHEMA as
response_format json_schema, and reem_llm.NO_WEB_INSTRUCTION appended to the instructions), and records per lead the
cost Reem reports, usage.calls (must be 1) and whether a web_read step ran. DEEPSEEK_API_BASE is optional (default
https://api.deepseek.com). For an offline run against a mocked Reem and DeepSeek, see d3_mock_reem.py.
"""
import ast
import json
import os
import sys
import time
import urllib.error
import urllib.request


def _consts(path, want):
    tree = ast.parse(open(path, encoding="utf-8").read())
    got = {}
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        for t in targets:
            if isinstance(t, ast.Name) and t.id in want:
                got[t.id] = ast.literal_eval(node.value)
    missing = want - set(got)
    if missing:
        sys.exit(f"pieces not found in {path}: {sorted(missing)}")
    return got


def load_prompt(clone):
    got = _consts(os.path.join(clone, "backend/app/services/claude_agent.py"),
                  {"UNQUAL_REASON_OPTIONS", "UNQUAL_REASON_SYSTEM", "UNQUAL_REASON_USER_TEMPLATE"})
    got.update(_consts(os.path.join(clone, "backend/app/services/reem_llm.py"), {"NO_WEB_INSTRUCTION"}))
    labels = list(got["UNQUAL_REASON_OPTIONS"])
    # The same schema claude_agent.UNQUAL_REASON_REEM_SCHEMA builds (that one is not a literal, so it is rebuilt here
    # from the literal allow-list; tests/test_reem_llm_d3.py checks the two are equal).
    got["REEM_SCHEMA"] = {
        "name": "unqual_reason",
        "schema": {
            "type": "object",
            "properties": {
                "reasons": {"type": "array", "items": {"type": "string", "enum": labels}, "minItems": 1, "maxItems": 3},
                "detail": {"type": "string", "maxLength": 300},
            },
            "required": ["reasons", "detail"],
            "additionalProperties": False,
        },
    }
    return got


def messages_for(p, lead):
    labels = list(p["UNQUAL_REASON_OPTIONS"].keys())
    flags = [f for f in (lead.get("red_flags") or []) if f]
    user = p["UNQUAL_REASON_USER_TEMPLATE"].format(
        company_name=lead.get("company_name") or "",
        bucket=lead["bucket"],
        summary=lead.get("summary") or "(no summary available)",
        red_flags=", ".join(flags) or "(none noted)",
    )
    return p["UNQUAL_REASON_SYSTEM"].format(labels=", ".join(labels)), user


def post(url, headers, body, timeout=120):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"content-type": "application/json", **headers}, method="POST")
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode()), int((time.monotonic() - t0) * 1000)
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try:
            return e.code, json.loads(raw), int((time.monotonic() - t0) * 1000)
        except ValueError:
            return e.code, {"raw": raw}, int((time.monotonic() - t0) * 1000)


def leg_deepseek(p, system, user):
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        return {"error": "DEEPSEEK_API_KEY not set"}
    base = os.environ.get("DEEPSEEK_API_BASE", "https://api.deepseek.com").rstrip("/")
    status, body, ms = post(f"{base}/chat/completions", {"authorization": f"Bearer {key}"}, {
        "model": os.environ.get("DEEPSEEK_MODEL", "deepseek-chat"), "max_tokens": 300, "temperature": 0.0,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "response_format": {"type": "json_object"},
    })
    if status != 200:
        return {"error": f"http {status}", "body": body, "ms": ms}
    u = body.get("usage") or {}
    return {"text": body["choices"][0]["message"]["content"], "ms": ms, "in": u.get("prompt_tokens"), "out": u.get("completion_tokens"), "cost_usd": None}


def leg_reem(p, system, user):
    key = os.environ.get("REEM_API_KEY")
    if not key or not key.startswith("rk_org_"):
        return {"error": "REEM_API_KEY (an rk_org_ key of the test organization) not set"}
    base = os.environ.get("REEM_API_BASE", "https://api.reem.chat").rstrip("/")
    status, body, ms = post(f"{base}/v1/org/messages", {"authorization": f"Bearer {key}", "x-reem-fleet": "1"}, {
        "input": user, "instructions": system + "\n\n" + p["NO_WEB_INSTRUCTION"], "temperature": 0,
        "response_format": {"type": "json_schema", "json_schema": p["REEM_SCHEMA"]},
    })
    if status != 200:
        return {"error": f"http {status}", "body": body, "ms": ms}
    u = body.get("usage") or {}
    meta = {"ms": ms, "in": u.get("input_tokens"), "out": u.get("output_tokens"), "cost_usd": u.get("cost_usd"),
            "calls": u.get("calls"), "web_read": "web_read" in json.dumps(body.get("steps") or []),
            "run_error": body.get("error"), "schema_errors": body.get("schema_errors")}
    if body.get("error") or body.get("json") is None:
        # The app falls back to DeepSeek here; the reply is kept for a person to read.
        return {"error": f"run error {(body.get('error') or {}).get('code', 'no json')}", "raw": body.get("reply"), **meta}
    return {"text": json.dumps(body["json"], ensure_ascii=False), **meta}


def post_process(options, text):
    """deal-flow's live post-processing, plus checks on what it would silently drop."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return {"parsed": False}
    labels = data.get("reasons") or []
    kept = [l for l in labels if l in options]
    detail = (data.get("detail") or "").strip()
    return {
        "parsed": True, "labels": labels, "kept": kept, "dropped": [l for l in labels if l not in options],
        "detail_text": detail[:300], "detail_len": len(detail), "over_300": len(detail) > 300,
        "valid": 1 <= len(kept) <= 3 and not [l for l in labels if l not in options] and bool(detail),
    }


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    only = sys.argv[sys.argv.index("--only") + 1] if "--only" in sys.argv else None
    if only:
        args = [a for a in args if a != only]
    if len(args) != 3:
        sys.exit(__doc__)
    clone, leads_path, out = args
    p = load_prompt(clone)
    options = p["UNQUAL_REASON_OPTIONS"]
    leads = json.load(open(leads_path, encoding="utf-8"))
    os.makedirs(out, exist_ok=True)
    rows = []
    for lead in leads:
        system, user = messages_for(p, lead)
        row = {"id": lead["id"], "company": lead["company_name"]}
        for name, fn in (("deepseek", leg_deepseek), ("reem", leg_reem)):
            if only and only != name:
                continue
            r = fn(p, system, user)
            if "text" in r:
                r["post"] = post_process(options, r["text"])
            row[name] = r
        rows.append(row)
        print(lead["id"], *(f"{n}={'ok' if row.get(n, {}).get('post', {}).get('valid') else 'NOT-VALID'}" for n in ("deepseek", "reem") if n in row), flush=True)
    json.dump(rows, open(os.path.join(out, "results.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    def stat(n):
        rs = [r[n] for r in rows if n in r]
        valid = sum(1 for r in rs if r.get("post", {}).get("valid"))
        errs = sum(1 for r in rs if "error" in r)
        ms = sorted(r["ms"] for r in rs if "ms" in r)
        cost = sum(r.get("cost_usd") or 0 for r in rs)
        multi = sum(1 for r in rs if (r.get("calls") or 0) > 1)
        web = sum(1 for r in rs if r.get("web_read"))
        p95 = ms[min(len(ms) - 1, int(len(ms) * 0.95))] if ms else "-"
        return f"| {n} | {len(rs)} | {valid} | {errs} | {ms[len(ms)//2] if ms else '-'} | {p95} | {cost:.6f} | {multi if n == 'reem' else '-'} | {web if n == 'reem' else '-'} |"

    both = [r for r in rows if r.get("deepseek", {}).get("post", {}).get("parsed") and r.get("reem", {}).get("post", {}).get("parsed")]
    overlap = [len(set(r["deepseek"]["post"]["kept"]) & set(r["reem"]["post"]["kept"])) / max(1, len(set(r["deepseek"]["post"]["kept"]) | set(r["reem"]["post"]["kept"]))) for r in both]
    lines = ["# D3 side by side (invented leads)", "", "| leg | leads | valid | errors | median ms | p95 ms | cost USD (Reem: from the org ledger) | runs with calls>1 | runs with web_read |", "|---|---|---|---|---|---|---|---|---|", stat("deepseek"), stat("reem"), "",
             f"Label agreement (Jaccard, mean over {len(both)} leads with both parsed): {sum(overlap)/len(overlap):.2f}" if overlap else "Label agreement: n/a", "",
             "## Per lead (labels and the whole note, for a person to judge)", ""]
    for r in rows:
        lines.append(f"### {r['id']} {r['company']}")
        for n in ("deepseek", "reem"):
            if n not in r:
                continue
            x = r[n]
            if "error" in x:
                lines.append(f"- {n}: ERROR {x['error']} (the app would fall back to DeepSeek) schema_errors={x.get('schema_errors')}")
            else:
                po = x["post"]
                lines.append(f"- {n}: labels {po.get('labels')} dropped {po.get('dropped')} note ({po.get('detail_len')} chars): {json.loads(x['text']).get('detail') if po.get('parsed') else x['text']}")
        lines.append("")
    open(os.path.join(out, "SUMMARY.md"), "w", encoding="utf-8").write("\n".join(lines))
    print("wrote", os.path.join(out, "SUMMARY.md"))


if __name__ == "__main__":
    main()
