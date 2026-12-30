import pytest

from app import collectors
from app.collectors import news, website
from app.models import Signal

RSS = """<rss><channel>
<item><title>Acme raises funds - ET</title><link>https://n/1</link><pubDate>Mon, 01 Dec 2025 08:00:00 GMT</pubDate><source url="https://et.com">ET</source></item>
<item><title>Acme raises funds - ET</title><link>https://n/2</link><pubDate>Mon, 01 Dec 2025 08:00:00 GMT</pubDate><source url="https://et.com">ET</source></item>
<item><title>Acmeville council meets</title><link>https://n/3</link><pubDate>Mon, 01 Dec 2025 08:00:00 GMT</pubDate><source url="https://et.com">ET</source></item>
<item><title>Why Acme is great</title><link>https://n/4</link><pubDate>Mon, 01 Dec 2025 08:00:00 GMT</pubDate><source url="https://blog.acme.com">Acme</source></item>
</channel></rss>"""


def test_news_keeps_only_independent_headlines_about_the_company():
    assert [s.url for s in news.parse(RSS, "Acme", "acme.com")] == ["https://n/1"]


def test_news_refuses_entity_tricks():
    with pytest.raises(ValueError):
        news.parse('<!DOCTYPE x [<!ENTITY a "b">]><rss/>', "Acme", "acme.com")


def test_page_picker_stays_on_the_site_and_finds_legal_pages():
    links = [
        {"href": "https://acme.com/", "text": "Home"},
        {"href": "https://acme.com/legal/terms-of-service", "text": "Terms"},
        {"href": "https://acme.com/privacy", "text": "Privacy"},
        {"href": "https://acme.com/about/team/history", "text": "History"},
        {"href": "https://acme.com/about", "text": "About"},
        {"href": "https://other.com/careers", "text": "Careers"},
        {"href": "https://acme.com/product.pdf", "text": "Product"},
        {"href": "mailto:hi@acme.com", "text": "Contact company"},
    ]
    assert website.pick_pages(links, "https://acme.com/") == [
        ("terms", "https://acme.com/legal/terms-of-service"),
        ("privacy", "https://acme.com/privacy"),
        ("about", "https://acme.com/about"),
    ]


def test_page_picker_is_not_fooled_by_lookalikes():
    links = [
        {"href": "https://acme.com/glossary", "text": "Legal Contract Management Terms"},
        {"href": "https://acme.com/company/careers", "text": "Careers"},
        {"href": "https://acme.com/legal", "text": "Legal"},
    ]
    assert website.pick_pages(links, "https://acme.com/") == [
        ("terms", "https://acme.com/legal"),
        ("careers", "https://acme.com/company/careers"),
    ]


def test_legal_index_leads_to_the_general_terms():
    links = [
        {"href": "https://acme.com/jp/legal/", "text": "Japanese"},
        {"href": "https://acme.com/legal/terms/", "text": "Read the Terms of Service"},
        {"href": "https://acme.com/legal/acme-reseller-terms-of-use/", "text": "Reseller terms"},
    ]
    assert website.pick_terms(links, "https://acme.com/legal/") == "https://acme.com/legal/terms/"
    assert website.pick_terms([], "https://acme.com/legal/") is None


def test_github_is_only_taken_from_the_companys_own_links():
    assert (
        website.find_github_org(
            [{"href": "https://github.com/features"}, {"href": "https://github.com/acme/sdk"}]
        )
        == "acme"
    )
    assert website.find_github_org([{"href": "https://notgithub.com/acme"}]) is None


def test_one_broken_source_does_not_stop_the_others(monkeypatch):
    def crash(url):
        raise RuntimeError("browser crashed")

    monkeypatch.setattr(collectors.website, "collect", crash)
    monkeypatch.setattr(
        collectors.news,
        "collect",
        lambda name, own: [Signal("news", "ok", "https://n/1", "headline", "Acme news")],
    )
    signals = collectors.collect_all("Acme", "https://acme.com/", "acme.com")
    assert [(s.ref, s.source_type, s.status) for s in signals] == [
        ("S1", "website", "error"), ("S2", "news", "ok"), ("S3", "github", "not_found"),
    ]  # fmt: skip


def test_syndicated_copies_count_as_one_story():
    def item(title, publisher, day):
        return (f"<item><title>{title} - {publisher}</title><link>https://n/{publisher}</link>"
                f"<pubDate>Mon, {day:02d} Dec 2025 10:00:00 GMT</pubDate>"
                f'<source url="https://{publisher}">{publisher}</source></item>')  # fmt: skip

    feed = "<rss>" + "".join([
        item("Acme appoints Jane Rao as chief people officer", "a.com", 1),
        item("Jane Rao joins Acme as chief people officer", "b.com", 2),
        item("Acme raises $20 million from Sequoia", "c.com", 3),
    ]) + "</rss>"  # fmt: skip
    found = news.parse(feed, "Acme", "acme.com")
    assert [s.publisher for s in found] == ["c.com", "b.com"]  # newest first, one copy of the appointment
