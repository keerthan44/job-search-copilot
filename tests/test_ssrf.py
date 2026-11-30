"""Fetch guards: redirects are followed by hand and every hop is checked, so a public page
can't send the fetcher to the local server (127.0.0.1:8765) or the cloud metadata address. No real
network: httpx.MockTransport, and name resolution faked."""

import socket

import httpx
import pytest

from jobsearch import db
from jobsearch.ats.fetch import Fetcher
from jobsearch.leads import web as webmod
from jobsearch.leads.agent import Toolbox
from jobsearch.leads.web import Blocked, Web, blocked_reason, guarded_send

DNS = {
    "public.example": "93.184.216.34",
    "evil.example": "127.0.0.1",
    "meta.example": "169.254.169.254",
    "v6.example": "::1",
    "mapped.example": "::ffff:10.0.0.1",
    "cgnat.example": "100.64.1.2",
}


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    def getaddrinfo(host, *a, **k):
        if host in DNS:
            ip = DNS[host]
        else:
            try:
                import ipaddress

                ip = str(ipaddress.ip_address(host))
            except ValueError:
                raise socket.gaierror("no such host") from None
        fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
        return [(fam, socket.SOCK_STREAM, 6, "", (ip, 0))]

    monkeypatch.setattr(webmod.socket, "getaddrinfo", getaddrinfo)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8765/answers",
        "http://localhost:8765/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
        "http://0.0.0.0/",
        "http://[::1]/",
        "http://[fe80::1]/",
        "http://224.0.0.1/",
        "http://evil.example/",
        "http://meta.example/",
        "http://v6.example/",
        "http://mapped.example/",
        "http://cgnat.example/",
        "file:///etc/passwd",
        "http://www.linkedin.com/in/x",
    ],
)
def test_private_and_local_addresses_are_blocked(url):
    assert blocked_reason(url)


def test_public_address_is_allowed():
    assert blocked_reason("https://public.example/jobs") is None
    assert blocked_reason("http://93.184.216.34/") is None


def _client(routes):
    """routes: {url: (status, headers, body)}; anything else 404. Records every URL requested."""
    seen = []

    def handler(request):
        seen.append(str(request.url))
        status, headers, body = routes.get(str(request.url), (404, {}, b""))
        return httpx.Response(status, headers=headers, content=body)

    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True), seen


def test_redirect_to_loopback_is_not_followed():
    client, seen = _client(
        {"https://public.example/job": (302, {"location": "http://127.0.0.1:8765/answers"}, b"")}
    )
    with pytest.raises(Blocked, match="redirected"):
        guarded_send(client, "GET", "https://public.example/job")
    assert seen == ["https://public.example/job"]  # the loopback URL was never requested


def test_redirect_to_metadata_by_name_is_not_followed():
    client, seen = _client(
        {"https://public.example/a": (301, {"location": "http://meta.example/latest"}, b"")}
    )
    with pytest.raises(Blocked):
        guarded_send(client, "GET", "https://public.example/a")
    assert seen == ["https://public.example/a"]


def test_public_redirects_are_followed_up_to_a_limit():
    routes = {
        "https://public.example/a": (302, {"location": "/b"}, b""),
        "https://public.example/b": (200, {"content-type": "text/plain"}, b"done"),
    }
    client, seen = _client(routes)
    r = guarded_send(client, "GET", "https://public.example/a")
    assert (
        r.status_code == 200
        and r.text == "done"
        and seen == ["https://public.example/a", "https://public.example/b"]
    )

    loop = {f"https://public.example/{i}": (302, {"location": f"/{i + 1}"}, b"") for i in range(20)}
    client, seen = _client(loop)
    with pytest.raises(Blocked, match="redirects"):
        guarded_send(client, "GET", "https://public.example/0")
    assert len(seen) == 6


def test_web_page_and_raw_refuse_a_redirect_to_a_private_address(tmp_path):
    client, seen = _client(
        {"https://public.example/p": (302, {"location": "http://192.168.0.1/admin"}, b"")}
    )
    w = Web(db.connect(tmp_path / "t.db"), client=client, check_robots=False, gap=(0, 0))
    assert w.page("https://public.example/p", use_cache=False)["status"] == 0
    with pytest.raises(Blocked):
        w.raw("https://public.example/p")
    assert "http://192.168.0.1/admin" not in seen


def test_agent_fetch_url_cannot_reach_the_local_server(tmp_path):
    client, seen = _client(
        {"https://public.example/x": (307, {"location": "http://127.0.0.1:8765/answers"}, b"")}
    )
    w = Web(db.connect(tmp_path / "t.db"), client=client, check_robots=False, gap=(0, 0))
    tb = Toolbox(w)
    assert tb.fetch_url("http://127.0.0.1:8765/answers").startswith("error: not allowed")
    assert tb.fetch_url("https://public.example/x").startswith("error")
    assert not any("127.0.0.1" in u for u in seen)


def test_ats_fetcher_checks_every_redirect():
    routes = {
        "https://public.example/api": (302, {"location": "http://169.254.169.254/latest"}, b""),
        "https://public.example/ok": (200, {"content-type": "application/json"}, b'{"jobs": []}'),
    }
    client, seen = _client(routes)
    f = Fetcher(client=client, retries=0)
    assert f.get("https://public.example/api") == (0, None)
    assert f.get("https://public.example/ok") == (200, {"jobs": []})
    assert f.get("http://127.0.0.1:8765/") == (0, None)
    assert not any("169.254" in u or "127.0.0.1" in u for u in seen)
