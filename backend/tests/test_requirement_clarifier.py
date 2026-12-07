"""Requirement clarification: path safety on the endpoint + helper behaviour."""
import asyncio
from pathlib import Path

import pytest
from fastapi import HTTPException

from backend.api import dev_tasks
from backend.tasks import requirement_clarifier as rc


def test_strip_think_removes_reasoning_block():
    assert rc._strip_think("<think>內心戲</think>\n【目標】x") == "【目標】x"


def test_clarify_needs_some_input():
    with pytest.raises(RuntimeError):
        asyncio.run(rc.clarify_requirement("", None, [], False))


def test_clarify_endpoint_rejects_paths_outside_inbox(tmp_path, monkeypatch):
    (tmp_path / "_inbox").mkdir()
    monkeypatch.setattr(dev_tasks, "_factory_tools_repo_path", lambda: tmp_path)
    body = dev_tasks.ClarifyRequest(description="x", attachment_paths=["../secret.png"])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(dev_tasks.clarify(body))
    assert exc.value.status_code == 422


def test_clarify_endpoint_passes_inbox_images_and_cloud_flag(tmp_path, monkeypatch):
    inbox = tmp_path / "_inbox"
    inbox.mkdir()
    img = inbox / "a.png"
    img.write_bytes(b"x")
    monkeypatch.setattr(dev_tasks, "_factory_tools_repo_path", lambda: tmp_path)
    seen = {}

    async def fake(description, base, paths, use_cloud):
        seen.update(description=description, paths=paths, cloud=use_cloud)
        return {"requirement": "【目標】ok", "model": "fake"}

    monkeypatch.setattr(rc, "clarify_requirement", fake)
    out = asyncio.run(
        dev_tasks.clarify(dev_tasks.ClarifyRequest(description="d", attachment_paths=["_inbox/a.png"], use_cloud=True))
    )
    assert out.requirement == "【目標】ok" and seen["cloud"] is True
    assert seen["paths"] == [Path(img).resolve()]
