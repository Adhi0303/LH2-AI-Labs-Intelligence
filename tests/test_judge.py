from datetime import UTC, datetime, timedelta

import pytest
from conftest import claim, make_judgment, make_signals

from app import judge
from app.models import Signal


def evaluate(signals=None, **changes):
    return judge.evaluate(make_judgment(**changes), signals or make_signals())


def test_strong_when_evidence_and_ownership_support_it():
    result = evaluate()
    assert (result.verdict, result.score, result.ownership) == (judge.STRONG, 11, "COMPANY_OWNED")
    assert result.confidence >= 60 and result.rejected_quotes == 0


def test_clear_poor_fit_is_low():
    none = {"rating": 0, "reason": "retail shop", "claims": []}
    result = evaluate(
        domain="None", domain_alignment=none, private_data=none, uniqueness_scale=none, timing=none
    )
    assert result.verdict == judge.LOW


def test_customer_owned_data_can_never_be_strong():
    ownership = {
        "classification": "CUSTOMER_OWNED",
        "reason": "r",
        "claim": claim("S2", "Customer retains all rights"),
    }
    result = evaluate(ownership=ownership)
    assert result.score == 11
    assert (result.verdict, result.ownership) == (judge.POTENTIAL, "CUSTOMER_OWNED")


def test_mixed_ownership_needs_quoted_licensing_rights():
    mixed = {"classification": "MIXED", "reason": "r", "claim": claim("S2", "Customer retains all rights")}
    assert evaluate(ownership=mixed).verdict == judge.POTENTIAL
    mixed["licensing_rights_claim"] = claim("S2", "The Company owns all recordings it collects")
    assert evaluate(ownership=mixed).verdict == judge.STRONG


def test_unknown_ownership_blocks_strong_and_limits_confidence():
    result = evaluate(ownership={"classification": "UNKNOWN", "reason": "not stated"})
    assert result.verdict == judge.POTENTIAL
    assert result.confidence <= 70


def test_ownership_without_a_real_quote_becomes_unknown():
    made_up = {
        "classification": "COMPANY_OWNED",
        "reason": "r",
        "claim": claim("S2", "We own all patient data forever"),
    }
    result = evaluate(ownership=made_up)
    assert (result.ownership, result.verdict, result.rejected_quotes) == ("UNKNOWN", judge.POTENTIAL, 1)


def test_licensing_right_must_be_quoted_and_relevant():
    base = {
        "classification": "CUSTOMER_OWNED",
        "reason": "r",
        "claim": claim("S2", "Customer retains all rights"),
    }
    irrelevant = evaluate(
        ownership=base | {"licensing_rights_claim": claim("S1", "recordings from 3,000 hospitals")}
    )
    assert (irrelevant.ownership, irrelevant.verdict) == ("CUSTOMER_OWNED", judge.POTENTIAL)
    quoted = evaluate(ownership=base | {"licensing_rights_claim": claim("S2", "Company owns all recordings")})
    assert (quoted.ownership, quoted.verdict) == ("MIXED", judge.STRONG)
    assert quoted.licensing_claim["url"] == "https://acme.com/terms"


def test_ownership_quote_must_be_about_ownership():
    irrelevant = {
        "classification": "CUSTOMER_OWNED",
        "reason": "r",
        "claim": claim("S1", "recordings from 3,000 hospitals"),
    }
    result = evaluate(ownership=irrelevant)
    assert (result.ownership, result.ownership_claim) == ("UNKNOWN", None)


def test_ownership_cannot_rest_on_a_headline():
    headline = {
        "classification": "COMPANY_OWNED",
        "reason": "r",
        "claim": claim("S3", "Acme raises $20 million"),
    }
    assert evaluate(ownership=headline).ownership == "UNKNOWN"


def test_invented_quotes_are_dropped_and_cap_the_rating():
    fake = {"rating": 3, "reason": "r", "claims": [claim("S1", "We hold 900 petabytes of data")]}
    result = evaluate(private_data=fake)
    assert result.dimensions["private_data"]["rating"] == 1
    assert all("petabytes" not in c["quote"] for c in result.claims)
    assert result.confidence < evaluate().confidence


def test_quote_from_a_source_that_does_not_exist_is_dropped():
    assert (
        evaluate(
            private_data={"rating": 2, "reason": "r", "claims": [claim("S99", "label every recording")]}
        ).rejected_quotes
        == 1
    )


def test_quote_check_ignores_case_spacing_and_curly_quotes():
    assert judge.quote_exists("we don't  SELL data", "Honestly, we don’t sell\ndata here.")
    assert judge.quote_exists("50M+ developers worldwide", "50M+\n- Developers, worldwide")
    assert not judge.quote_exists("we sell customer data", "We never sell customer data")
    assert not judge.quote_exists("data", "data data data")  # too short to prove anything


def test_insufficient_evidence_when_little_can_be_read():
    thin = [
        Signal(
            "website", "ok", "https://acme.com/", "home", "Coming soon. We are building something.", ref="S1"
        )
    ]
    empty = {"rating": 0, "reason": "nothing", "claims": []}
    result = evaluate(
        thin, domain_alignment=empty, private_data=empty, uniqueness_scale=empty, timing=empty,
        ownership={"classification": "UNKNOWN", "reason": "r"},
    )  # fmt: skip
    assert result.verdict == judge.INSUFFICIENT


def test_insufficient_evidence_when_website_is_down():
    assert evaluate(make_signals(without=("S1", "S2"))).verdict == judge.INSUFFICIENT


def test_wrong_website_is_insufficient_evidence():
    assert evaluate(identity_match="no").verdict == judge.INSUFFICIENT


def test_conflicting_sources_lower_confidence():
    conflict = [{"description": "Sources disagree on scale", "signal_ids": ["S1", "S3"]}]
    assert evaluate(conflicts=conflict).confidence == evaluate().confidence - 15


def test_old_news_cannot_support_good_timing():
    signals = make_signals()
    signals[2].published_at = datetime.now(UTC) - timedelta(days=500)
    assert evaluate(signals).dimensions["timing"]["rating"] == 1


def test_top_scale_rating_needs_a_number():
    vague = {"rating": 3, "reason": "r", "claims": [claim("S1", "Our cardiologists label every recording")]}
    assert evaluate(uniqueness_scale=vague).dimensions["uniqueness_scale"]["rating"] == 2


@pytest.mark.parametrize(
    ("clause", "allowed"),
    [  # wording based on real company terms
        (
            "a perpetual right and license (with the right to sublicense) to Utilize the Anonymized Patient Data",
            True,
        ),
        (
            "aggregate or anonymous data is owned by SpotDraft, which SpotDraft may use for any business purpose",
            True,
        ),
        ("aggregated data shall be the sole intellectual property of the Company", True),
        ("may utilize Customer Data in a strictly aggregated and irreversibly anonymized form for:", False),
        ("we may use de-identified data to train, test and improve our Services", False),
        ("We may use such de-identified information for any purposes and disclose it to third parties", True),
        ("Usage Data that is non-personally identifiable, which we may use for any business purpose", True),
        ("BrowserStack does not sell personal information in its possession", False),
        ("We don’t sell the information collected by cookies", False),
        ("not use Confidential Information for any purpose other than fulfilling its obligations", False),
        ("a non-sublicensable right and license to use the Software and Services to process Data", False),
        ("Right to Opt-Out of Sale or Sharing of Personal Information", False),
    ],
)
def test_improving_your_own_product_is_not_a_right_to_license(clause, allowed):
    signals = make_signals()
    signals[1].text = f"Customer retains all rights. {clause}"
    ownership = {
        "classification": "CUSTOMER_OWNED",
        "reason": "r",
        "claim": claim("S2", "Customer retains all rights"),
        "licensing_rights_claim": claim("S2", clause),
    }
    assert (evaluate(signals, ownership=ownership).verdict == judge.STRONG) is allowed


@pytest.mark.parametrize(
    ("headline", "rating"),
    [
        ("Sanofi signs letter of intent with Acme", 3),
        ("Acme launches a new mobile app", 2),
        ("Acme appoints Jane Doe as VP, HR", 1),
    ],
)
def test_timing_depends_on_what_the_news_is_about(headline, rating):
    signals = make_signals()
    signals[2].text = headline
    timing = {"rating": 3, "reason": "r", "claims": [claim("S3", headline)]}
    assert evaluate(signals, timing=timing).dimensions["timing"]["rating"] == rating


def test_one_publisher_counts_once_however_many_articles():
    def confidence(*publishers):
        signals = make_signals(without=("S3",))
        quotes = ["Acme raises $20 million", "Acme opens a new office"]
        for n, publisher in enumerate(publishers):
            text = f"{quotes[n]} to expand"
            signals.append(Signal("news", "ok", f"https://n/{n}", "headline", text,
                                  datetime.now(UTC) - timedelta(days=400), publisher, ref=f"N{n}"))  # fmt: skip
        claims = [claim(f"N{n}", quotes[n]) for n in range(len(publishers))]
        return evaluate(signals, timing={"rating": 2, "reason": "r", "claims": claims}).confidence

    assert confidence("a.com", "b.com") == confidence("a.com", "a.com") + 15


def test_companys_own_github_is_not_an_independent_source():
    signals = make_signals(without=("S3", "S4"))
    signals.append(Signal("github", "ok", "https://github.com/acme", "organization",
                          "Acme publishes 40 open repositories", ref="S4"))  # fmt: skip
    timing = {"rating": 1, "reason": "r", "claims": [claim("S4", "Acme publishes 40 open repositories")]}
    assert evaluate(signals, timing=timing).confidence <= 60


def test_wrong_website_for_the_name_limits_confidence():
    judged = [judge.evaluate(make_judgment(), make_signals(), company=n) for n in ("Company", "Zebra Motors")]
    assert judged[0].confidence > 50 and judged[1].confidence == 50
    assert judged[1].verdict == judge.POTENTIAL


def test_confidence_is_never_total():
    signals = make_signals()
    signals.append(Signal("news", "ok", "https://n/2", "headline", "Acme signs data partnership with Sanofi",
                          datetime.now(UTC), "other.example", ref="S5"))  # fmt: skip
    timing = [claim("S3", "Acme raises $20 million"), claim("S5", "Acme signs data partnership")]
    assert evaluate(signals, timing={"rating": 3, "reason": "r", "claims": timing}).confidence == 95


def test_owning_the_product_is_not_owning_the_data():
    signals = make_signals()
    signals[1].text = "Acme retains title and ownership of the Acme Product."
    ownership = {
        "classification": "COMPANY_OWNED",
        "reason": "r",
        "claim": claim("S2", "Acme retains title and ownership of the Acme Product"),
    }
    result = evaluate(signals, ownership=ownership)
    assert (result.ownership, result.verdict) == ("UNKNOWN", judge.POTENTIAL)
