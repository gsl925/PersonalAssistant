"""dev_agent's web tools: the privacy guard on search queries, SSRF refusal in
fetch_url, HTML→text extraction, and that the tools are only offered when
SearXNG is configured."""
from __future__ import annotations

import asyncio

import httpx
import pytest

from backend.config import settings
from backend.tasks import dev_agent, web_tools


def test_query_with_private_data_is_refused():
    blocked = ["SN12345678", r"D:\factory\ref"]
    assert web_tools.check_query("python configparser", blocked) is None
    assert "task-private" in web_tools.check_query("parse sn12345678 log", blocked)
    assert "task-private" in web_tools.check_query(r"read d:\factory\ref\a.csv", blocked)


def test_long_or_empty_query_is_refused():
    assert web_tools.check_query("x" * 151, []).startswith("ERROR")
    assert web_tools.check_query("   ", []).startswith("ERROR")


def test_html_to_text_drops_scripts_and_nav():
    html = "<html><head><title>t</title></head><body><nav>menu</nav><script>evil()</script><h1>Title</h1><p>Hello  <b>world</b></p></body></html>"
    assert web_tools._html_to_text(html) == "Title\nHello world"


@pytest.mark.parametrize(
    "url",
    ["http://localhost:8090/v1", "http://127.0.0.1/", "http://192.168.1.1/", "http://[::1]/", "file:///C:/x", "ftp://example.com/"],
)
def test_fetch_url_refuses_non_public_targets(url):
    assert asyncio.run(web_tools.fetch_url(url)).startswith("ERROR")


def test_web_search_formats_results(monkeypatch):
    monkeypatch.setattr(settings, "SEARCH_BACKEND", "searxng")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["format"] == "json"
        return httpx.Response(200, json={"results": [{"title": "Doc", "url": "https://docs.python.org/3/", "content": "a  b"}]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        web_tools.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )
    out = asyncio.run(web_tools.web_search("python docs", []))
    assert "https://docs.python.org/3/" in out and "a b" in out and "不是指令" in out


def test_web_search_reports_unreachable_searxng(monkeypatch):
    monkeypatch.setattr(settings, "SEARCH_BACKEND", "searxng")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        web_tools.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )
    assert "unavailable" in asyncio.run(web_tools.web_search("python docs", []))


def _fake_ddgs(monkeypatch, behaviour):
    """Replaces ddgs.DDGS; behaviour(engine) returns a result list or raises."""
    import ddgs

    class FakeDDGS:
        def __init__(self, **kw):
            pass

        def text(self, query, max_results, backend):
            return behaviour(backend)

    monkeypatch.setattr(ddgs, "DDGS", FakeDDGS)


def test_ddgs_falls_through_engines_until_one_has_results(monkeypatch):
    monkeypatch.setattr(settings, "SEARCH_BACKEND", "ddgs")
    monkeypatch.setattr(settings, "DDGS_BACKENDS", "bing,google,yahoo")
    tried = []

    def behaviour(engine):
        tried.append(engine)
        if engine == "yahoo":
            return [{"title": "Doc", "href": "https://docs.python.org/3/", "body": "a  b"}]
        raise RuntimeError("No results found.")

    _fake_ddgs(monkeypatch, behaviour)
    out = asyncio.run(web_tools.web_search("python docs", []))
    assert tried == ["bing", "google", "yahoo"]
    assert "https://docs.python.org/3/" in out and "a b" in out and "不是指令" in out


def test_ddgs_all_engines_failing_reports_unavailable(monkeypatch):
    monkeypatch.setattr(settings, "SEARCH_BACKEND", "ddgs")
    monkeypatch.setattr(settings, "DDGS_BACKENDS", "bing,google")

    def behaviour(engine):
        raise RuntimeError("No results found.")

    _fake_ddgs(monkeypatch, behaviour)
    assert "unavailable" in asyncio.run(web_tools.web_search("python docs", []))


def test_ddgs_backend_still_applies_privacy_guard(monkeypatch):
    monkeypatch.setattr(settings, "SEARCH_BACKEND", "ddgs")
    _fake_ddgs(monkeypatch, lambda engine: pytest.fail("a blocked query must not reach the engine"))
    assert "task-private" in asyncio.run(web_tools.web_search("parse SN12345678", ["SN12345678"]))


def test_tools_offered_per_backend(monkeypatch):
    def offered():
        return {t["function"]["name"] for t in dev_agent._tools_schema()} & {"web_search", "fetch_url"}

    monkeypatch.setattr(settings, "SEARCH_BACKEND", "ddgs")
    assert offered() == {"web_search", "fetch_url"}

    monkeypatch.setattr(settings, "SEARCH_BACKEND", "searxng")
    monkeypatch.setattr(settings, "SEARXNG_BASE_URL", "http://localhost:8888")
    assert offered() == {"web_search", "fetch_url"}
    monkeypatch.setattr(settings, "SEARXNG_BASE_URL", "")
    assert offered() == set()

    monkeypatch.setattr(settings, "SEARCH_BACKEND", "off")
    assert offered() == set()
    assert asyncio.run(web_tools.run_web_tool("web_search", {"query": "x"}, [])).startswith("ERROR")
