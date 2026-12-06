"""
raed-deckless-1206: what the assessor reads for a deck-less lead.

Before: an info@ lead's founder email lived only in Copper's "Company
description" custom field (536851) and the lead had no website, so the
assessor saw an empty description and scored on the Source-detail subject
line alone (or parked the lead). Now app.services.lead_context feeds it the
founder's message (labelled as their unverified words) and a website taken
from the sender's domain, and bulk_reassess fingerprints the same inputs.
"""
from __future__ import annotations
import asyncio
import uuid
from types import SimpleNamespace

from app.services import bulk_reassess, lead_context
from app.services.bulk_reassess import compute_fingerprint
from app.tasks import assess_lead

from tests.test_assess_lead_awaiting_deck import _FakeSession, _boom

EMAIL_BODY = (
    "Hi Raed team, we are Acme Freight. We run a pallet-freight booking app for SMEs "
    "in Riyadh; 40 shippers use it weekly. Pre-seed, raising $500K."
)


def _raw(email="sara@acmefreight.sa", body=EMAIL_BODY, source="Emailed info@raed.vc: Acme Freight intro"):
    cfs = [{"custom_field_definition_id": 244394, "value": source}]
    if body is not None:
        cfs.append({"custom_field_definition_id": 536851, "value": body})
    return {"recipient_email": email, "custom_fields": cfs}


def _lead(description=None, website=None, raw=None, pitch_deck_text=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        status="pending",
        pitch_deck_text=pitch_deck_text,
        company_linkedin_url="https://linkedin.com/company/acme",
        company_name="Acme Freight",
        website=website,
        description=description,
        stage=None,
        region=None,
        founder_names=["Sara"],
        linkedin_urls=None,
        copper_id="1",
        raw_copper_data=raw if raw is not None else _raw(),
        owner_email=None,
        assessment_attempts=0,
        deck_promotion_count=0,
    )


# ---- lead_context ---------------------------------------------------------

def test_founder_message_is_read_from_company_description_field():
    assert lead_context.founder_message(_lead()) == EMAIL_BODY
    assert lead_context.founder_message(_lead(raw=_raw(body=None))) == ""


def test_website_from_sender_domain_only_when_it_identifies_the_company():
    assert lead_context.effective_website(_lead()) == ("https://acmefreight.sa", True)
    assert lead_context.effective_website(_lead(website="https://acme.io")) == ("https://acme.io", False)
    assert lead_context.effective_website(_lead(raw=_raw(email="sara@gmail.com"))) == (None, False)
    assert lead_context.effective_website(_lead(raw=_raw(email="analyst@raed.vc"))) == (None, False)
    assert lead_context.effective_website(_lead(raw=_raw(email="nonsense"))) == (None, False)
    assert lead_context.effective_website(_lead(raw={})) == (None, False)


def test_assessment_description_labels_each_part_and_cuts_nothing():
    d = lead_context.assessment_description(_lead(description="Profile drafted by Raed AI."))
    assert d.startswith("CRM description:\nProfile drafted by Raed AI.")
    assert "Founder's own message to Raed" in d and "their words, not verified" in d
    assert EMAIL_BODY in d
    assert "https://acmefreight.sa is the domain the founder emailed from" in d

    # Description only, no custom field, own website: unchanged, no labels.
    plain = _lead(description="A deep-tech startup.", website="https://x.io", raw={"custom_fields": []})
    assert lead_context.assessment_description(plain) == "A deep-tech startup."

    # The message already carried inside details is not sent twice.
    dup = _lead(description="intro\n" + EMAIL_BODY, website="https://x.io")
    assert lead_context.assessment_description(dup).count(EMAIL_BODY) == 1


# ---- assess_lead._run -------------------------------------------------------

def _stub_scoring(monkeypatch, seen):
    monkeypatch.setattr(assess_lead.research, "scrape_linkedin_from_website", lambda w: None)
    monkeypatch.setattr(assess_lead.research, "find_linkedin_via_llm_search", lambda **k: None)

    def _research(lead_data):
        seen["research_lead_data"] = dict(lead_data)
        return {}

    monkeypatch.setattr(assess_lead.research, "research_company", _research)

    def _assess(lead_data, research_data, **kwargs):
        seen["lead_data"] = dict(lead_data)
        seen["research_data"] = dict(research_data)
        return {
            "bucket": "MAYBE", "confidence_score": 40, "summary": "s", "positive_signals": [],
            "red_flags": [], "data_gaps": [], "scoring_breakdown": {}, "draft_subject": None,
            "draft_body": None, "draft_type": None, "research_sources": [], "precedents_cited": [],
        }

    monkeypatch.setattr(assess_lead.claude_agent, "assess_lead", _assess)
    import app.services.feedback_patterns as feedback_patterns

    async def _ex(*_a, **_k):
        return []

    monkeypatch.setattr(feedback_patterns, "retrieve_labeled_exemplars", _ex)


def test_deckless_email_lead_is_scored_on_the_founders_message_and_sender_site(monkeypatch):
    lead = _lead()  # details empty, no website: exactly the info@ shape
    session = _FakeSession(lead)
    monkeypatch.setattr(assess_lead, "CelerySessionLocal", lambda: session)
    scraped = {}

    def _scrape(website):
        scraped["url"] = website
        return "Acme Freight: book pallet freight in Riyadh. " * 3

    monkeypatch.setattr(assess_lead.research, "scrape_website_content", _scrape)
    seen = {}
    _stub_scoring(monkeypatch, seen)

    result = asyncio.run(assess_lead._run(str(lead.id)))

    assert result["bucket"] == "MAYBE"
    assert scraped["url"] == "https://acmefreight.sa"
    assert EMAIL_BODY in seen["lead_data"]["description"]
    assert seen["lead_data"]["website"] == "https://acmefreight.sa"
    assert seen["research_lead_data"]["website"] == "https://acmefreight.sa"
    assert "company_website_content" in seen["research_data"]
    # The stored lead itself is not rewritten.
    assert lead.description is None and lead.website is None


def test_before_this_change_the_same_lead_had_no_description(monkeypatch):
    """Guard against a regression to lead.description-only: the assessor must
    never receive an empty description when 536851 holds the founder's email."""
    lead = _lead(raw=_raw(email="sara@gmail.com"))  # free mail: no site to scrape
    session = _FakeSession(lead)
    monkeypatch.setattr(assess_lead, "CelerySessionLocal", lambda: session)
    monkeypatch.setattr(assess_lead.research, "scrape_website_content", _boom)
    seen = {}
    _stub_scoring(monkeypatch, seen)

    asyncio.run(assess_lead._run(str(lead.id)))

    assert seen["lead_data"]["description"]
    assert EMAIL_BODY in seen["lead_data"]["description"]
    assert seen["lead_data"]["website"] is None


def test_card_fingerprint_matches_bulk_reassess_fingerprint(monkeypatch):
    lead = _lead()
    session = _FakeSession(lead)
    monkeypatch.setattr(assess_lead, "CelerySessionLocal", lambda: session)
    site = "Acme Freight: book pallet freight in Riyadh. " * 3
    monkeypatch.setattr(assess_lead.research, "scrape_website_content", lambda w: site)
    _stub_scoring(monkeypatch, {})

    asyncio.run(assess_lead._run(str(lead.id)))

    from app.models.assessment import AssessmentCard
    card = [o for o in session.added if isinstance(o, AssessmentCard)][0]
    expected = compute_fingerprint(lead.company_name, lead_context.assessment_description(lead), None, site)
    assert card.input_fingerprint == expected

    # bulk_reassess scrapes the same derived site and reports "unchanged".
    monkeypatch.setattr(bulk_reassess.research, "scrape_website_content", lambda w: site if w == "https://acmefreight.sa" else "")
    lead.assessment = card
    changed = asyncio.run(bulk_reassess.classify([lead]))
    assert changed[lead.id] is False
