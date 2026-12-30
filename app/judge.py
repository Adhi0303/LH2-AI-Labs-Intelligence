"""Turns LLM ratings into a verdict. Pure functions: no network, no database, no LLM.

The LLM proposes ratings and quotes. This module checks the quotes against stored text and
applies the rules, so a persuasive answer (or an injected instruction) cannot buy a verdict.
"""

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.models import Claim, Judgment, Signal

STRONG, POTENTIAL = "STRONG", "POTENTIAL"
LOW, INSUFFICIENT = "LOW", "INSUFFICIENT EVIDENCE"
DIMENSIONS = ("domain_alignment", "private_data", "uniqueness_scale", "timing")


# A quote offered as proof of ownership or licensing must actually talk about it.
OWNERSHIP_TERMS = re.compile(
    r"\bown(s|ed|er|ers|ership)?\b|\brights?\b|\btitle\b|propert(y|ies)|belongs?|licen[sc]|"
    r"data (controller|processor|fiduciary)|on behalf of|proprietary (data|dataset)",
    re.I,
)
# "May use anonymized data to improve our services" is common and is NOT a right to license it to others.
LICENSING_TERMS = re.compile(
    r"(?=.*\b(data|information|content|recordings|outputs?)\b)"
    r"(?=.*(\bsub-?licen[sc]|\bany (\w+ ){0,3}purposes?\b|commerciali[sz]|\bsell\b|"
    r"\b(company|we)\b.{0,40}\bowns?\b|\bowned by\b|(sole|exclusive) (\w+ ){0,2}property))",
    re.I | re.S,
)
# Owning software or trademarks is not owning data.
DATA_ASSET = re.compile(
    r"\b(data(sets?|bases?)?|information|content|record(s|ings?)|outputs?|images?|scans?)\b", re.I
)
# "We do not sell your data" contains the right words but says the opposite.
REFUSAL = re.compile(
    r"(\b(not|never|nor|cannot|without)\b|n[’']t\b).{0,80}"
    r"\b(sell|sold|rent|use[ds]?|(sub-?)?licen[sc]\w*|disclos\w*|shar(e|ed|ing)|transfer\w*|modify)\b|"
    r"non-?sub-?licen|purposes? (other than|that (infring|violat))|unauthori[sz]ed purpose|\bopt.?out\b|"
    r"\bno sale\b",
    re.I | re.S,
)
PARTNERSHIP_NEWS = re.compile(
    r"\bdata(sets?)?\b|partner|collaborat|licen[sc]|alliance|letter of intent|\bloi\b|teams up|joins hands",
    re.I,
)
ROUTINE_NEWS = re.compile(
    r"\bappoint|\bhires?\b|\bnames\b.{0,40}\b(ceo|cto|cfo|vp|head)\b|\baward|\bvs\b", re.I
)


@dataclass
class Result:
    verdict: str
    score: int
    confidence: int
    ownership: str
    dimensions: dict = field(default_factory=dict)
    claims: list = field(default_factory=list)
    ownership_claim: dict | None = None
    licensing_claim: dict | None = None
    rejected_quotes: int = 0
    notes: list = field(default_factory=list)


def normalize(text: str) -> str:
    """Lowercase words only, so line breaks and punctuation style do not matter but every word does."""
    return re.sub(r"[\W_]+", " ", unicodedata.normalize("NFKC", text).lower()).strip()


def quote_exists(quote: str, text: str) -> bool:
    cleaned = normalize(quote)
    return len(cleaned) >= 10 and f" {cleaned} " in f" {normalize(text)} "


GENERIC_NAME_WORDS = set(
    "the and inc ltd llp pvt private limited company group india technologies labs".split()
)


def name_on_site(company: str, signals: list[Signal]) -> bool:
    """Do the website's pages or address contain any distinctive word of the company's name?"""
    pages = [s for s in signals if s.source_type == "website" and s.status == "ok"]
    words = [w for w in normalize(company).split() if len(w) >= 3 and w not in GENERIC_NAME_WORDS]
    text = normalize(" ".join(f"{s.url} {s.text}" for s in pages))
    return not words or not text or any(w in text for w in words)


def _recent(signal: Signal, now: datetime) -> bool:
    return bool(signal.published_at) and now - timedelta(days=365) <= signal.published_at <= now + timedelta(
        days=1
    )


def evaluate(
    judgment: Judgment, signals: list[Signal], now: datetime | None = None, company: str = ""
) -> Result:
    now = now or datetime.now(UTC)
    readable = {s.ref: s for s in signals if s.status == "ok"}
    notes: list[str] = []
    rejected = 0

    def verify(claim: Claim | None) -> dict | None:
        nonlocal rejected
        if claim is None:
            return None
        signal = readable.get(claim.signal_id)
        if signal is None or not quote_exists(claim.quote, signal.text):
            rejected += 1
            return None
        return {
            **claim.model_dump(),
            "url": signal.url,
            "source_type": signal.source_type,
            "publisher": signal.publisher,
            "published_at": signal.published_at.date().isoformat() if signal.published_at else None,
        }

    # 1. Keep only claims whose quote really appears in the source.
    dimensions, claims = {}, []
    for name in DIMENSIONS:
        proposed = getattr(judgment, name)
        verified = [c for c in map(verify, proposed.claims) if c]
        rating = proposed.rating
        if rating > 1 and not verified:
            rating = 1
            notes.append(f"{name}: capped at 1, no verified quote")
        if name == "timing" and rating > 1:
            events = [
                c["quote"]
                for c in verified
                if _recent(readable[c["signal_id"]], now) and not ROUTINE_NEWS.search(c["quote"])
            ]
            if not events:
                rating = 1
                notes.append("timing: capped at 1, no significant event dated within 12 months")
            elif rating == 3 and not any(PARTNERSHIP_NEWS.search(q) for q in events):
                rating = 2
                notes.append("timing: capped at 2, the event is not about data or partnerships")
        if (
            name == "uniqueness_scale"
            and rating == 3
            and not any(re.search(r"\d", c["quote"]) for c in verified)
        ):
            rating = 2
            notes.append("uniqueness_scale: capped at 2, no stated scale")
        dimensions[name] = {"rating": rating, "proposed": proposed.rating, "reason": proposed.reason}
        claims += [{**c, "dimension": name} for c in verified]

    # 2. Ownership and licensing rights each need a quote from the company's own site that states them.
    def proves(claim: dict | None, wording: re.Pattern) -> bool:
        return bool(claim and claim["source_type"] == "website" and wording.search(claim["quote"]))

    proposed_ownership = ownership = judgment.ownership.classification
    ownership_claim = verify(judgment.ownership.claim) if ownership != "UNKNOWN" else None
    names_data = ownership != "COMPANY_OWNED" or proves(ownership_claim, DATA_ASSET)
    if ownership != "UNKNOWN" and not (proves(ownership_claim, OWNERSHIP_TERMS) and names_data):
        ownership, ownership_claim = "UNKNOWN", None
    rights = verify(judgment.ownership.licensing_rights_claim)
    if not proves(rights, LICENSING_TERMS) or REFUSAL.search(rights["quote"]):
        rights = None
    if rights and ownership != "COMPANY_OWNED":
        ownership = "MIXED"  # others may own the raw data, but the company holds quoted rights over it
    if ownership == "UNKNOWN" and proposed_ownership != "UNKNOWN":
        notes.append(f"ownership: {proposed_ownership} changed to UNKNOWN, no quote that states it")

    # 3. Confidence measures evidence, not how good the company looks.
    everything = claims + [c for c in (ownership_claim, rights) if c]
    quotes = {normalize(c["quote"]) for c in everything}  # the same words count once, wherever they appear
    pages = sum(s.source_type == "website" for s in readable.values())
    # Only news counts as independent, one point per publisher. The website and GitHub are the company's own.
    independent = {c["publisher"] or c["url"] for c in everything if c["source_type"] == "news"}
    conflicts = [c for c in judgment.conflicts if len({i for i in c.signal_ids if i in readable}) >= 2]

    confidence = 30 if pages >= 2 else 15 if pages == 1 else 0
    confidence += min(30, 15 * len(independent))
    confidence += min(20, 4 * len(quotes))
    confidence += 10 if any(_recent(readable[c["signal_id"]], now) for c in everything) else 0
    confidence += 10 if ownership_claim or rights else 0
    confidence -= 15 if conflicts else 0
    confidence -= min(15, 5 * rejected)
    if ownership == "UNKNOWN":
        confidence = min(confidence, 70)
    if not independent:
        confidence = min(confidence, 60)
    identity = judgment.identity_match
    if identity == "yes" and not name_on_site(company, signals):
        identity = "unclear"
    if identity == "unclear":
        confidence = min(confidence, 50)
        notes.append("confidence: capped at 50, not certain this website belongs to the company")
    confidence = max(0, min(95, confidence))  # public pages alone never make anything certain

    # 4. Verdict: first matching rule wins.
    score = sum(d["rating"] for d in dimensions.values())
    alignment, private = dimensions["domain_alignment"]["rating"], dimensions["private_data"]["rating"]
    may_license = ownership == "COMPANY_OWNED" or (ownership == "MIXED" and rights is not None)
    if identity == "no":
        verdict = INSUFFICIENT
        notes.append("the website does not appear to belong to this company")
    elif confidence < 30 or (pages == 0 and len(independent) < 2):
        verdict = INSUFFICIENT
    elif alignment == 0 or private == 0 or score < 6:
        verdict = LOW
    elif score >= 9 and alignment >= 2 and private >= 2 and confidence >= 60 and may_license:
        verdict = STRONG
    else:
        verdict = POTENTIAL
        if score >= 9 and not may_license:
            notes.append("not STRONG: no evidence that the company may license this data")

    return Result(
        verdict=verdict,
        score=score,
        confidence=confidence,
        ownership=ownership,
        dimensions=dimensions,
        claims=claims,
        ownership_claim=ownership_claim,
        licensing_claim=rights,
        rejected_quotes=rejected,
        notes=notes,
    )
