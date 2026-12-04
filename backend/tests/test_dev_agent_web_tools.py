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
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        web_tools.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )
    assert "unavailable" in asyncio.run(web_tools.web_search("python docs", []))


def test_tools_offered_only_when_searxng_configured(monkeypatch):
    monkeypatch.setattr(settings, "SEARXNG_BASE_URL", "http://localhost:8888")
    names = {t["function"]["name"] for t in dev_agent._tools_schema()}
    assert {"web_search", "fetch_url"} <= names

    monkeypatch.setattr(settings, "SEARXNG_BASE_URL", "")
    names = {t["function"]["name"] for t in dev_agent._tools_schema()}
    assert not names & {"web_search", "fetch_url"}
    assert asyncio.run(web_tools.run_web_tool("web_search", {"query": "x"}, [])).startswith("ERROR")
