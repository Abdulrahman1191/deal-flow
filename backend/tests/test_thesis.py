import asyncio
import hashlib
from types import SimpleNamespace

import pytest

from app.services import claude_agent, feedback_patterns
from app.services.thesis import WHAT_WE_BACK, is_retired_reason


def test_text_is_the_same_as_raed_ai():
    # raed-ai's scripts/test-thesis.ts pins the same hash. Change both or neither.
    assert hashlib.sha256(WHAT_WE_BACK.encode()).hexdigest() == "885b27872c5db88cca09428b2ddee802f132eeff61d3c32ea7f8f5f16272f7a9"


def test_both_prompts_carry_the_thesis_and_no_old_gate():
    assert WHAT_WE_BACK in claude_agent.ASSESS_SYSTEM
    assert WHAT_WE_BACK in claude_agent.BRIEFING_SYSTEM
    everything = claude_agent.ASSESS_SYSTEM + claude_agent.ASSESS_USER_TEMPLATE + claude_agent.BRIEFING_SYSTEM + claude_agent.NO_DECK_GUIDANCE
    for old in ("commodity SaaS", "basic SaaS", "no genuine deep tech", "deep_tech", "strong_ip", "model_fit"):
        assert old not in everything


@pytest.mark.parametrize("r", ["No deep tech", "Not deep tech / wrong model", "Marketplace model", "not deep tech", "Not deep tech enough", "isn't deep tech.", "Not a deep-tech"])
def test_retired(r):
    assert is_retired_reason(r)


@pytest.mark.parametrize("r", [None, "", "Weak founder", "No moat / easily copied", "Deep tech but the team left", "Marketplace with no supply side", "Not MENA", "Other"])
def test_still_counts(r):
    assert not is_retired_reason(r)


def _row(lead, tags, note=None):
    return (SimpleNamespace(lead_id=lead, trigger="override", ai_summary="freight logistics platform", deck_excerpt="", ai_bucket="MAYBE",
                            human_bucket="REJECT", human_reason=note, human_reason_tags=tags), f"co{lead}")


def test_old_thesis_verdicts_no_longer_teach():
    rows = [_row(1, ["No deep tech"]), _row(2, ["No deep tech", "Weak founder"]), _row(3, ["Other"], "not deep tech"), _row(4, None), _row(5, ["No deep tech", "Other"], "Founder left")]

    class Db:
        async def execute(self, _):
            return SimpleNamespace(all=lambda: rows)

    got = {e["company"]: e for e in asyncio.run(feedback_patterns.retrieve_labeled_exemplars(Db(), "freight logistics platform", k=9))}
    assert set(got) == {"co2", "co4", "co5"}
    assert got["co2"]["reason_tags"] == ["Weak founder"]
    assert got["co5"]["reason"] == "Founder left"
