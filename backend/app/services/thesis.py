"""
What Raed invests in, in one place (Khalid, 2026-12-08: not only deep tech, not
only fintech and B2B SaaS -- "it should be more than that").

WHAT_WE_BACK is word for word the same text raed-ai screens inbound email and
applications with (src/lib/thesis.ts). Until now the two tools disagreed: this
one rejected "commodity SaaS" and marketplaces for lacking deep tech while the
other called them in scope. tests/test_thesis.py pins a hash of the text; when
you change it here, make the same change there.
"""
from __future__ import annotations

import re

WHAT_WE_BACK = """WHAT WE BACK
  Technology companies in ANY sector. The sector is never a reason to decline,
  and neither is the business model: software and SaaS, marketplaces, consumer
  apps, commerce, financial services, AI, infrastructure, hardware and deep tech
  are all in scope. What matters is that technology is what lets the business
  scale, the founders are strong, the market is big enough, and there is an edge
  that can grow.
  The portfolio already spans fintech, enterprise software, e-commerce,
  logistics, B2B marketplaces, entertainment, AI, proptech, automotive,
  construction, education and transport. Those are examples, not a list to
  match: judge a company in a sector we have never backed on the same terms.
  Deep technology and patents are a plus, never a requirement. The edge can just
  as well be distribution, network effects, a regulatory licence, proprietary
  data, deep local knowledge, or execution that shows in real traction.

WHAT WE DO NOT BACK
  Businesses that technology does not scale: ordinary retail and physical goods,
  services and consultancies, agencies, events and experiences, property
  development, and pure content or media. A technology company that SERVES one
  of those industries is in scope."""


# Past reasons that only say "wrong sector or model" under the old, narrower
# thesis. They stay in the database as history, but they must not teach the
# assessor or come back as one-click chips.
_RETIRED = re.compile(
    r"^\W*(it'?s |is |isn'?t |is not |not |no |lacks? )*(a |any |real |enough |really )*"
    r"(deep[ -]?tech(nology)?( enough)?( / wrong model)?|marketplace( model)?)\W*$",
    re.IGNORECASE,
)


def is_retired_reason(reason: str | None) -> bool:
    return bool(reason and _RETIRED.match(reason.strip()))
