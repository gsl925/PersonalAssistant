"""Context-budget compaction and binary-safe read_file in the dev agent."""
from backend.tasks import dev_agent as da


def _convo(n_tool: int, size: int) -> list[dict]:
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "task"}]
    for i in range(n_tool):
        msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": str(i), "function": {"name": "read_file", "arguments": {"path": f"f{i}"}}}]})
        msgs.append({"role": "tool", "content": "字" * size, "tool_call_id": str(i)})
    return msgs


def _total(msgs):
    return sum(da._message_tokens(m) for m in msgs)


def test_no_change_when_under_budget():
    msgs = _convo(2, 100)
    assert da._compact_messages(msgs, 10000) == 0


def test_old_tool_results_dropped_newest_kept():
    msgs = _convo(4, 5000)
    da._compact_messages(msgs, 8000)
    tools = [m["content"] for m in msgs if m["role"] == "tool"]
    assert tools[0].startswith("[earlier tool result")
    assert tools[-1] == "字" * 5000
    assert _total(msgs) <= 8000


def test_oversized_newest_result_truncated():
    msgs = _convo(1, 30000)
    da._compact_messages(msgs, 8000)
    assert _total(msgs) <= 8000
    assert "truncated" in msgs[-1]["content"]


def test_old_write_file_content_shrunk():
    msgs = _convo(1, 10)
    msgs.insert(2, {"role": "assistant", "content": "", "tool_calls": [
        {"id": "w", "function": {"name": "write_file", "arguments": {"path": "a.py", "content": "x" * 40000}}}]})
    msgs.insert(3, {"role": "tool", "content": "OK", "tool_call_id": "w"})
    da._compact_messages(msgs, 3000)
    assert "dropped to save context" in msgs[2]["tool_calls"][0]["function"]["arguments"]["content"]


def test_system_and_first_user_untouched():
    msgs = _convo(3, 20000)
    msgs[1]["content"] = "任務" * 3000
    da._compact_messages(msgs, 8000)
    assert msgs[0]["content"] == "sys" and msgs[1]["content"] == "任務" * 3000


def test_read_file_binary_and_xlsx(tmp_path):
    (tmp_path / "a.png").write_bytes(b"\x89PNG\x00\x01")
    (tmp_path / "b.bin").write_bytes(b"ab\x00cd")
    (tmp_path / "c.txt").write_text("hello", encoding="utf-8")
    assert da._extract_text(tmp_path / "a.png").startswith("ERROR")
    assert da._extract_text(tmp_path / "b.bin").startswith("ERROR")
    assert da._extract_text(tmp_path / "c.txt") == "hello"


# --- failure notification -------------------------------------------------

import pytest


@pytest.mark.parametrize(
    "inner_result,expect_notify",
    [
        ({"status": "aborted", "error": "400 Bad Request"}, True),
        ({"status": "no_changes", "summary": "nothing"}, True),
        ({"status": "completed"}, False),
    ],
)
@pytest.mark.asyncio
async def test_failure_statuses_notify(monkeypatch, inner_result, expect_notify):
    calls = []

    async def fake_inner(**kw):
        return inner_result

    async def fake_notify(*args):
        calls.append(args)

    monkeypatch.setattr(da, "_run_dev_agent_task_inner", fake_inner)
    monkeypatch.setattr(da, "_notify_failure", fake_notify)
    out = await da.run_dev_agent_task(project_name="p", task_description="t")
    assert out == inner_result
    assert bool(calls) is expect_notify


@pytest.mark.asyncio
async def test_crash_outside_loop_notifies(monkeypatch):
    calls = []

    async def boom(**kw):
        raise RuntimeError("db exploded")

    async def fake_notify(*args):
        calls.append(args)

    monkeypatch.setattr(da, "_run_dev_agent_task_inner", boom)
    monkeypatch.setattr(da, "_notify_failure", fake_notify)
    out = await da.run_dev_agent_task(project_name="p", task_description="t")
    assert out["status"] == "crashed"
    assert calls and "db exploded" in calls[0][3]


@pytest.mark.asyncio
async def test_notify_failure_sends_telegram_and_todo(monkeypatch):
    sent, todos = [], []

    async def fake_relay(text, reply_markup=None):
        sent.append(text)

    class FakeDB:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def commit(self): pass

    async def fake_create_todo(db, **kw):
        todos.append(kw)

    import backend.tasks.project_sync as ps
    monkeypatch.setattr(ps, "_send_relay", fake_relay)
    monkeypatch.setattr(da, "async_session_maker", lambda: FakeDB())
    monkeypatch.setattr(da.crud, "create_todo", fake_create_todo)
    await da._notify_failure("factory-tools", "m", "自動執行失敗", "400", "做個工具")
    assert sent and "400" in sent[0]
    assert todos and todos[0]["source"] == "dev_agent"


@pytest.mark.asyncio
async def test_notify_failure_survives_telegram_error(monkeypatch):
    todos = []

    async def bad_relay(text, reply_markup=None):
        raise RuntimeError("tg down")

    class FakeDB:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def commit(self): pass

    async def fake_create_todo(db, **kw):
        todos.append(kw)

    import backend.tasks.project_sync as ps
    monkeypatch.setattr(ps, "_send_relay", bad_relay)
    monkeypatch.setattr(da, "async_session_maker", lambda: FakeDB())
    monkeypatch.setattr(da.crud, "create_todo", fake_create_todo)
    await da._notify_failure("p", "m", "k", "d", "t")
    assert todos  # todo still created
