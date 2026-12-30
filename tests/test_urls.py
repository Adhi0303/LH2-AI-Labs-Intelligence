import pytest

from app import urls


@pytest.mark.parametrize(
    "raw", ["acme.com", "https://www.acme.com/about", "HTTP://Acme.com", " https://app.acme.com/x?y=1#z "]
)
def test_same_company_has_one_key(raw):
    assert urls.company_key(urls.normalize_url(raw)) == "acme.com"


def test_country_suffixes_and_shared_hosts():
    assert urls.company_key("https://shop.acme.co.in/") == "acme.co.in"
    assert urls.company_key("https://one.github.io/") != urls.company_key("https://two.github.io/")


@pytest.mark.parametrize(
    "raw",
    ["", "not a url", "ftp://acme.com", "javascript:alert(1)", "http://localhost/", "http://127.0.0.1/",
     "http://169.254.169.254/latest/meta-data", "http://[::1]/", "http://user:pw@acme.com", "http://acme.com:8080",
     "http://db.internal/", "http://[bad"],
)  # fmt: skip
def test_invalid_or_internal_addresses_are_refused(raw):
    with pytest.raises(urls.InvalidURL):
        urls.normalize_url(raw)


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1"])
def test_domain_pointing_inside_the_network_is_not_public(monkeypatch, address):
    monkeypatch.setattr(urls.socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", (address, 0))])
    assert not urls.is_public_host("evil.com")


def test_one_internal_address_among_public_ones_is_enough_to_refuse(monkeypatch):
    answers = [(0, 0, 0, "", ("93.184.215.14", 0)), (0, 0, 0, "", ("::ffff:10.0.0.5", 0))]
    monkeypatch.setattr(urls.socket, "getaddrinfo", lambda *a, **k: answers)
    assert urls.public_addresses("mixed.com") == []
