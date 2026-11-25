"""Acceptance testing for dev_agent deliverables - no LLM involved.

The user supplies concrete cases (arguments -> expected output, plus cases that
must fail). After the local model says it is done, the system runs those cases
against the *shipped* launcher (the release .bat + exe, with Python removed
from PATH) in a throw-away copy of the folder, so nothing the model did while
self-testing (e.g. editing settings.ini) can leak into the result, and nothing
the model writes can change the verdict. The report is built from what was
actually executed.

A case is a dict:
    args         command-line text appended after the .bat (may be empty)
    stdin        optional text fed to stdin (for "double-click and ask" tools)
    expected     expected stdout (success cases) / text that must appear in
                 stdout+stderr (failure cases, optional)
    match        "exact" (default) or "contains"
    expect_fail  True = the tool must exit non-zero
    note         free text shown in the report
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

CASE_TIMEOUT = 60
# Characters that would let a case's args chain extra commands in cmd.exe.
_FORBIDDEN_IN_ARGS = set("&|<>^%")


def validate_cases(cases: list[dict[str, Any]]) -> str | None:
    """Return a human-readable problem with the case list, or None if usable."""
    ok_cases = [c for c in cases if not c.get("expect_fail")]
    fail_cases = [c for c in cases if c.get("expect_fail")]
    if not any((c.get("expected") or "").strip() for c in ok_cases):
        return "至少要有 1 筆「成功」案例（輸入 → 預期輸出，預期輸出不能是空的）"
    if not fail_cases:
        return "至少要有 1 筆「預期失敗」案例（例如格式錯誤的輸入，工具必須報錯並以非 0 結束）"
    for i, c in enumerate(cases, 1):
        bad = sorted(set(c.get("args") or "") & _FORBIDDEN_IN_ARGS)
        if bad:
            return f"第 {i} 筆案例的參數含有不允許的字元 {''.join(bad)}（& | < > ^ % 會讓 cmd 多執行指令）"
        if c.get("match", "exact") not in ("exact", "contains"):
            return f"第 {i} 筆案例的比對方式必須是 exact 或 contains"
    return None


def _norm(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").strip().split("\n"))


def _stripped_env() -> dict[str, str]:
    root = os.environ.get("SystemRoot", r"C:\Windows")
    return {"SystemRoot": root, "PATH": rf"{root}\System32", "TEMP": os.environ.get("TEMP", rf"{root}\Temp")}


def _run_one(bat: Path, case: dict[str, Any], env: dict[str, str] | None) -> dict[str, Any]:
    args = (case.get("args") or "").strip()
    cmdline = f'"{bat}" {args}'.rstrip()
    try:
        p = subprocess.run(
            cmdline, shell=True, capture_output=True, timeout=CASE_TIMEOUT, env=env, cwd=str(bat.parent),
            input=(case.get("stdin") or "").encode("utf-8") if case.get("stdin") is not None else None,
            stdin=None if case.get("stdin") is not None else subprocess.DEVNULL,
        )
        out = p.stdout.decode("utf-8", errors="replace")
        err = p.stderr.decode("utf-8", errors="replace")
        rc = p.returncode
    except subprocess.TimeoutExpired:
        return {"rc": None, "stdout": "", "stderr": "", "timeout": True}
    return {"rc": rc, "stdout": out, "stderr": err, "timeout": False}


def _judge(case: dict[str, Any], run: dict[str, Any]) -> tuple[bool, str]:
    if run["timeout"]:
        return False, f"逾時（超過 {CASE_TIMEOUT} 秒沒結束，可能在等輸入）"
    expected = _norm(case.get("expected") or "")
    actual_out = _norm(run["stdout"])
    if case.get("expect_fail"):
        if run["rc"] == 0:
            return False, "預期要失敗（非 0 exit code），但工具以 0 結束"
        if expected and expected not in _norm(run["stdout"] + "\n" + run["stderr"]):
            return False, f"有失敗，但訊息裡沒有預期的文字「{expected}」"
        return True, ""
    if run["rc"] != 0:
        return False, f"預期成功，但 exit code = {run['rc']}"
    if case.get("match", "exact") == "contains":
        return (expected in actual_out), ("" if expected in actual_out else "輸出裡沒有預期的文字")
    return (actual_out == expected), ("" if actual_out == expected else "輸出與預期不同")


def run_acceptance(bat: Path, cases: list[dict[str, Any]], *, strip_path: bool) -> dict[str, Any]:
    """Run every case against a fresh copy of bat's folder. strip_path=True
    removes Python from PATH (use for exe deliverables)."""
    results: list[dict[str, Any]] = []
    tmp = Path(tempfile.mkdtemp(prefix="accept_"))
    try:
        work = tmp / bat.parent.name
        shutil.copytree(bat.parent, work, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        target = work / bat.name
        env = _stripped_env() if strip_path else None
        for case in cases:
            run = _run_one(target, case, env)
            ok, why = _judge(case, run)
            results.append({"case": case, "ok": ok, "why": why, **run})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {"passed": sum(r["ok"] for r in results), "total": len(results),
            "all_ok": bool(results) and all(r["ok"] for r in results), "results": results}


def _clip(text: str, n: int = 200) -> str:
    text = _norm(text).replace("\n", " ⏎ ")
    return text if len(text) <= n else text[:n] + "…"


def feedback_for_model(summary: dict[str, Any]) -> str:
    """Only the failing rows, with the real output, to send back to the model."""
    lines = [
        f"系統用使用者提供的驗收案例實際跑了你交付的成品（{summary['passed']}/{summary['total']} 通過）。以下是沒通過的：",
    ]
    for i, r in enumerate(summary["results"], 1):
        if r["ok"]:
            continue
        c = r["case"]
        kind = "預期失敗" if c.get("expect_fail") else "預期成功"
        lines.append(
            f"- 案例 {i}（{kind}）參數：{c.get('args') or '(無)'}"
            + (f"｜stdin：{c['stdin']}" if c.get("stdin") else "")
            + f"\n  預期：{_clip(c.get('expected') or '(非 0 exit code)')}\n  實際 stdout：{_clip(r['stdout'])}"
            f"\n  實際 stderr：{_clip(r['stderr'])}｜exit code：{r['rc']}\n  原因：{r['why']}"
        )
    lines.append(
        "請修正程式（不要把測試答案寫死在程式裡，要真的實作邏輯）。修好後直接透過 bat 重跑這些案例確認，"
        "再用文字總結。如果你認為案例本身有誤，請在總結寫「需要人類決定：...」。"
    )
    return "\n".join(lines)


def report_markdown(tool: str, summary: dict[str, Any] | None, *, build_text: str | None, rounds: int,
                    waived_reason: str | None) -> str:
    """The system-generated test report (what the reviewer and the user read)."""
    out = [f"# 測試報告：{tool}", "", "> 由系統依實際執行結果產生，不是模型自己寫的。", ""]
    if build_text:
        out += ["## 打包", build_text, ""]
    if summary is None:
        out += ["## 驗收案例", f"**未驗收**：{waived_reason or '沒有提供案例'}", ""]
    else:
        verdict = "✅ 全部通過" if summary["all_ok"] else "❌ 有案例未通過"
        out += [f"## 驗收案例：{summary['passed']}/{summary['total']} 通過（{verdict}，修正 {rounds} 輪）", "",
                "| # | 類型 | 參數 | 預期 | 實際 | 結果 |", "|---|---|---|---|---|---|"]
        for i, r in enumerate(summary["results"], 1):
            c = r["case"]
            expected = _clip(c.get("expected") or "(非 0 exit code)", 60).replace("|", "\\|")
            actual = ("逾時" if r["timeout"] else _clip(r["stdout"] or r["stderr"], 60)).replace("|", "\\|")
            out.append(
                f"| {i} | {'預期失敗' if c.get('expect_fail') else '預期成功'} | {(c.get('args') or '(無)')} "
                f"| {expected} | {actual}（exit {r['rc']}） | {'✅' if r['ok'] else '❌ ' + r['why']} |"
            )
        out.append("")
    return "\n".join(out)
