"""The browser may reach public addresses only, including through redirects and embedded content."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from playwright.sync_api import Error, sync_playwright

from app import guard, urls
from app.collectors.website import open_browser


@pytest.fixture
def site():
    """A local server that plays both the public site and the internal service."""
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append((self.headers["Host"].split(":")[0], self.path))
            port = self.server.server_address[1]
            body = b"<h1>Public page</h1>"
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", f"http://internal.test:{port}/secret")
                self.end_headers()
                return
            if self.path == "/embeds":
                body = f"""<h1>Public page</h1><img src="http://internal.test:{port}/secret">
                    <img src="http://127.0.0.1:{port}/secret"><iframe src="http://localhost:{port}/secret"></iframe>
                    <script>fetch("http://[::1]:{port}/secret", {{mode: "no-cors"}}).catch(() => 0)</script>""".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.hits = hits
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def proxy(site):
    port = site.server_address[1]
    allowed = {"public.test": ["127.0.0.1"]}  # stands in for a public address
    with guard.GuardProxy(resolve=lambda host: allowed.get(host, []), ports=(port,)) as p:
        p.base = f"http://public.test:{port}"
        yield p


def test_browser_opens_public_pages_but_nothing_internal(site, proxy):
    with sync_playwright() as playwright:
        browser = open_browser(playwright, proxy.url)
        page = browser.new_page()
        page.goto(proxy.base + "/embeds", wait_until="networkidle")
        assert page.inner_text("h1") == "Public page"
        try:
            page.goto(proxy.base + "/redirect")
        except Error:
            pass
        assert "Public page" not in page.content()
        browser.close()
    assert ("public.test", "/embeds") in site.hits and ("public.test", "/redirect") in site.hits
    assert not [path for _, path in site.hits if path == "/secret"]
    refused = {address.rsplit(":", 1)[0] for address in proxy.refused}
    assert {"internal.test", "127.0.0.1", "localhost", "::1"} <= refused


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "100.64.0.1", "[::1]", "[fd00::1]",
     "[::ffff:127.0.0.1]"],
)  # fmt: skip
def test_real_resolver_refuses_internal_addresses(address):
    with guard.GuardProxy() as p:
        through = {"http": p.url, "https": p.url}
        assert requests.get(f"http://{address}/", proxies=through, timeout=10).status_code == 403
        with pytest.raises(requests.exceptions.ProxyError):
            requests.get(f"https://{address}/", proxies=through, timeout=10)
        assert len(p.refused) >= 2


def test_connection_uses_the_address_that_was_checked(monkeypatch):
    """DNS rebinding: a public answer for the check, then an internal one for the connection."""
    answers = iter(["93.184.215.14", "127.0.0.1"])
    lookups, connected = [], []

    def getaddrinfo(host, *args, **kwargs):
        lookups.append(host)
        return [(0, 0, 0, "", (next(answers), 0))]

    class Connection:
        def settimeout(self, seconds):
            pass

    monkeypatch.setattr(urls.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(
        guard.socket, "create_connection", lambda target, **k: connected.append(target) or Connection()
    )
    assert guard.GuardProxy().open("rebind.test", 443)
    assert connected == [("93.184.215.14", 443)] and lookups == ["rebind.test"]


def test_unusual_ports_are_refused():
    assert guard.GuardProxy(resolve=lambda host: ["93.184.215.14"]).open("example.com", 5432) is None
