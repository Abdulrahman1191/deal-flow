from __future__ import annotations
"""
What the assessor reads about a lead besides its deck (raed-deckless-1206).

Two gaps made deck-less email leads close to undecidable:

1. The founder's own message never reached the assessor. raed-ai's info@
   intake (raed-ai 5a5aee2, 2026-10-08) writes the email body VERBATIM into
   Copper's "Company description" custom field (536851) and leaves the lead's
   standard `details` empty. map_copper_lead fills `lead.description` from
   `details` only, so the assessor saw an empty description and fell back to
   the Source-detail subject line (cut to 120 characters by raed-ai). Only the
   deck matcher read 536851 (pitch_deck._company_context).

2. Email leads carry no website, so the #144 site scrape never ran for them,
   even when the founder wrote from their company's own domain.

Both are fixed here, in one place, so assess_lead._run and bulk_reassess's
input fingerprint can never disagree about what the assessor reads.

Nothing here invents a fact. The founder's message is labelled as their own
unverified words, and a website taken from the sender's address is labelled as
such: it is where they wrote from, not a site they named.
"""
from typing import Optional

from app.config import settings
from app.models.lead import Lead
from app.services.pitch_deck import _copper_company_description

_FOUNDER_MESSAGE_HEADER = (
    "Founder's own message to Raed (from the CRM 'Company description' field; "
    "their words, not verified):"
)
_CRM_DESCRIPTION_HEADER = "CRM description:"


def founder_message(lead: Lead) -> str:
    """Copper's "Company description" custom field: for info@ leads, the
    founder's email body verbatim. "" when unset."""
    return _copper_company_description(lead)


def _generic_domains() -> set[str]:
    return {
        d.strip().lower()
        for d in (settings.drive_generic_sender_domains or "").split(",")
        if d.strip()
    }


def _own_domains() -> set[str]:
    """Raed's own mail domains: a lead whose contact address is on one of these
    is an internal hand-off, not the company's site."""
    own = {"raed.vc"}
    inbox = (settings.application_inbox_email or "").strip().lower()
    if "@" in inbox:
        own.add(inbox.rsplit("@", 1)[1])
    return own


def sender_domain(lead: Lead) -> Optional[str]:
    """The domain of the lead's contact email, or None when there is none or
    it identifies nothing (free mail, Raed's own)."""
    raw = getattr(lead, "raw_copper_data", None) or {}
    email = str(raw.get("recipient_email") or "").strip().lower()
    if "@" not in email:
        return None
    domain = email.rsplit("@", 1)[1].strip().strip(".")
    if not domain or "." not in domain:
        return None
    if domain in _generic_domains() or domain in _own_domains():
        return None
    return domain


def effective_website(lead: Lead) -> tuple[Optional[str], bool]:
    """(website, derived). The lead's own website when Copper has one;
    otherwise https://<sender domain> with derived=True; else (None, False)."""
    if lead.website:
        return lead.website, False
    domain = sender_domain(lead)
    if domain:
        return f"https://{domain}", True
    return None, False


def assessment_description(lead: Lead) -> str:
    """The description the assessor reads: the CRM description plus the
    founder's own message, each labelled, plus a note when the website was
    taken from the sender's address. Neither text is cut."""
    parts: list[str] = []
    crm = (lead.description or "").strip()
    message = founder_message(lead)
    if crm and message and message in crm:
        message = ""  # already carried in full; don't send it twice
    if crm:
        parts.append(f"{_CRM_DESCRIPTION_HEADER}\n{crm}" if message else crm)
    if message:
        parts.append(f"{_FOUNDER_MESSAGE_HEADER}\n{message}")
    website, derived = effective_website(lead)
    if website and derived:
        parts.append(
            f"Website note: {website} is the domain the founder emailed from; "
            "they did not name it as the company's site."
        )
    return "\n\n".join(parts)
