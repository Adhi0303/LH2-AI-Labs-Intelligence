"""Shared data shapes. `Judgment` is exactly what the LLM must return."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


@dataclass
class Signal:
    source_type: str  # website | news | github
    status: str  # ok | not_found | blocked | error
    url: str = ""
    kind: str = ""  # home, terms, about, headline...
    text: str = ""
    published_at: datetime | None = None
    publisher: str = ""  # who published it, for news
    ref: str = ""  # S1, S2... used by the LLM to cite evidence


class Claim(BaseModel):
    signal_id: str
    quote: str
    statement: str
    type: Literal["FACT", "INFERENCE"]


class QuoteFix(BaseModel):
    index: int
    signal_id: str = ""
    quote: str | None = None


class QuoteFixes(BaseModel):
    """The answer when the LLM is asked to copy inexact quotes again."""

    fixes: list[QuoteFix]


class Dimension(BaseModel):
    rating: int = Field(ge=0, le=3)
    reason: str
    claims: list[Claim] = []


class Ownership(BaseModel):
    classification: Literal["COMPANY_OWNED", "CUSTOMER_OWNED", "MIXED", "UNKNOWN"]
    reason: str
    claim: Claim | None = None
    licensing_rights_claim: Claim | None = None


class Conflict(BaseModel):
    description: str
    signal_ids: list[str]


class Judgment(BaseModel):
    identity_match: Literal["yes", "no", "unclear"]
    company_does: str
    domain: Literal["Code", "Company Operations", "Medical", "Audio", "Finance/Legal", "None"]
    data_asset: str
    domain_alignment: Dimension
    private_data: Dimension
    uniqueness_scale: Dimension
    timing: Dimension
    ownership: Ownership
    conflicts: list[Conflict] = []
    biggest_risk: str
    unknowns: list[str] = []
    follow_up_question: str
    reasoning: str
