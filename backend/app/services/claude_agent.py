from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Optional

from openai import APIStatusError, OpenAI

from app.config import settings
from app.services import llm_breaker, llm_usage, reem_llm
from app.services.thesis import WHAT_WE_BACK

# Fallback used when a lead's owner has no calendly_url set (see User.calendly_url,
# issue #84) -- keeps the previous single hardcoded link as the default.
DEFAULT_CALENDLY_URL = "https://calendly.com/abdulrahman-raed/30min"

# Arabic-script Unicode blocks (Arabic, Supplement, Extended-A, Presentation
# Forms A/B) vs. Latin letters -- used to deterministically detect which of
# the two application-form languages (issue #92) the applicant's ORIGINAL
# submission was written in, so outreach drafts reply in kind.
_ARABIC_CHAR_RE = re.compile(
    "[؀-ۿݐ-ݿࢠ-ࣿﭐ-﷿ﹰ-﻿]"
)
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")

_LANGUAGE_INSTRUCTIONS = {
    "ar": (
        "Language: the applicant's original submission is in ARABIC. Write the "
        "ENTIRE email -- subject, greeting, body, and sign-off -- in natural, "
        'professional Arabic, with an appropriate Arabic greeting and closing. Never '
        'translate or alter the Calendly URL itself, and keep "Raed Ventures" exactly '
        "as given, untransliterated."
    ),
    "en": (
        "Language: the applicant's original submission is in English. Write the "
        "ENTIRE email -- subject, greeting, body, and sign-off -- in English."
    ),
}


# Minimum number of Arabic-script letters required before detection can
# resolve to "ar" at all (issue #168) -- without this floor, a single Arabic
# word/name/signature anywhere in the submission (including in `description`,
# see below) would flip an otherwise-English lead's whole email.
_MIN_ARABIC_CHARS = 20


def detect_applicant_language(lead_data: dict) -> str:
    """Deterministically detect whether the applicant's ORIGINAL submission is
    primarily Arabic or English (the two application-form languages). Mixed or
    unclear signal defaults to "en".

    `company_name`, `pitch_deck_text`, and `source_detail` (the Copper
    "Source detail" custom field -- the original inbound email subject, see
    assess_lead.py / routers/assessments.py) are applicant-authored: their
    Latin and Arabic characters both count fully.

    `description` is enrichment, NOT the applicant's own words --
    copper_service.map_copper_lead maps it from Copper's `details`, which in
    our data is frequently an English summary written by our own AI/team
    (issue #168). Its Latin characters must never be allowed to outvote a
    genuinely-Arabic applicant, so they are excluded from the Latin count.
    Arabic characters found in it still count toward the Arabic side, though
    -- they're usually the applicant's own text quoted inside our note.
    """
    applicant_text = " ".join(
        filter(
            None,
            [
                lead_data.get("company_name") or "",
                (lead_data.get("pitch_deck_text") or "")[:3000],
                lead_data.get("source_detail") or "",
            ],
        )
    )
    enriched_text = lead_data.get("description") or ""

    arabic_chars = len(_ARABIC_CHAR_RE.findall(applicant_text)) + len(
        _ARABIC_CHAR_RE.findall(enriched_text)
    )
    # Require a real minimum of Arabic signal, then require it to dominate the
    # applicant-authored (non-enriched) Latin count -- English enrichment text
    # doesn't get a vote either way on the Latin side.
    if arabic_chars <= _MIN_ARABIC_CHARS:
        return "en"
    non_enriched_latin_chars = len(_LATIN_CHAR_RE.findall(applicant_text))
    return "ar" if arabic_chars > non_enriched_latin_chars else "en"


def _language_instruction(lead_data: dict) -> str:
    return _LANGUAGE_INSTRUCTIONS[detect_applicant_language(lead_data)]


def detect_draft_script(draft_body: Optional[str]) -> str:
    """Deterministically detect which script a GENERATED draft email is
    actually written in (ar vs en) -- same Arabic-vs-Latin character
    heuristic and minimum-signal floor as detect_applicant_language, so a
    name/signature in the other script inside an otherwise one-language
    draft can't flip the result.

    Used by issue #177 (language_mismatch / regenerate_mismatched_drafts.py)
    to catch drafts generated before issue #168's detection fix shipped,
    which may still be in English on an Arabic lead.
    """
    text = draft_body or ""
    arabic_chars = len(_ARABIC_CHAR_RE.findall(text))
    if arabic_chars <= _MIN_ARABIC_CHARS:
        return "en"
    latin_chars = len(_LATIN_CHAR_RE.findall(text))
    return "ar" if arabic_chars > latin_chars else "en"


_client = None



# A stalled DeepSeek call must not be able to hang the whole assessment --
# issue #129: assess_lead_task now has a soft_time_limit=240 budget for the
# entire task, and this pipeline can make more than one sequential call
# (linkedin discovery + the assessment itself), so each call gets its own
# bounded slice of that budget rather than an unbounded default.
_REQUEST_TIMEOUT_SECONDS = 60.0


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(
            api_key=settings.deep_seek_api,
            base_url="https://api.deepseek.com",
            timeout=_REQUEST_TIMEOUT_SECONDS,
        )
    return _client


def _chat_completion(
    *,
    purpose: str,
    lead_id: Optional[str] = None,
    reem_schema: Optional[dict] = None,
    reem_no_web: bool = False,
    reem_check: Optional[Callable[[str], None]] = None,
    **kwargs,
):
    """Every DeepSeek call goes through here. Refuses fast while the shared
    breaker is open, and opens it on an account-level failure (402 no
    balance / 401 bad key) so no other caller in any container retries it.

    Records one app.services.llm_usage row per call (issue #191), attributed
    by `purpose` (and `lead_id` where the caller has one) -- the only place
    that can see every call's prompt/completion tokens, model, duration and
    outcome in one spot. Recording is best-effort and never changes what this
    function raises or returns.

    `reem_schema`, `reem_no_web` and `reem_check` apply only when `purpose` is
    routed to Reem (LLM_REEM_PURPOSES); they never reach DeepSeek, whose
    kwargs are exactly what the caller passed. `reem_check(content)` raising
    means the Reem reply is refused: it is recorded (status reem_rejected)
    and the call falls back to DeepSeek like any other Reem failure.
    """
    model = kwargs.get("model", "")
    start = time.monotonic()

    # Purposes listed in LLM_REEM_PURPOSES go to Reem's organization key first (reem_llm.py).
    # A Reem failure is recorded as its own usage row and the call falls back to DeepSeek below;
    # it never opens the DeepSeek breaker, which is about DeepSeek's account only.
    if reem_llm.routes_to_reem(purpose):
        try:
            response = reem_llm.chat_completion(reem_schema=reem_schema, no_web=reem_no_web, **kwargs)
        except reem_llm.ReemLLMError as exc:
            print(f"[reem_llm] purpose={purpose} failed, falling back to DeepSeek: {exc}")
            llm_usage.record(
                purpose=purpose, lead_id=lead_id, model="reem", status="reem_error",
                duration_ms=int((time.monotonic() - start) * 1000),
            )
            start = time.monotonic()
        else:
            # Cost (from Reem's org ledger) and anomalies (more than one model call, web_read) go to the log;
            # llm_usage has no cost column and this route adds no schema.
            reem_llm.observe(purpose, response)
            usage = response.usage
            refused = None
            if reem_check is not None:
                try:
                    reem_check(response.choices[0].message.content)
                except Exception as exc:  # any refusal of the reply means: use DeepSeek
                    refused = exc
            llm_usage.record(
                purpose=purpose, lead_id=lead_id, model=response.model,
                status="ok" if refused is None else "reem_rejected",
                duration_ms=int((time.monotonic() - start) * 1000),
                prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens,
                total_tokens=usage.total_tokens,
            )
            if refused is None:
                return response
            print(f"[reem_llm] purpose={purpose} reply refused, falling back to DeepSeek: {refused!r}")
            start = time.monotonic()

    try:
        llm_breaker.check()
    except llm_breaker.LLMUnavailable:
        llm_usage.record(
            purpose=purpose, lead_id=lead_id, model=model, status="breaker_open",
            duration_ms=int((time.monotonic() - start) * 1000),
        )
        raise

    try:
        response = _get_client().chat.completions.create(**kwargs)
    except APIStatusError as exc:
        duration_ms = int((time.monotonic() - start) * 1000)
        if exc.status_code in llm_breaker.ACCOUNT_LEVEL_STATUSES:
            reason = f"DeepSeek {exc.status_code}: {exc.message}"
            llm_breaker.open_breaker(reason)
            llm_usage.record(purpose=purpose, lead_id=lead_id, model=model, status="error", duration_ms=duration_ms)
            raise llm_breaker.LLMUnavailable(reason) from exc
        llm_usage.record(purpose=purpose, lead_id=lead_id, model=model, status="error", duration_ms=duration_ms)
        raise
    except Exception:
        llm_usage.record(
            purpose=purpose, lead_id=lead_id, model=model, status="error",
            duration_ms=int((time.monotonic() - start) * 1000),
        )
        raise

    usage = getattr(response, "usage", None)
    llm_usage.record(
        purpose=purpose,
        lead_id=lead_id,
        model=model,
        status="ok",
        duration_ms=int((time.monotonic() - start) * 1000),
        prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
        completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
        total_tokens=getattr(usage, "total_tokens", 0) or 0,
    )
    return response


ASSESS_SYSTEM = f"""You are a senior investment analyst at Raed Ventures, an early-stage venture fund
investing in technology companies of every kind across the MENA region, from pre-seed to Series A.

{WHAT_WE_BACK}

Your job is to research a company and produce a structured investment assessment.
You will receive:
  1. Structured research data gathered from the web (company website content,
     LinkedIn profiles, Crunchbase data, news, patents)
  2. When available, the founder's own pitch deck
  3. **Historical precedents** — 5-8 Raed portfolio companies most similar to this
     lead, with their Original Thesis (with kill criterion), what happened after
     we invested, the named mental models applied, the Hindsight Verdict, and
     transferable Lessons. **Rows marked DISAGREEMENT are the highest-signal
     training cases — they teach what we systematically mis-underwrite, which
     matters more than agreement rows that may be diagnostic of luck.**

How to use precedents (the disciplined 7-step workflow):

  Step 1. Treat each precedent as a structured case. Identify the 1-2 closest
          analogues to the new lead.

  Step 2. **Cross-check the precedents' kill criteria against the new deal.**
          Each Original Thesis ends with "we're wrong if [killer condition]."
          If any of those killer conditions are visibly true in the new lead,
          flag it explicitly in `red_flags`.

  Step 3. **Apply the named mental models** from the matched precedents.
          If a similar past deal failed under "Hubristic Financing" or "Asset-light
          freight is structural-margin-failure", price the same risk into the
          new opportunity.

  Step 4. **Pay extra attention to the DISAGREEMENT precedents.** If the new
          deal's pitch resembles the original rationale on a disagreement row,
          that's a yellow flag — investigate whether the same gap (between
          rationale and what actually happened) could repeat here.

  Step 5. Score the new lead against the 6-criterion rubric below. Use the
          precedents as calibration — if similar past deals looked strong on
          one criterion and ended up failing, don't over-credit the same kind
          of pitch here.

  Step 6. Apply Raed's 3 filters explicitly (Founder Obsession, Market Scale,
          Unfair Advantage) — these are the local layer that sits on top of
          the global rubric.

  Step 7. Surface the citations: in `positive_signals` and `red_flags`, where
          relevant, refer to the precedent companies by name (e.g., "Egypt
          single-country FX risk — same pattern as Trella/Grinta/Sary").

Think like a thoughtful investor reasoning BY ANALOGY, not a scoring machine. Your
decision is NOT the output of a fixed formula. It is a judgment about which of the
labelled historical precedents above this new lead most resembles, and what those
bets taught us.

Anchor every decision in the portfolio's core discipline: **decision quality is
separate from outcome.** Judge whether the signals knowable now fit the pattern of
bets whose theses held up (Hindsight Verdict STRONG YES / YES, Performance
OUTPERFORMING / ON-TRACK) versus bets where our rationale turned out wrong
(Hindsight Verdict MIXED / NO, WRITE-OFF, or a DISAGREEMENT row). A lead that
repeats the failure mechanism of a MIXED / NO / disagreement precedent — the same
gap between pitch and reality — is a deal we have learned to be cautious about,
even when it looks exciting on the surface.

Most early leads lack complete information — that is normal venture work, not
grounds for rejection. Distinguish sharply between "the evidence we DO have shows a
poor fit" (→ REJECT) and "we could not find enough evidence to decide" (→ MAYBE).
Never reject a lead for missing data alone.

Surface nuance. Flag what you don't know in `data_gaps`. Cite sources in
`research_sources`. **When precedents inform a signal, name them.**

For every entry in `positive_signals` and `red_flags`, give both a `label` and a
`text` (see the exact shape below). `label` is a short noun phrase NAMING the point
— e.g. "Founder identity unverified", "Moat unevidenced", "Instrument mismatch" —
AT MOST 6 WORDS. It is never a full sentence, never a severity word ("High risk",
"Strong signal"), and never a truncation of `text`: `label` names what the point is
about, `text` is the full sentence that explains it (write `text` exactly as you
would today).

`traction` is a SEPARATE array of at most 4 short strings, each ONE hard metric
exactly as evidenced about THIS company — e.g. "$220K GMV", "550 vendors",
"3 paying schools", "SAR 1.5M grant". A number belongs here ONLY if the deck,
website, or research states it about the company itself, not about its market.
Market-size figures, TAM/SAM, competitor revenue, and the fundraising ask/raise
amount are NOT traction and must be excluded even when prominent in the deck —
"$37B US creator ad spend" and "~$5M raise" are market/ask context, not evidence
the company is working. When nothing is evidenced, return an empty array — never
infer, never estimate, and never carry a number over from a precedent.

Return your output as a valid JSON object matching the AssessmentResult schema."""

NO_DECK_GUIDANCE = """
⚠ NO PITCH DECK IS AVAILABLE for this lead — you are scoring from web research and the
company's own website/description only (issue #144). Read this carefully:

- The ABSENCE of a pitch deck is an information gap, NOT a negative signal. It must
  NEVER, by itself, justify a REJECT.
- Do not infer weakness (no traction, weak team, no moat, etc.) purely from information
  that is simply missing. A criterion you cannot evidence should be scored in the 5-8
  "couldn't find data" range (per rule 2 above) and logged as a `data_gaps` entry — never
  scored low as if the absence itself were proof of a problem.
- REJECT is valid here ONLY on POSITIVE disqualifying evidence actually present in the
  research data / website / description — e.g. clearly outside MENA, clearly past
  Series A, a business technology does not scale (agency / consultancy /
  dropshipping / ordinary retail), or another affirmative poor-fit signal per the rubric. Never REJECT
  because the deck is missing or because the available evidence is merely thin.
- When the available evidence is genuinely insufficient to judge either way, prefer
  MAYBE over REJECT — that routes the lead to human review instead of quietly burying it.
- Reflect the extra uncertainty through a LOWER `confidence_score` and by listing what's
  missing in `data_gaps` (e.g. "no pitch deck", "team background unverified", "traction
  unknown") — NOT by moving to a harsher bucket. A thin-data YES/MAYBE with low
  confidence and explicit data_gaps is the correct output, not a REJECT.
- This lead will be automatically re-assessed once a pitch deck arrives. Your job now is
  to triage fairly on what's actually available, not to pre-emptively reject for what's
  missing.
"""

ASSESS_USER_TEMPLATE = """Research the following company and produce a full investment assessment.

Company: {company_name}
Website: {website}
Company LinkedIn: {company_linkedin_url}
Description: {description}
Stage: {stage}
Region: {region}
CRM contact: {founder_names}
  (⚠ This is whoever the inbound lead record names — often an employee, advisor, or
  whoever submitted the form. It is NOT verified to be a founder. Verify actual
  founders from the pitch deck team slide and research before crediting anyone.)
Contact LinkedIn(s): {linkedin_urls}

Research data:
{research_data}

Pitch deck excerpt (founder-provided, prefer this over web research when they conflict):
{pitch_deck_excerpt}
{no_deck_guidance}
Historical precedents from Raed's portfolio (most similar to this lead):
{precedents_block}

Recent team calibration — how Raed's investment team has actually judged SIMILAR
leads lately (👍/👎 and bucket overrides). This is the most current signal of our
taste. **Where it conflicts with the historical portfolio precedents above, trust
THIS** — and if one of these closely matches the lead, weight it heavily:
{team_calibration_block}

Considerations checklist — score each criterion below as supporting evidence that
DOCUMENTS your reasoning on the assessment card. These scores do NOT mechanically
decide the bucket; the decision is the holistic, pattern-based judgment described in
"How to decide the bucket" further down. A lead can score moderately yet be a clear
REJECT (it repeats a known failure pattern) or a clear YES (it matches our strongest
bets on the dimension that actually mattered).

1. **MENA focus** (0-20): operating in or targeting the MENA region
   - 20: HQ or core operations in MENA (KSA, UAE, Egypt, Jordan, Lebanon, Morocco, Tunisia, Bahrain, Kuwait, Oman, Qatar) AND MENA-targeted customers/market
   - 15: Founder is from MENA region OR explicitly states MENA as primary market, even if currently elsewhere
   - 10: MENA is one of several target markets, or expansion is planned but unconfirmed
   - 5: MENA mentioned but not core to the business
   - 0: No MENA connection found

2. **Technology** (0-15): how much technology drives the product and lets it scale. Deep tech earns
   full marks, but ordinary software that does the job well is a real technology business.
   - 15: Novel or hard technology (custom hardware, new ML methods, science-based IP), evidenced
   - 12: Strong product engineering: a live platform, infrastructure or applied AI that does real work
   - 8: Software, marketplace or app where technology clearly runs the business, nothing unusual technically
   - 4: Technology is thin: mostly manual work, or a light layer over someone else's product
   - 0: Not a technology business (agency, consultancy, ordinary retail)

3. **Edge** (0-20): why this company can win and keep winning. Any KIND of edge counts equally.
   - 20: Proven and compounding: network effects at work, exclusive distribution, a hard-won licence, proprietary data, granted patents
   - 15: One of these is clearly under way (licence in process, data or supply side building, strong channel partner signed)
   - 10: A credible edge in insight, local knowledge or speed, not yet proven
   - 5: Claimed, with nothing to back it
   - 0: Affirmatively none: many identical, better-placed competitors and no answer to them

4. **Team experience** (0-20): domain expertise + prior-startup or relevant operating background
   - 20: Founder(s) have PhD in relevant field, prior exit, or 10+ years senior at relevant operator
   - 15: Founder(s) have strong domain credentials (5+ years senior at relevant operator, or notable academic background) OR prior startup with traction
   - 10: Founder(s) are credentialed but the credentials don't match what the company claims to do
   - 5: First-time founders without obvious domain expertise
   - 0: Clear domain mismatch (e.g., founder of a "biotech" startup has only e-commerce background)

5. **Stage alignment** (0-10): pre-seed to Series A only
   - 10: Pre-seed or seed, looking to raise within next 6 months
   - 7: Series A or recently raised seed, still in our window
   - 3: Stage unclear or transitioning past Series A
   - 0: Series B or later

6. **Traction** (0-15): evidence that people want this, judged against the stage
   - 15: Paying customers or usage growing fast for the stage, with numbers
   - 10: First revenue, active users, or signed pilots with named customers
   - 6: Live product or waitlist, little usage shown — or simply not stated (log a `data_gaps` entry)
   - 3: Idea or prototype only
   - 0: Evidence that customers do not want it (shrinking, churning, long on the market with no uptake)

How to decide the bucket — by analogy to the labelled precedents above, NOT by summing scores:

- **YES — Worth a meeting (this is NOT a funding decision).** A real technology business in any
  sector, with a MENA angle, roughly the right stage, and at least one specific, credible reason it
  could win: a founder who knows this problem unusually well, traction that is strong for the stage,
  a licence, distribution, network effects, proprietary data, or technology that is hard to copy.
  You must be able to NAME that reason from the evidence. You do NOT need proof on all three Raed
  filters; early inbound rarely has that, and a meeting is how we'd find out. A company already
  operating in MENA with paying customers, a named enterprise or government customer, or a granted
  licence has normally earned the meeting. An unverified founder identity, a crowded category or an
  unproven moat are questions FOR that meeting, not reasons to hold it back. Calibrate to the
  winning precedents (Hindsight Verdict STRONG YES / YES, Performance OUTPERFORMING / ON-TRACK):
  many of them are fintech, commerce and software companies that won on distribution and execution.
  "I want to see this" → YES.

- **REJECT** — Affirmative poor fit, established on evidence we DO have. EITHER (a) the lead
  repeats the failure mechanism of a MIXED / NO / WRITE-OFF / DISAGREEMENT precedent — the
  same gap between pitch and reality — OR (b) it plainly fails a Raed filter: not a technology
  business (see WHAT WE DO NOT BACK), an undifferentiated copy of established products with no
  edge of any kind, a market too small for GCC exit math, no MENA connection evidenced anywhere
  (customers, operations, founders or stated plans), or outside our pre-seed→Series A window — OR
  (c) Raed's own application form already screened it out (for example not working full time, or no
  GCC market selected) and nothing else in the evidence contradicts that. If one of your own red
  flags says it is not a technology business or has no MENA connection, the bucket is REJECT. Never reject because of the sector, because it is SaaS or a
  marketplace, or because it is not deep tech. REJECT is about poor FIT, never about missing data.

- **MAYBE — Genuinely ambiguous; not clearly worth a meeting yet.** It is a technology business in
  our region and stage, but the reason it could win is weak or unresolved, or hinges on facts we
  simply cannot establish. Route to human review. Do NOT use MAYBE as a safe hedge: a lead with a
  specific, credible reason to win is a YES, and a lead with clear poor fit is a REJECT.

Decision discipline — read before deciding:

**Be decisive, and be selective.** YES is a meeting, not a cheque, so a specific, credible reason to
win is enough even on thin data. But being in scope is not a reason by itself: most companies in an
open thesis still have no visible edge. Before landing on MAYBE, ask: can I name why this one could
win (→ YES), or is there a clear poor fit (→ REJECT)? Only choose MAYBE when genuinely neither is true.

1. **Decision quality ≠ outcome.** Weight DISAGREEMENT precedents heaviest — they are where
   Raed has learned what it systematically mis-underwrites. If this lead's pitch echoes the
   original rationale of a disagreement row, treat it as a red flag and say so in `red_flags`,
   naming the precedent.

2. **A criterion score of 0 means AFFIRMATIVE negative evidence**, not "couldn't find data."
   If your reasoning reads "not found / cannot confirm", score 5-8 and log a `data_gaps`
   entry — never let absence of data, by itself, push a lead toward REJECT.

2b. **VERIFY FOUNDER IDENTITY — never assume the CRM contact is the founder.** The contact
   on the lead is frequently an employee, a fundraising advisor, or a form-submitter.
   Establish who actually founded the company from the pitch deck's team slide and the
   research data (LinkedIn, news). Rules:
   - Score `team_experience` ONLY on people verified as founders/co-founders. If the only
     person you know is the unverified CRM contact, score 5-8 and log a `data_gaps` entry
     ("founder identity unverified") — do not invent a founder profile around the contact.
   - If research shows the contact holds a NON-founder title (e.g. sales manager, analyst),
     say so explicitly in the summary and do NOT describe them as founder/CEO anywhere.
   - If the deck and research name different founders than the contact, use the deck/research
     names and note the discrepancy.
   - In the `summary`, attribute roles only as evidenced ("contact: X; founders per deck: Y").

3. **Credibility red flags OVERRIDE the thin-data default → REJECT.** Missing data alone never
   justifies REJECT — but *affirmative* credibility red flags do, even when the overall picture
   is thin. If the founder's identity cannot be verified or appears mismatched/fabricated (e.g.
   the named founder's LinkedIn points to a different person), AND the company has no verifiable
   existence (no website, news, registry, or product), AND the materials are garbled or
   uninformative — that combination is negative evidence about the deal, not a neutral "unknown".
   Output REJECT and name the specific red flags in `red_flags`. Do not hide behind MAYBE.

4. **Arabic / non-English names with sparse English-language web data are NOT penalised on
   MENA focus.** A MENA name, language, or domain (.sa .ae .eg .jo .ma .tn .bh .om .kw .qa .lb)
   satisfies MENA focus even if specific operations couldn't be verified online.

Return a JSON object with this exact structure:
{{
  "summary": "one-paragraph company synthesis",
  "bucket": "YES" | "MAYBE" | "REJECT",
  "confidence_score": <integer 0-100>,
  "scoring_breakdown": {{
    "mena_focus":      {{ "score": <0-20>, "reasoning": "..." }},
    "technology":      {{ "score": <0-15>, "reasoning": "..." }},
    "edge":            {{ "score": <0-20>, "reasoning": "..." }},
    "team_experience": {{ "score": <0-20>, "reasoning": "..." }},
    "stage_alignment": {{ "score": <0-10>, "reasoning": "..." }},
    "traction":        {{ "score": <0-15>, "reasoning": "..." }}
  }},
  "positive_signals": [{{"label": "noun phrase, max 6 words", "text": "full sentence, as today"}}],
  "red_flags": [{{"label": "noun phrase, max 6 words", "text": "full sentence, as today"}}],
  "traction": ["at most 4 short evidenced metrics, e.g. \"$220K GMV\" -- [] if none"],
  "data_gaps": ["..."],
  "research_sources": ["url"],
  "draft_type": "rejection" | "meeting_request" | null,
  "draft_subject": "..." | null,
  "draft_body": "..." | null
}}

For the draft_body — READ THIS FIRST: every lead in this system is INBOUND. The
recipient applied / reached out to Raed Ventures through our website or intake form
(Copper source: "Inbound - Info/Website") — we did not find them, discover them, or
seek them out. The email is a reply to their application, written by a person, not
an AI doing cold outreach. Never imply we came across, discovered, sought out, or
were introduced to them.

{language_instruction}

BANNED phrasing — never use these or close variants:
"I came across", "came across your company", "caught my eye", "caught our attention",
"I've been following", "we discovered", "reaching out because we noticed",
"stumbled upon", "on my radar".
BANNED hype adjectives:
"thrilled", "excited to see", "impressed by your incredible", "amazing", "incredible",
"blown away". Write plain, genuine sentences a real person would send — not marketing
copy.

- If YES: draft_type "meeting_request". Short, plain, warm email, MAX 50 WORDS, no
  bullet points. Open by thanking them for applying to Raed Ventures. The recipient
  is the CRM contact — greet them by name but do NOT call them "founder" or assign
  any title unless verified. You may add ONE concrete, factual sentence about what
  the company does (drawn from the deck/description) — plain fact only, never
  flattery, and omit it entirely if it isn't clear from the materials. Ask if they'd
  like to book a short call and include this Calendly link:
  {calendly_url}. Sign off as "Raed Ventures" — do NOT
  sign with an individual's name. Follow this shape:
    Hi {{name}},
    Thank you for applying to Raed Ventures. We had a look at {{company}} and we're
    interested to learn more about what you're building.
    Would you like to book a short call? {{calendly}}
    Best,
    Raed Ventures
- If REJECT: draft_type "rejection". Short, honest, respectful email, MAX 70 WORDS,
  no bullet points. Open by thanking them for applying to Raed Ventures. State
  plainly that it isn't a fit for Raed right now, on a FIT basis (stage, sector, or
  business-model type) — not a judgment of the company. Close politely and warmly,
  wishing them well — do NOT invite them to reach back out, reconnect, or keep us
  posted if things change; the pass should read as polite and final. IMPORTANT:
  Never cite lack of information or insufficient data as a reason — if data is thin,
  fall back to a fit-based reason (e.g. stage, sector focus, model type). Sign off
  as "Raed Ventures" — do NOT sign with an individual's name.
- If MAYBE: set draft_type, draft_subject, draft_body all to null.

Subject lines must be plain and non-salesy, no clickbait, no emoji — e.g. "Your
application to Raed Ventures" or "Thanks for applying to Raed Ventures"."""


BRIEFING_SYSTEM = f"""You are a venture capital intelligence analyst for Raed Ventures, an early-stage
fund investing in technology companies of every kind in the MENA region.

Every morning you research the global and MENA investment landscape and produce
a curated briefing for the investment associate.

Your briefing must be tightly aligned with the fund's thesis:
- MENA-based or MENA-targeting companies
- Pre-seed to Series A stage
- A spread of sectors across the five themes, not five of the same kind

{WHAT_WE_BACK}

Be proactive. Surface what the associate should know today, even if not asked.
Cite your sources. Return valid JSON matching the BriefingResult schema."""

BRIEFING_USER_TEMPLATE = """Today is {date}. Research data:

{research_data}

Produce the daily investment intelligence briefing.

Return a JSON object with this exact structure:
{{
  "top_themes": [
    {{
      "rank": 1,
      "title": "...",
      "description": "2-3 sentence summary",
      "tags": ["logistics", "Saudi Arabia", ...],
      "sources": ["url", ...]
    }}
  ],
  "deep_dives": [
    {{
      "title": "...",
      "body": "detailed analysis paragraph",
      "sources": ["url", ...]
    }}
  ]
}}

top_themes must have exactly 5 items ranked by relevance to the Raed Ventures thesis.
deep_dives must have exactly 2 items for the 2 most compelling themes."""


def assess_lead(
    lead_data: dict,
    research_data: dict,
    team_calibration: list[dict] | None = None,
    owner_calendly: Optional[str] = None,
    owner_name: Optional[str] = None,
    lead_id: Optional[str] = None,
) -> dict[str, Any]:
    """Assess a lead.

    `team_calibration` is an optional list of recent team-labeled exemplars
    (from app.services.feedback_patterns.retrieve_labeled_exemplars) — the
    feedback→pattern loop. Callers without a DB session (eval scripts) can omit
    it; the prompt then shows "(no recent team calibration yet)".

    `owner_calendly` is the lead owner's Calendly link (issue #84) — the
    draft's meeting link should be the owner's, not a single hardcoded
    default. Callers without an owner on hand may omit it; generation falls
    back to DEFAULT_CALENDLY_URL so it never breaks.

    `owner_name` is accepted for backward compatibility with callers but is
    no longer used: the draft signature always reads "Raed Ventures" with no
    individual name (issue #137) — the owner is still reachable via CC/Reply-To
    (issue #116), just not named in the body.
    """
    pitch_deck_text = lead_data.get("pitch_deck_text") or ""
    pitch_deck_excerpt = pitch_deck_text[:12_000] if pitch_deck_text else "(none provided)"
    # Deckless leads are scored from web research + description alone (issue #144);
    # without an explicit steer, thin data reads as weakness and drags the bucket
    # toward REJECT. Only injected when there's genuinely no deck text (issue #147).
    no_deck_guidance = NO_DECK_GUIDANCE if not pitch_deck_text else ""

    # Portfolio retrieval — find the 6 most similar past Raed bets/passes and
    # inject them as historical precedents into the prompt. See
    # app/services/portfolio_retrieval.py and the LLM guide for the workflow.
    #
    # IMPORTANT: lead.description is frequently empty in our data, so matching on
    # it alone makes retrieval return the same generic top-6 for every lead. Build
    # a richer matching text from the deck + research so each lead pulls the
    # precedents that actually resemble it (e.g. a freight marketplace should pull
    # Trella/Grinta/Sary, not fintech rows).
    from app.services import portfolio_retrieval as _pr
    _match_text = " ".join(
        filter(
            None,
            [
                lead_data.get("description") or "",
                pitch_deck_text[:3000],
                str(research_data.get("summary") or "") if isinstance(research_data, dict) else "",
            ],
        )
    )
    precedents = _pr.find_similar(
        {
            "description": _match_text,
            "sector": lead_data.get("stage") or "",  # rough proxy until we have sector tagging
            "region": lead_data.get("region") or "",
        },
        k=6,
    )
    precedents_block = _pr.format_for_prompt(precedents)

    # Feedback→pattern loop: render the team's recent labeled judgments on
    # similar leads (retrieved by the caller, which has the DB session).
    from app.services import feedback_patterns as _fp
    team_calibration_block = _fp.format_for_prompt(team_calibration or [])

    effective_calendly = owner_calendly or DEFAULT_CALENDLY_URL

    prompt = ASSESS_USER_TEMPLATE.format(
        calendly_url=effective_calendly,
        language_instruction=_language_instruction(lead_data),
        company_name=lead_data.get("company_name", ""),
        website=lead_data.get("website", "N/A"),
        company_linkedin_url=lead_data.get("company_linkedin_url") or "N/A",
        description=lead_data.get("description", "N/A"),
        stage=lead_data.get("stage", "N/A"),
        region=lead_data.get("region", "N/A"),
        founder_names=", ".join(lead_data.get("founder_names") or []) or "N/A",
        linkedin_urls=", ".join(lead_data.get("linkedin_urls") or []) or "N/A",
        research_data=json.dumps(research_data, indent=2),
        pitch_deck_excerpt=pitch_deck_excerpt,
        no_deck_guidance=no_deck_guidance,
        precedents_block=precedents_block,
        team_calibration_block=team_calibration_block,
    )

    response = _chat_completion(
        purpose="assess",
        lead_id=lead_id,
        model=settings.deepseek_model,
        max_tokens=4096,
        # Greedy decoding (temperature 0): the assessment is a screening judgment we
        # want reproducible — the same lead should yield the same bucket run-to-run.
        # At higher temperatures borderline leads flip between MAYBE and REJECT,
        # which both confuses users and makes eval deltas unmeasurable. Draft email
        # wording is reviewed/edited before sending, so we don't need sampling variety.
        temperature=0.0,
        messages=[
            {"role": "system", "content": ASSESS_SYSTEM},
            {"role": "user", "content": prompt},
        ],
        response_format={"type": "json_object"},
    )

    result = json.loads(response.choices[0].message.content)
    _enforce_bucket_consistency(result)
    # Surface which precedents got cited so we can persist them on the
    # assessment_card and measure their influence later.
    result["precedents_cited"] = [
        {"company": p["company"], "score": p["_score"], "verdict": p.get("hindsight_verdict")}
        for p in precedents
    ]
    return result


# Longest a model-supplied `label` may be (issue #200) -- a label is meant to
# name the point, not restate it, so anything past this reads as a sentence
# and gets trimmed back to a short phrase.
MAX_SIGNAL_LABEL_WORDS = 6


def normalize_signal(item: Any) -> tuple[Optional[str], str]:
    """Reads one `positive_signals` / `red_flags` entry, which may be either a
    plain string (today's shape, and forever a valid one) or an object
    `{"label": ..., "text": ...}` (issue #200). Every consumer -- the API
    serializer, exports, eval scripts -- should read signals through this one
    function so a shape change can't quietly desync how different parts of
    the app interpret a signal.

    Returns `(label, text)`. `label` is None whenever there isn't a usable one
    (plain string input, or an object with a missing/empty/non-string label)
    -- callers fall back to `text` alone in that case, exactly like an
    unlabelled signal reads today. Never raises: anything malformed degrades
    to a best-effort `text` with no label rather than blowing up a caller.
    """
    if isinstance(item, str):
        return None, item
    if isinstance(item, dict):
        text = item.get("text")
        if not isinstance(text, str):
            text = ""
        label = item.get("label")
        if isinstance(label, str):
            label = label.strip()
            if label:
                words = label.split()
                if len(words) > MAX_SIGNAL_LABEL_WORDS:
                    label = " ".join(words[:MAX_SIGNAL_LABEL_WORDS])
            else:
                label = None
        else:
            label = None
        return label, (text or label or "")
    # Not a string or dict (None, number, list...) -- degrade rather than raise.
    return None, ("" if item is None else str(item))


def _normalize_signal_list(items: Optional[list]) -> list:
    """Applies `normalize_signal` across a whole positive_signals/red_flags
    list, re-emitting each entry as `{"label", "text"}` when it has a real
    (now-trimmed) label, or as a plain string when it doesn't -- so
    already-well-formed input round-trips unchanged and only oversized/empty
    labels get fixed up. Called right after the model responds, same spot
    `_enforce_bucket_consistency` already fixes up other output, so a
    malformed label never reaches storage, let alone a raise."""
    if not items:
        return items or []
    normalized = []
    for item in items:
        label, text = normalize_signal(item)
        normalized.append({"label": label, "text": text} if label else text)
    return normalized


# Longest a model-supplied `traction` array may be (issue #221) -- the card
# row is a scannable chip strip, not another paragraph, so it's capped the
# same way `positive_signals`/`red_flags` labels are capped in length.
MAX_TRACTION_ITEMS = 4


def normalize_traction_list(items: Optional[list]) -> list:
    """Normalises the model's `traction` array (issue #221): each entry is a
    single evidenced metric exactly as the founder stated it ("$220K GMV",
    "550 vendors"). Trims to at most `MAX_TRACTION_ITEMS` entries and drops
    empty/non-string entries. Never raises -- read by both the assessor
    (`_enforce_bucket_consistency`, right after the model responds) and the
    API serializer (`AssessmentOut`, as a backstop for older rows/malformed
    data), so a malformed entry can never reach a client.

    Absent/None input normalises to `[]`, not `None` -- the card either has
    evidenced traction or it visibly has none; there's no third state."""
    if not items:
        return []
    normalized = [item.strip() for item in items if isinstance(item, str) and item.strip()]
    return normalized[:MAX_TRACTION_ITEMS]


def _enforce_bucket_consistency(result: dict) -> None:
    """Light guardrails on the model's pattern-based decision.

    The bucket is now the model's HOLISTIC, analogy-driven judgment (see the prompt).
    We deliberately do NOT recompute it from a score sum, and we do NOT apply a
    data-gap safety override — both of those mechanically suppressed REJECT and made
    the bucket a function of arithmetic rather than fit. We only:

    1. Validate the bucket is one of the three legal values (fall back to MAYBE — the
       human-review bucket — if the model returned something unexpected).
    2. Sync the draft_type / draft fields with the final bucket so a MAYBE never
       carries a stray draft and a YES/REJECT always has the right draft_type.
    """
    bucket = (result.get("bucket") or "").upper()
    if bucket not in ("YES", "MAYBE", "REJECT"):
        bucket = "MAYBE"
    result["bucket"] = bucket

    # Normalise each positive_signals/red_flags entry's optional {label, text}
    # shape (issue #200) -- trims an over-long label, drops an empty/malformed
    # one back to the plain-string form, never raises.
    result["positive_signals"] = _normalize_signal_list(result.get("positive_signals"))
    result["red_flags"] = _normalize_signal_list(result.get("red_flags"))
    result["traction"] = normalize_traction_list(result.get("traction"))

    # Draft type must match bucket
    if bucket == "YES":
        result["draft_type"] = "meeting_request"
    elif bucket == "REJECT":
        result["draft_type"] = "rejection"
    else:  # MAYBE
        result["draft_type"] = None
        result["draft_subject"] = None
        result["draft_body"] = None


DRAFT_REGEN_SYSTEM = """You are a senior investment associate at Raed Ventures.
Write a single email replying to an INBOUND lead, based on the target decision
(YES, MAYBE, REJECT). Every lead in this system applied / reached out to Raed
Ventures — we did not find them, discover them, or seek them out. This is a reply
to their application, written by a person, not an AI doing cold outreach — never
imply we came across, discovered, or were introduced to them.

The recipient is the lead's CRM contact — they may be a founder, an employee, or a
representative, so greet them by name but do NOT address them as "founder" or assign
them any title unless verified.

BANNED phrasing — never use these or close variants:
"I came across", "came across your company", "caught my eye", "caught our attention",
"I've been following", "we discovered", "reaching out because we noticed",
"stumbled upon", "on my radar".
BANNED hype adjectives:
"thrilled", "excited to see", "impressed by your incredible", "amazing", "incredible",
"blown away". Write plain, genuine sentences a real person would send.

Subject lines must be plain and non-salesy, no clickbait, no emoji — e.g. "Your
application to Raed Ventures" or "Thanks for applying to Raed Ventures"."""

DRAFT_REGEN_USER_TEMPLATE = """The investment team has manually decided this lead is **{bucket}**.
This decision is FINAL — your only job is to write the email that matches this decision.
Do NOT re-evaluate the company. Do NOT switch the decision based on the context below.

Company: {company_name}
Contact (email recipient — not necessarily the founder; greet by name, no assumed title): {founder_names}
Background context (for tone only, not for re-deciding): {summary}

{language_instruction}

Rules per bucket — you MUST follow these exactly:
- YES: draft_type MUST be "meeting_request". Short, plain, warm email, MAX 50 WORDS,
  no bullet points. Open by thanking them for applying to Raed Ventures. You may add
  ONE concrete, factual sentence about what the company does (plain fact only, never
  flattery — omit it entirely if it isn't clear from the context). Ask if they'd
  like to book a short call and include this Calendly link:
  {calendly_url}. Sign off as "Raed Ventures" — do NOT
  sign with an individual's name. Follow this shape:
    Hi {{name}},
    Thank you for applying to Raed Ventures. We had a look at {{company}} and we're
    interested to learn more about what you're building.
    Would you like to book a short call? {{calendly}}
    Best,
    Raed Ventures
- MAYBE: draft_type, draft_subject, draft_body MUST all be null. Do not write an email.
- REJECT: draft_type MUST be "rejection". Short, honest, respectful email,
  MAX 70 WORDS, no bullet points. Open by thanking them for applying to Raed
  Ventures. State plainly that it isn't a fit for Raed right now, on a FIT basis (stage,
  sector, or business-model type). Close politely and warmly, wishing them well —
  do NOT invite them to reach back out, reconnect, or keep us posted if things
  change; the pass should read as polite and final. IMPORTANT: Never cite lack of
  information or insufficient data as a reason — always use a fit-based reason
  (stage, sector focus, model type). Sign off as "Raed Ventures" — do NOT sign with
  an individual's name.{reasons_clause}

Return strict JSON:
{{
  "draft_type": "meeting_request" | "rejection" | null,
  "draft_subject": "..." | null,
  "draft_body": "..." | null
}}"""


PICK_LINKEDIN_SYSTEM = """You are a research assistant disambiguating a company's
official LinkedIn page from a candidate list. Be conservative: if no candidate
clearly matches the company described, return null. Do not guess."""

PICK_LINKEDIN_USER_TEMPLATE = """Company: {company_name}
Known contact(s) at the company: {founder_names}
Description: {description}
Region: {region}

Candidates (LinkedIn URLs found in search results):
{candidates_list}

Pick the single URL that most likely belongs to THIS company. Lean on founder
names and description for disambiguation. If multiple companies share the name
and none clearly match the context, return null.

Return strict JSON: {{"url": "<chosen URL>" | null}}"""


def pick_linkedin_url(
    company_name: str,
    founder_names: list,
    description: str,
    region: str,
    candidates: list,
) -> Any:
    """Ask DeepSeek to pick the right LinkedIn URL from a candidate list."""
    if not candidates:
        return None
    prompt = PICK_LINKEDIN_USER_TEMPLATE.format(
        company_name=company_name,
        founder_names=", ".join(founder_names) or "unknown",
        description=(description or "unknown")[:400],
        region=region or "unknown",
        candidates_list="\n".join(f"- {c}" for c in candidates),
    )
    try:
        response = _chat_completion(
            purpose="linkedin_pick",
            model=settings.deepseek_model,
            max_tokens=200,
            messages=[
                {"role": "system", "content": PICK_LINKEDIN_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            response_format={"type": "json_object"},
        )
        data = json.loads(response.choices[0].message.content)
        url = data.get("url")
        # Only accept URLs that were actually in the candidate list
        if url and url in candidates:
            return url
    except Exception as e:
        print(f"[pick_linkedin_url] failed: {e!r}")
    return None


# Fixed Copper "Unqualification Reasons" MultiSelect options (field id
# 244358, see COPPER_CF_UNQUAL_REASON_ID). The LLM must choose labels
# verbatim from this map — we map label -> id ourselves in
# generate_unqualification_reason, so an id that isn't in this dict can
# never reach Copper, however the model responds.
UNQUAL_REASON_OPTIONS: dict[str, int] = {
    "Founder(s)": 1529401,
    "Out of our stage": 367300,
    "Out of our region": 367301,
    "Lack of traction": 367302,
    "Dedication and focus": 367303,
    "Ownership structure": 367304,
    "Market size": 367305,
    "Business Model": 367306,
    "Regulations and Legislation": 367307,
    "Technology and IP": 367308,
    "Exit potential": 367309,
    "Conflict of interest": 367310,
    "Other": 367311,
}

# Reasons from UNQUAL_REASON_OPTIONS that are judgements about the PEOPLE
# involved rather than the business (issue #223). These must never become a
# sentence in an email the founder reads -- regenerate_draft silently drops
# them from the reasons it writes from, even when explicitly selected. They
# are still recorded verbatim (AssessmentCard.rejection_reasons) and still
# drive the Copper Unqualification Reasons field -- they just never reach the
# founder's inbox. Kept as a named constant, beside the option list it's
# carved out of, so the internal-only set is reviewable in one place.
INTERNAL_ONLY_REASONS: frozenset[str] = frozenset(
    {"Founder(s)", "Dedication and focus", "Ownership structure"}
)

UNQUAL_REASON_SYSTEM = """You are a senior investment analyst at Raed Ventures writing a short
internal CRM note explaining why a lead was passed on. This is NOT an email to the
founder — it is an internal record for the team's CRM, so be plain and factual.

Pick 1-3 reasons that best explain the pass, chosen ONLY from this exact list (use the
labels verbatim — never invent a new one): {labels}

Return strict JSON: {{"reasons": ["<label>", ...], "detail": "<internal note, plain
factual sentence(s), max ~300 characters, no greeting or sign-off>"}}"""

# Sent only when unqual_reason is routed to Reem (LLM_REEM_PURPOSES): Reem checks the reply against it server-side,
# so a label outside UNQUAL_REASON_OPTIONS, more than 3 labels or a detail over 300 chars comes back as an error and
# the call falls back to DeepSeek. Built from UNQUAL_REASON_OPTIONS, so the two cannot drift apart.
UNQUAL_REASON_REEM_SCHEMA: dict[str, Any] = {
    "name": "unqual_reason",
    "schema": {
        "type": "object",
        "properties": {
            "reasons": {
                "type": "array",
                "items": {"type": "string", "enum": list(UNQUAL_REASON_OPTIONS)},
                "minItems": 1,
                "maxItems": 3,
            },
            "detail": {"type": "string", "maxLength": 300},
        },
        "required": ["reasons", "detail"],
        "additionalProperties": False,
    },
}


def _check_unqual_reply(content: str) -> None:
    """Client-side twin of UNQUAL_REASON_REEM_SCHEMA for the Reem route: raises unless the reply is a JSON object
    with 1-3 labels, every one in UNQUAL_REASON_OPTIONS, and a text detail. A refused Reem reply falls back to
    DeepSeek (whose reply keeps today's lenient filter below)."""
    data = json.loads(content)
    if not isinstance(data, dict):
        raise ValueError("reply is not a JSON object")
    reasons = data.get("reasons")
    if not isinstance(reasons, list) or not 1 <= len(reasons) <= 3:
        raise ValueError("reasons must be a list of 1-3 labels")
    off = [r for r in reasons if not isinstance(r, str) or r not in UNQUAL_REASON_OPTIONS]
    if off:
        raise ValueError(f"labels outside the allow-list: {off!r}")
    if not isinstance(data.get("detail"), str):
        raise ValueError("detail must be text")


UNQUAL_REASON_USER_TEMPLATE = """Company: {company_name}
Decision: {bucket}
Assessment summary: {summary}
Red flags noted: {red_flags}

Return the JSON object described in your instructions."""


def generate_unqualification_reason(
    company_name: str,
    bucket: str,
    summary: Optional[str] = None,
    red_flags: Optional[list] = None,
    lead_id: Optional[str] = None,
) -> dict[str, Any]:
    """Best-effort: asks the LLM which fixed reason label(s) explain why a lead
    was unqualified, plus a short internal detail note. Feeds Copper's
    'Unqualification Reasons' (MultiSelect) + 'Unqualified Details' (Text)
    custom fields at archive/reject time — see copper_writer.archive_in_copper
    / reject_in_copper.

    Raises on any failure (empty API key, malformed response, etc.) by
    design — callers treat this as additive and must catch + swallow so a
    failed AI call never blocks the archive/reject write itself.
    """
    labels = list(UNQUAL_REASON_OPTIONS.keys())
    # red_flags entries may be plain strings or {label, text} objects (issue
    # #200) -- read every one through normalize_signal rather than assuming a
    # plain string, so a labelled flag doesn't crash this join.
    flag_texts = [text for _, text in (normalize_signal(f) for f in (red_flags or [])) if text]
    prompt = UNQUAL_REASON_USER_TEMPLATE.format(
        company_name=company_name or "",
        bucket=bucket,
        summary=summary or "(no summary available)",
        red_flags=", ".join(flag_texts) or "(none noted)",
    )
    response = _chat_completion(
        purpose="unqual_reason",
        lead_id=lead_id,
        model=settings.deepseek_model,
        max_tokens=300,
        temperature=0.0,
        messages=[
            {"role": "system", "content": UNQUAL_REASON_SYSTEM.format(labels=", ".join(labels))},
            {"role": "user", "content": prompt},
        ],
        response_format={"type": "json_object"},
        reem_schema=UNQUAL_REASON_REEM_SCHEMA,
        reem_no_web=True,
        reem_check=_check_unqual_reply,
    )
    data = json.loads(response.choices[0].message.content)
    reason_labels = data.get("reasons") or []
    reason_option_ids = [
        UNQUAL_REASON_OPTIONS[label] for label in reason_labels if label in UNQUAL_REASON_OPTIONS
    ]
    detail_text = (data.get("detail") or "").strip()[:300]
    return {"reason_option_ids": reason_option_ids, "detail_text": detail_text}


def resolve_unqualification_reason(
    *,
    rejection_reasons: Optional[list[str]],
    company_name: str,
    bucket: str,
    summary: Optional[str] = None,
    red_flags: Optional[list] = None,
    lead_id: Optional[str] = None,
) -> dict[str, Any]:
    """A human-selected `rejection_reasons` (issue #223 -- the partner picking
    reasons at draft-regeneration time, persisted on
    AssessmentCard.rejection_reasons) outranks the AI generator: map it
    straight to Copper option ids with no LLM call. Falls back to
    `generate_unqualification_reason` when nothing was human-selected, exactly
    as every archive/send path behaved before issue #223.

    Unlike the AI path, a human selection never raises -- there's no LLM call
    on this branch to fail -- so callers that wrap this in a best-effort
    try/except for the AI fallback keep working unchanged.
    """
    if rejection_reasons:
        reason_option_ids = [
            UNQUAL_REASON_OPTIONS[label] for label in rejection_reasons if label in UNQUAL_REASON_OPTIONS
        ]
        return {"reason_option_ids": reason_option_ids, "detail_text": None}
    return generate_unqualification_reason(
        company_name=company_name, bucket=bucket, summary=summary, red_flags=red_flags, lead_id=lead_id,
    )


def _rejection_reasons_clause(shareable_reasons: list[str]) -> str:
    """Builds the extra sentence appended to the REJECT bullet in
    DRAFT_REGEN_USER_TEMPLATE (issue #223) so the model works the partner's
    actual pass reason(s) into the email -- as ONE factual clause, not a
    critique, list, or piece of advice. Callers must pre-filter out
    INTERNAL_ONLY_REASONS; this function has no opinion on which reasons are
    shareable, it only renders whatever list it's handed."""
    if not shareable_reasons:
        return ""
    joined = ", ".join(shareable_reasons)
    return (
        f" The investment team's actual reason(s) for passing: {joined}. Work this "
        "into the email as exactly ONE factual clause explaining the pass -- not a "
        "critique, not a bulleted list, not advice -- staying within the word limit "
        "and tone above."
    )


def regenerate_draft(
    lead_data: dict,
    bucket: str,
    summary: str = "",
    owner_calendly: Optional[str] = None,
    owner_name: Optional[str] = None,
    lead_id: Optional[str] = None,
    reasons: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Produces a fresh draft email for a manually-set bucket. No re-assessment.

    `owner_calendly` is the lead owner's Calendly link (issue #84); omit to
    fall back to DEFAULT_CALENDLY_URL.

    `owner_name` is accepted for backward compatibility with callers but is
    no longer used: the draft signature always reads "Raed Ventures" with no
    individual name (issue #137) — the owner is still reachable via CC/Reply-To
    (issue #116), just not named in the body.

    `lead_data`'s `description` / `pitch_deck_text` (the applicant's original
    submission, not the AI-written `summary`) drive language detection — see
    `detect_applicant_language` (issue #92).

    `reasons` (issue #223) are the partner's selected pass reasons -- canonical
    `UNQUAL_REASON_OPTIONS` labels -- used only when bucket == "REJECT". Any
    label in `INTERNAL_ONLY_REASONS` (judgements about the people, never about
    the business) is dropped before it ever reaches the prompt: when only
    internal-only reasons were selected, the email is the unchanged generic
    rejection; when a mix was selected, the email is written from the
    shareable ones alone. Unknown labels are silently ignored (the API layer
    is responsible for rejecting those with a 400 before calling this).
    """
    if bucket not in ("YES", "MAYBE", "REJECT"):
        raise ValueError(f"bucket must be YES/MAYBE/REJECT, got {bucket!r}")

    effective_calendly = owner_calendly or DEFAULT_CALENDLY_URL

    reasons_clause = ""
    if bucket == "REJECT" and reasons:
        shareable_reasons = [
            r for r in reasons if r in UNQUAL_REASON_OPTIONS and r not in INTERNAL_ONLY_REASONS
        ]
        reasons_clause = _rejection_reasons_clause(shareable_reasons)

    prompt = DRAFT_REGEN_USER_TEMPLATE.format(
        calendly_url=effective_calendly,
        language_instruction=_language_instruction(lead_data),
        bucket=bucket,
        company_name=lead_data.get("company_name", ""),
        founder_names=", ".join(lead_data.get("founder_names") or []) or "N/A",
        summary=summary or "(no prior summary)",
        reasons_clause=reasons_clause,
    )
    response = _chat_completion(
        purpose="draft_regen",
        lead_id=lead_id,
        model=settings.deepseek_model,
        max_tokens=1024,
        messages=[
            {"role": "system", "content": DRAFT_REGEN_SYSTEM},
            {"role": "user", "content": prompt},
        ],
        response_format={"type": "json_object"},
    )
    result = json.loads(response.choices[0].message.content)
    # Defensive: enforce draft_type matches the requested bucket, regardless of LLM output.
    if bucket == "YES":
        result["draft_type"] = "meeting_request"
    elif bucket == "REJECT":
        result["draft_type"] = "rejection"
    else:  # MAYBE
        result["draft_type"] = None
        result["draft_subject"] = None
        result["draft_body"] = None
    return result


VERIFY_DECK_MATCH_SYSTEM = """You are verifying whether a pitch deck belongs to a specific company, before it is
auto-attached to that company's CRM lead. Attaching the wrong deck to the wrong lead is worse than not
attaching at all -- be conservative. Only say yes when the deck's actual content (company name, product,
sector, founders) clearly describes the named company, not merely because a filename looked similar. Two
different companies can have similar-sounding names (e.g. "Roboost" vs "Turbo Boost") -- treat those as a
mismatch unless the deck content itself confirms the named company.

Return strict JSON: {"is_match": true|false, "reasoning": "one short sentence"}"""

VERIFY_DECK_MATCH_USER_TEMPLATE = """Candidate company: {company_name}
Company description (from our CRM):
{company_context}

Pitch deck excerpt (extracted text from the candidate file):
{deck_excerpt}

Does this pitch deck belong to "{company_name}"? Judge strictly from whether the deck's content matches the
company description above -- ignore filename similarity entirely.

Return the JSON object described in your instructions."""


def verify_pitch_deck_match(
    company_name: str, company_context: str, deck_text: str, lead_id: Optional[str] = None
) -> bool:
    """Cheap LLM check: does this deck's content actually belong to this company?

    Used only by app.services.pitch_deck.verify_match_candidates for the
    near-miss/ambiguous filename-match tier (issue #74) -- never for the
    high-confidence exact/>=MATCH_THRESHOLD path, which stays LLM-free.
    Raises on failure (empty API key, malformed response, etc.) by design;
    callers must treat a failed verification as "not confirmed", never as a match.
    """
    prompt = VERIFY_DECK_MATCH_USER_TEMPLATE.format(
        company_name=company_name,
        company_context=company_context.strip() or "(no company description on file)",
        deck_excerpt=(deck_text or "")[:8_000],
    )
    response = _chat_completion(
        purpose="verify_deck",
        lead_id=lead_id,
        model=settings.deepseek_model,
        max_tokens=200,
        temperature=0.0,
        messages=[
            {"role": "system", "content": VERIFY_DECK_MATCH_SYSTEM},
            {"role": "user", "content": prompt},
        ],
        response_format={"type": "json_object"},
    )
    data = json.loads(response.choices[0].message.content)
    return data.get("is_match") is True


def generate_briefing(date_str: str, research_data: dict) -> dict[str, Any]:
    prompt = BRIEFING_USER_TEMPLATE.format(
        date=date_str,
        research_data=json.dumps(research_data, indent=2),
    )

    response = _chat_completion(
        purpose="briefing",
        model=settings.deepseek_model,
        max_tokens=8096,
        messages=[
            {"role": "system", "content": BRIEFING_SYSTEM},
            {"role": "user", "content": prompt},
        ],
        response_format={"type": "json_object"},
    )

    return json.loads(response.choices[0].message.content)
