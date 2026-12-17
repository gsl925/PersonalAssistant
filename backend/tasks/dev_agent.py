"""Local dev-agent execution loop for factory-tools.

Unlike claude_wake.py (Claude Code, cloud) or claude_chat.py, this drafts and
writes the actual code change using a LOCAL model — deliberately no
cloud call for this stage, since factory source code/business data (SNs, CPU
model codes, folder structures, ...) shouldn't leave the machine just to
draft a script. Claude Code only enters afterward, as a review-only gate
(_run_review) that DOES have an approved cloud-fallback exception for its
own quota exhaustion — that exception is scoped to reviewing a diff, not to
drafting one.

Full autonomy, same trust boundary as claude_wake.py: the loop reads/writes
files and runs shell commands inside factory-tools with no confirmation gate.

Model is per-task (see run_dev_agent_task's local_model param), defaulting
to _DEFAULT_LOCAL_MODEL, so the user can A/B different local models for
performance. Speaks whichever wire format settings.LOCAL_LLM_ENGINE names:
OpenAI-compatible `/v1/chat/completions` for llama-swap (llama-server needs
--jinja for structured `tool_calls`), Ollama's native `/api/chat` for Ollama —
because Ollama's /v1 endpoint dumped a malformed pseudo-XML tag into `content`
for qwen3-coder:30b instead of `tool_calls`. Goes directly rather than through
ModelRouter, which has no tool support — and a different model swapped in here
isn't guaranteed to support tool calling equally well; that's part of what the
A/B is for.

Whether a multi-turn tool loop reliably terminates is NOT proven yet (one
quick follow-up-turn test hung on Ollama) — every per-call and per-task limit
below exists because of that, not just as generic caution.
"""
from __future__ import annotations

import asyncio
import difflib
import json
import re
import subprocess
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
from loguru import logger

from backend.config import settings
from backend.knowledge import crud
from backend.knowledge.db import async_session_maker
from backend.tasks import acceptance, web_tools

_DEFAULT_LOCAL_MODEL = "qwen3-coder:30b"
# CJK text is ~1 token/char and the local model's context is 32768 tokens, so
# several reads in one task must fit together, not just one.
_READ_FILE_MAX_CHARS = 12000
# Binary formats read_file must never feed to the model as raw bytes decoded
# as text: the U+FFFD garbage tokenizes badly and three such attachments blew
# past the 32768-token context (llama.cpp 400, 2026-12-17).
_BINARY_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".ico", ".zip", ".7z",
    ".rar", ".gz", ".exe", ".dll", ".pptx", ".ppt", ".xls", ".doc", ".mp3",
    ".mp4", ".wav", ".pyc", ".db", ".sqlite",
}


def _extract_xlsx_text(path: Path) -> str:
    """Dump every sheet as tab-separated rows using only the stdlib (no openpyxl dep)."""
    import xml.etree.ElementTree as ET
    import zipfile

    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    rel_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    out: list[str] = []
    with zipfile.ZipFile(path) as z:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", ns):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{ns['m']}}}t")))
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        targets = {r.get("Id"): r.get("Target") for r in rels}
        for sheet in wb.find("m:sheets", ns):
            target = targets.get(sheet.get(f"{{{rel_ns}}}id"), "")
            sheet_path = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
            if sheet_path not in z.namelist():
                continue
            out.append(f"## Sheet: {sheet.get('name')}")
            sroot = ET.fromstring(z.read(sheet_path))
            for row in sroot.iter(f"{{{ns['m']}}}row"):
                cells: list[str] = []
                for c in row.findall("m:c", ns):
                    v = c.find("m:v", ns)
                    if c.get("t") == "inlineStr":
                        val = "".join(t.text or "" for t in c.iter(f"{{{ns['m']}}}t"))
                    elif v is None or v.text is None:
                        val = ""
                    elif c.get("t") == "s":
                        val = shared[int(v.text)]
                    else:
                        val = v.text
                    cells.append(val)
                if any(cells):
                    out.append("\t".join(cells))
    return "\n".join(out)


def _extract_text(target: Path) -> str:
    """Return model-safe text for `target`: parsed text for pdf/xlsx/docx, raw text
    for text files, and an explicit 'cannot read' message for other binaries."""
    suffix = target.suffix.lower()
    if suffix == ".pdf":
        import pypdf

        reader = pypdf.PdfReader(str(target))
        text = "\n".join((p.extract_text() or "") for p in reader.pages).strip()
        return text or "(PDF has no extractable text — likely scanned images; cannot read it.)"
    if suffix in (".xlsx", ".xlsm"):
        return _extract_xlsx_text(target)
    if suffix == ".docx":
        import docx

        return "\n".join(p.text for p in docx.Document(str(target)).paragraphs if p.text.strip())
    if suffix in _BINARY_SUFFIXES:
        return f"ERROR: '{target.name}' is a binary {suffix} file; read_file cannot read it."
    raw = target.read_bytes()
    if b"\x00" in raw[:4096]:
        return f"ERROR: '{target.name}' looks like a binary file; read_file cannot read it."
    return raw.decode("utf-8", errors="replace")


# llama-swap.yaml gives qwen3-coder:30b `-c 32768`. Budget the prompt at ~70% of
# that, leaving room for the reply (which may be a long write_file) and for the
# estimator being a heuristic. Keep in sync if the yaml's -c changes.
_CONTEXT_BUDGET_TOKENS = 22000
_MAX_STEPS = 50  # includes the steps spent on acceptance-failure retries
# Generous on purpose: a cold model swap on this machine (evicting whatever
# else is currently loaded, e.g. qwen2.5-coder:32b, then loading
# qwen3-coder:30b from disk) can itself take longer than a normal inference
# call — hit in practice on the first real smoke test (2026-09-08, timed out
# at 180s while something else was actively using Ollama). A generous ceiling
# costs nothing since it only ever matters when something's actually slow/
# stuck, same reasoning claude_wake.py's own timeout comment uses.
_PER_CALL_TIMEOUT = 300.0
_MAX_TASK_SECONDS = 2700.0  # 45 min: room for up to _MAX_ACCEPT_RETRIES rounds of fixes
# How many times a failed acceptance run is handed back to the model to fix.
_MAX_ACCEPT_RETRIES = 3
_RUN_COMMAND_TIMEOUT = 60.0
_CONFIDENCE_THRESHOLD = 0.6
# Low temperature on purpose — drafting/self-testing code is a task where we
# want deterministic, repeatable behavior, not creative variety.
_DRAFT_TEMPERATURE = 0.2
# How many times the loop will refuse the model's "I'm done" and force it to
# re-check against example_output before giving up and returning anyway —
# caps the cost of an example_output the model structurally can't satisfy
# (e.g. it's wrong, or the fuzzy check itself is too strict for this case).
_MAX_VERIFY_RETRIES = 2
# Fraction of example_output's distinctive tokens that must show up somewhere
# in the accumulated self-test log for a "done" claim to be trusted. Fuzzy on
# purpose — exact string equality would fail on harmless formatting/precision
# differences and just burn retries on a false negative.
_VERIFY_MATCH_THRESHOLD = 0.6

_SYSTEM_PROMPT = """你是在工廠做測試軟體開發的工程師（factory-tools 專案）。工廠 PASS/FAIL 判斷通常是「先執行程式/測試 → 產出真實 log → 解析那份 log 判斷結果」，不是憑空手動輸入數字。

規則：
1. 有參考資料路徑時，先用工具實際探索多個真實範例（不要只看第一個），把能從真實資料驗證的都驗證完，不要用 placeholder 硬猜格式。
2. 主動提出替代方案（例如「寫容錯程式碼」vs.「要求上游先整理資料」這類權衡），不要只執行第一個想到的做法。
3. 寫完之後，用 run_command 實際執行/測試你寫的東西，不要跳過自測就宣告完成。
4. 如果任務context裡有給「範例輸入/範例輸出」，那就是正確性的 ground truth：自測時務必實際跑一次範例輸入，確認產出跟範例輸出一致，不一致就還沒做完，不能宣告完成。
5. 完成後用一段純文字總結做了什麼（**一律使用繁體中文**，不可出現簡體字）（不要再呼叫任何工具）——這個總結後面會被另一個模型審查，所以要包含：改了哪些檔案、為什麼、自測結果是什麼（如果有範例輸入/輸出，要寫明自測是否對上）。
6. 如果需求裡有東西你判斷不出來、也沒辦法從資料裡驗證，就在最後的文字總結裡明確寫出「需要人類決定：...」，不要瞎猜硬做。
7. 所有檔案路徑都相對於 factory-tools repo 根目錄；要讀參考資料時，路徑前面加 "ref:"（例如 "ref:some/sub/dir"）。
8. 如果這次異動有實際寫入/修改 tools/ 底下的程式檔案，順手在同一個工具資料夾下建立或更新一份 SPEC.md（例如 tools/hello_check/SPEC.md）——用精簡的文字濃縮這個工具的用途、輸入、輸出、呼叫方式，讓不熟這個系統的人也能快速看懂，不需要另外寫 PRD/SDD 那種正式文件。
"""

_DELIVERY_FORMATS = ("exe_bat", "powershell_bat", "bat_only")
_INPUT_MODES = ("prompt", "config")

# The launcher for exe+bat tools. chcp 65001 keeps Chinese text readable (the
# .bat itself is saved as UTF-8 and the exe prints UTF-8). The exe sits next to
# the .bat; during development, before any exe exists, it falls back to python.
_BAT_HEAD = """@echo off
chcp 65001 >nul
setlocal
rem ===== 現場可調整的設定（只改這一區，不要動下面的呼叫） =====
rem 現場需要調的值才在這裡 set，並在下面的呼叫行用參數傳給程式，例如：
rem set "THRESHOLD=10"    然後呼叫行的 %ARGS% 前面加上  --threshold %THRESHOLD%
rem =============================================================
set "ARGS=%*"
"""
_BAT_PROMPT = """set "INTERACTIVE="
if "%~1"=="" (
    set "INTERACTIVE=1"
    set /p "ARGS=請輸入{prompt_hint}："
)
"""
_BAT_CALL = """if exist "%~dp0{name}.exe" (
    "%~dp0{name}.exe" %ARGS%
) else (
    python "%~dp0{name}.py" %ARGS%
)
set "RC=%errorlevel%"
if defined INTERACTIVE pause
exit /b %RC%
"""


def _delivery_rules(delivery_format: str, needs_gui: bool, input_modes: list[str] | None = None) -> str:
    """Windows/production-line delivery rules appended to the system prompt.
    The target PCs have no Python, no installer rights, and many copies, so the
    deliverable must run from a plain folder copy."""
    modes = set(input_modes or [])
    common = (
        "\n\n【交付規則（Windows 產線，一律遵守）】\n"
        "A. 產線電腦沒有 Python、不能安裝任何東西，成品要整個資料夾複製過去就能跑。\n"
        "B. 一個工具一個資料夾 tools/<name>/，裡面要有主程式、run_<name>.bat、SPEC.md。\n"
        "C. 不要寫死路徑、不要寫死現場會變的值（路徑、門檻、檔名篩選等）。\n"
        "D. 輸出結果印到 stdout，出錯時印到 stderr 並用非 0 的 exit code 結束。\n"
        "E. 最後那段文字總結一律用繁體中文，不可出現簡體字。\n"
    )
    if delivery_format == "powershell_bat":
        return common + (
            "F. 本次交付形式：PowerShell + bat。主程式寫成 <name>.ps1，並且存成 UTF-8 with BOM"
            "（write_file 寫出的檔案開頭要有 \\ufeff），否則 Windows PowerShell 5.1 會把中文讀成亂碼。\n"
            "G. 只能用 Windows PowerShell 5.1 的語法：沒有 `&&`/`||`、沒有三元運算子 `?:`、沒有 `??`、沒有 `?.`。\n"
            "H. bat 用這一行呼叫：powershell -NoProfile -ExecutionPolicy Bypass -File \"%~dp0<name>.ps1\" %*\n"
            "I. 自測一律透過 bat 執行，不要直接呼叫 .ps1。\n"
        )
    if delivery_format == "bat_only":
        return common + (
            "F. 本次交付形式：只有 bat。只能用 cmd 內建指令；注意 set /a 是 32 位元有號整數，"
            "超過 2147483647 會溢位，需要大數運算就不適合只用 bat，請在總結寫「需要人類決定」。\n"
        )

    gui = (
        "J. 這個工具需要圖形介面：用 Python 內建的 tkinter（不要用其他 GUI 套件）。\n"
        if needs_gui
        else "J. 不要做圖形介面，純命令列。\n"
    )
    if "prompt" in modes:
        prompt_rule = (
            "H. 本次使用者要求「雙擊 bat 時詢問輸入」：用下面含詢問區塊的樣板，"
            "把 {prompt_hint} 換成要輸入的東西（例如「8 碼十六進位 SN」）。\n"
        )
        template = _BAT_HEAD + _BAT_PROMPT + _BAT_CALL
    else:
        prompt_rule = (
            "H. 預設不詢問輸入（只靠命令列參數）。但如果任務明顯是「手動輸入一個值」，"
            "可以在樣板的 set \"ARGS=%*\" 那行之後，插入這段詢問區塊（雙擊沒帶參數時才會詢問）：\n"
            "```\n" + _BAT_PROMPT + "```\n"
        )
        template = _BAT_HEAD + _BAT_CALL
    if "config" in modes:
        config_rule = "I. 本次使用者要求「使用設定檔」：一定要提供 tools/<name>/settings.ini。\n"
    else:
        config_rule = "I. 只有確實有「現場會調整的值」才提供 tools/<name>/settings.ini，沒有就不要硬做。\n"
    return common + (
        "F. 本次交付形式：exe + bat。主程式寫成 Python（<name>.py），只能用標準函式庫，不要用需要 pip 安裝的套件"
        "（exe 才會小、才不會缺相依）。打包成 exe 由系統在你結束後自動做，你不需要也不要執行 PyInstaller。\n"
        "G. 輸入方式一律支援命令列參數（bat 用 %ARGS% 傳給主程式）；使用者把檔案或資料夾拖放到 bat 上時，"
        "路徑就是第一個參數，所以要能處理含空白的路徑。bat 必須用下面這個樣板"
        "（把 {name} 換成實際名稱）。樣板在 exe 存在時呼叫 exe，開發階段沒有 exe 時退回 python，"
        "所以你自測時直接跑 bat 就行。自測一律「透過 bat」執行（不要直接 python xxx.py），"
        "每一組範例輸入至少各跑一次，再加一個非法輸入確認會報錯並以非 0 exit code 結束。"
        "輸入要嚴格驗證（例如用 re.fullmatch 限定格式），不合法就報錯，不要輸出看似合理的錯誤結果：\n"
        "```\n" + template + "```\n"
        + prompt_rule
        + config_rule
        + "   設定檔規則：settings.ini 與 bat 放同一個資料夾，UTF-8，用 configparser 讀（open 時指定 encoding='utf-8'），"
        "每個設定都要有中文註解和預設值。找設定檔位置時，打包後用 sys.executable 的資料夾，開發階段用 __file__ 的資料夾："
        "base = Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path(__file__).parent。"
        "優先順序：命令列參數 > settings.ini > 程式內建預設。\n"
        + gui
    )


_TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "List entries directly inside a directory (non-recursive). Prefix path with 'ref:' to look under the reference data root instead of the repo root.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "glob_files",
            "description": "Recursively search for files matching a glob pattern (e.g. '**/CinebenchResults.csv'). Prefix pattern with 'ref:' to search under the reference data root instead of the repo root.",
            "parameters": {
                "type": "object",
                "properties": {"pattern": {"type": "string"}},
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file's contents. Prefix path with 'ref:' to read from the reference data root instead of the repo root.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write (create or overwrite) a text file inside the factory-tools repo. Path is always relative to the repo root — cannot write to the reference data root.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Execute a shell command with cwd = the factory-tools repo root, to test what you just wrote. Use this before declaring the task done. This runs as a real shell with no path translation: the 'ref:' prefix does NOT work here — use the actual real absolute reference-data path given to you in the task context instead.",
            "parameters": {
                "type": "object",
                "properties": {"cmd": {"type": "string"}},
                "required": ["cmd"],
            },
        },
    },
]


def _tools_schema() -> list[dict]:
    return _TOOLS_SCHEMA + (web_tools.WEB_TOOLS_SCHEMA if web_tools.web_enabled() else [])


class _ToolError(Exception):
    """A tool call failed in a way that should be reported back to the model
    as a tool result, not crash the whole loop."""


class _Sandbox:
    """Resolves and executes tool calls scoped to repo_path (read+write) and
    reference_path (read-only, addressed via a 'ref:' path prefix)."""

    def __init__(self, repo_path: Path, reference_path: Path | None):
        self.repo_path = repo_path
        self.reference_path = reference_path
        self.self_test_log: list[str] = []

    def _resolve(self, path_str: str, for_write: bool) -> Path:
        if path_str.startswith("ref:"):
            if for_write:
                raise _ToolError("The reference data root is read-only.")
            if self.reference_path is None:
                raise _ToolError("No reference data root was provided for this task.")
            root = self.reference_path
            rel = path_str[len("ref:"):].lstrip("/\\")
        else:
            root = self.repo_path
            rel = path_str.lstrip("/\\")

        resolved = (root / rel).resolve() if rel else root.resolve()
        try:
            resolved.relative_to(root.resolve())
        except ValueError:
            raise _ToolError(f"Path '{path_str}' escapes the allowed root.") from None
        return resolved

    def list_dir(self, path: str) -> str:
        target = self._resolve(path, for_write=False)
        if not target.exists():
            return f"ERROR: '{path}' does not exist."
        if not target.is_dir():
            return f"ERROR: '{path}' is not a directory."
        entries = sorted(target.iterdir(), key=lambda p: p.name)
        lines = [f"{'[dir] ' if e.is_dir() else '[file]'} {e.name}" for e in entries]
        return "\n".join(lines) if lines else "(empty directory)"

    def glob_files(self, pattern: str) -> str:
        if pattern.startswith("ref:"):
            root = self.reference_path
            rel_pattern = pattern[len("ref:"):]
            if root is None:
                return "ERROR: No reference data root was provided for this task."
        else:
            root = self.repo_path
            rel_pattern = pattern

        # The model sometimes repeats the root's own absolute path after the
        # 'ref:'/root prefix (e.g. 'ref:C:\...\root\**\file.csv' where the
        # root itself is 'C:\...\root') instead of a pattern relative to it.
        # Strip that duplication rather than passing an absolute pattern
        # straight to Path.glob(), which raises NotImplementedError on
        # Python 3.13+ instead of just treating it as absolute.
        rel_pattern = rel_pattern.lstrip("/\\")
        root_str = str(root.resolve())
        normalized = rel_pattern.replace("/", "\\")
        if normalized.lower().startswith(root_str.lower()):
            rel_pattern = normalized[len(root_str):].lstrip("/\\")

        try:
            matches = list(root.glob(rel_pattern))[:200]
        except NotImplementedError:
            return (
                f"ERROR: '{pattern}' is not a valid relative pattern under the root. "
                "Don't repeat the root's own absolute path after the prefix — write the "
                "pattern relative to the root itself (e.g. 'ref:**/CinebenchResults.csv')."
            )
        if not matches:
            return "(no matches)"
        prefix = "ref:" if pattern.startswith("ref:") else ""
        return "\n".join(f"{prefix}{m.relative_to(root)}" for m in matches)

    def read_file(self, path: str) -> str:
        target = self._resolve(path, for_write=False)
        if not target.exists() or not target.is_file():
            return f"ERROR: '{path}' is not an existing file."
        try:
            text = _extract_text(target)
        except Exception as exc:
            return f"ERROR reading '{path}': {exc}"
        if len(text) > _READ_FILE_MAX_CHARS:
            return text[:_READ_FILE_MAX_CHARS] + f"\n...[truncated, {len(text)} chars total]"
        return text

    def write_file(self, path: str, content: str) -> str:
        target = self._resolve(path, for_write=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"OK: wrote {len(content)} chars to {path}"

    def run_command(self, cmd: str) -> str:
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=str(self.repo_path),
                capture_output=True,
                text=True,
                timeout=_RUN_COMMAND_TIMEOUT,
            )
            result = (
                f"exit_code={proc.returncode}\n"
                f"stdout:\n{(proc.stdout or '')[:4000]}\n"
                f"stderr:\n{(proc.stderr or '')[:4000]}"
            )
        except subprocess.TimeoutExpired:
            result = f"ERROR: command timed out after {_RUN_COMMAND_TIMEOUT}s"
        self.self_test_log.append(f"$ {cmd}\n{result}")
        return result

    def dispatch(self, name: str, args: dict) -> str:
        try:
            if name == "list_dir":
                return self.list_dir(args.get("path", ""))
            if name == "glob_files":
                return self.glob_files(args.get("pattern", ""))
            if name == "read_file":
                return self.read_file(args.get("path", ""))
            if name == "write_file":
                return self.write_file(args.get("path", ""), args.get("content", ""))
            if name == "run_command":
                return self.run_command(args.get("cmd", ""))
            return f"ERROR: unknown tool '{name}'"
        except _ToolError as exc:
            return f"ERROR: {exc}"
        except Exception as exc:
            logger.exception("Tool '{}' raised unexpectedly", name)
            return f"ERROR: {exc}"


def _estimate_tokens(text: str) -> int:
    """Cheap, deliberately pessimistic token estimate (no tokenizer available):
    CJK/fullwidth chars ~1 token each, everything else ~0.35 token/char."""
    cjk = sum(1 for ch in text if ord(ch) >= 0x2E80)
    return int(cjk + (len(text) - cjk) * 0.35) + 1


def _message_tokens(msg: dict) -> int:
    total = 8 + _estimate_tokens(msg.get("content") or "")
    if msg.get("tool_calls"):
        total += _estimate_tokens(json.dumps(msg["tool_calls"], ensure_ascii=False))
    return total


def _elide_stub(n_chars: int) -> str:
    return (
        f"[earlier tool result ({n_chars} chars) dropped to fit the context window — "
        "call the tool again if you still need it]"
    )


def _compact_messages(messages: list[dict], budget: int, fixed_overhead: int = 0) -> int:
    """Shrink `messages` in place until the estimated size <= budget. Returns
    the number of messages changed. Order: (1) replace old tool results with a
    stub, oldest first; (2) shrink old write_file contents in assistant
    tool_calls; (3) last resort, truncate the newest tool result. The system
    prompt and first user message are never touched."""
    def used() -> int:
        return fixed_overhead + sum(_message_tokens(m) for m in messages)

    changed = 0
    if used() <= budget:
        return 0
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    for i in tool_idx[:-1]:  # keep the newest tool result for now
        content = messages[i].get("content") or ""
        if len(content) > 200:
            messages[i]["content"] = _elide_stub(len(content))
            changed += 1
            if used() <= budget:
                return changed
    for m in messages[2:-1]:
        for call in m.get("tool_calls") or []:
            args = call.get("function", {}).get("arguments")
            if isinstance(args, dict) and len(str(args.get("content", ""))) > 200:
                args["content"] = f"[{len(args['content'])} chars written; dropped to save context]"
                changed += 1
        if changed and used() <= budget:
            return changed
    if tool_idx and used() > budget:
        last = messages[tool_idx[-1]]
        excess_tokens = used() - budget
        content = last.get("content") or ""
        keep = max(500, len(content) - int(excess_tokens * 3) - 200)
        if keep < len(content):
            last["content"] = content[:keep] + f"\n...[truncated from {len(content)} chars to fit the context window]"
            changed += 1
    return changed


async def _call_local_chat(messages: list[dict], model_name: str) -> dict:
    """One tool-calling chat turn against the local LLM server; returns the
    assistant message ({"role", "content", "tool_calls"?}). The wire format
    follows settings.LOCAL_LLM_ENGINE: Ollama's /v1 mangles qwen3-coder's tool
    calls, so Ollama goes through its native /api/chat; llama-server (--jinja)
    gets them right on the OpenAI-compatible endpoint."""
    base = settings.local_base_url.rstrip("/")
    async with httpx.AsyncClient(timeout=_PER_CALL_TIMEOUT) as client:
        if settings.LOCAL_LLM_ENGINE == "ollama":
            resp = await client.post(
                base + "/api/chat",
                json={
                    "model": model_name,
                    "messages": messages,
                    "tools": _tools_schema(),
                    "stream": False,
                    "options": {"temperature": _DRAFT_TEMPERATURE},
                },
            )
            resp.raise_for_status()
            message = resp.json().get("message", {})
        else:
            resp = await client.post(
                base + "/v1/chat/completions",
                json={
                    "model": model_name,
                    "messages": messages,
                    "tools": _tools_schema(),
                    "temperature": _DRAFT_TEMPERATURE,
                },
            )
            resp.raise_for_status()
            message = resp.json()["choices"][0]["message"]
    # Echo back only the fields the API accepts as input — responses also
    # carry server-side extras (e.g. reasoning_content) that don't belong in
    # the next request's history.
    clean: dict = {"role": "assistant", "content": message.get("content") or ""}
    if message.get("tool_calls"):
        clean["tool_calls"] = message["tool_calls"]
    return clean


def _snapshot_tree(root: Path) -> dict[str, str]:
    if not root.exists():
        return {}
    snapshot: dict[str, str] = {}
    for p in root.rglob("*"):
        if p.is_file():
            rel = str(p.relative_to(root))
            try:
                snapshot[rel] = p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                snapshot[rel] = "<binary or unreadable>"
    return snapshot


def _diff_snapshots(before: dict[str, str], after: dict[str, str]) -> tuple[str, set[str]]:
    """Returns (unified diff text, set of top-level folder names touched)."""
    changed_parts: list[str] = []
    touched_top: set[str] = set()
    for key in sorted(set(before) | set(after)):
        b, a = before.get(key, ""), after.get(key, "")
        if a == b:
            continue
        touched_top.add(key.split("/")[0].split("\\")[0])
        diff = difflib.unified_diff(
            b.splitlines(keepends=True), a.splitlines(keepends=True),
            fromfile=f"a/{key}", tofile=f"b/{key}",
        )
        changed_parts.append("".join(diff))
    text = "\n".join(changed_parts) if changed_parts else "(no file changes detected)"
    return text, touched_top


def _self_test_matches_example(example_output: str, self_test_log: list[str]) -> bool:
    """Fuzzy, best-effort check that the model's own self-test run actually
    produced something resembling example_output — used to stop the loop
    from ending on the model's bare say-so (see rule 4 in _SYSTEM_PROMPT,
    which asks for this but has nothing checking it actually happened)."""
    tokens = list(dict.fromkeys(re.findall(r"[A-Za-z0-9_.\-]{3,}", example_output)))
    if not tokens:
        return True
    combined = "\n".join(self_test_log)
    found = sum(1 for t in tokens if t in combined)
    return (found / len(tokens)) >= _VERIFY_MATCH_THRESHOLD


def _fmt_checklist(label: str, items: list[str], detail: str | None = None) -> str | None:
    if not items:
        return None
    line = f"{label}：{'、'.join(items)}"
    if detail:
        line += f"（{detail}）"
    return line


def _normalize_reference_path(reference_path: Path | None) -> tuple[Path | None, str | None]:
    """_Sandbox scopes 'ref:' access to a *directory* root (list_dir/
    glob_files need something to list/glob). A user pointing at a single
    reference file (e.g. one log file, not a folder of them) is a
    legitimate case — use its parent directory as the root instead of
    rejecting it. Returns (root_dir, original_file_name_or_None) so the
    caller can still tell the model exactly which file was meant, instead
    of leaving it to guess among whatever else lives in that directory.
    """
    if reference_path is not None and reference_path.is_file():
        return reference_path.parent, reference_path.name
    return reference_path, None


async def _run_agent_loop(
    task_description: str,
    repo_path: Path,
    reference_path: Path | None,
    attachment_path: str | None,
    tools_context: str,
    model_name: str,
    task_type: str | None = None,
    example_input: str | None = None,
    example_output: str | None = None,
    input_source: list[str] | None = None,
    file_filter: list[str] | None = None,
    filter_detail: str | None = None,
    folder_depth: str | None = None,
    extraction_method: list[str] | None = None,
    calc_method: list[str] | None = None,
    exception_handling: list[str] | None = None,
    comparison_scope: list[str] | None = None,
    output_format: list[str] | None = None,
    completion_report: list[str] | None = None,
    result_format: str | None = None,
    keep_full_log: bool = True,
    additional_notes: str | None = None,
    delivery_format: str = "exe_bat",
    needs_gui: bool = False,
    input_modes: list[str] | None = None,
    base_description: str | None = None,
    test_cases: list[dict] | None = None,
    acceptance_gate: Callable[[_Sandbox], Awaitable[tuple[bool, str]]] | None = None,
) -> tuple[str, _Sandbox]:
    """Runs the tool-calling loop until the model finishes or a hard limit
    is hit. Returns (final_summary_text, sandbox) — raises on abort."""
    reference_root, reference_file_hint = _normalize_reference_path(reference_path)

    sandbox = _Sandbox(repo_path, reference_root)
    # Anything in here must never appear in a web_search query (it would leave
    # the machine): the user's sample data and the local paths.
    web_blocked_terms = [
        line.strip()
        for text in (example_input, example_output)
        for line in (text or "").splitlines()
        if len(line.strip()) >= 6
    ] + [str(p) for p in (reference_root, repo_path) if p is not None]

    if base_description:
        user_parts = [
            "既有需求（這個工具已經依此實作過，這次修改後這些行為都必須維持不變）：\n" + base_description,
            f"本次新增／修改的需求：{task_description}",
        ]
    else:
        user_parts = [f"任務需求：{task_description}"]
    if task_type:
        user_parts.append(f"任務類型：{task_type}")
    if reference_root is not None:
        file_hint_line = (
            f"－ 使用者指定的參考檔案就是：ref:{reference_file_hint}"
            f"（絕對路徑：{reference_path}）\n"
            if reference_file_hint
            else ""
        )
        user_parts.append(
            f"參考資料根目錄：{reference_root}\n"
            + file_hint_line
            + "－ list_dir / glob_files / read_file 這三個工具：用 'ref:' 前綴存取，後面接的路徑/pattern"
            "是相對於這個根目錄，不要再重複整個根目錄路徑（例如 'ref:**/CinebenchResults.csv' 是對的，"
            "'ref:" + str(reference_root) + "\\**\\CinebenchResults.csv' 是錯的，會失敗）。\n"
            "－ run_command 這個工具：是真的 shell，完全不認得 'ref:' 前綴，要用上面這個真實絕對路徑本身。"
        )
    if attachment_path:
        user_parts.append(f"使用者上傳的附件（repo 內相對路徑）：{attachment_path}")

    if example_input and example_output:
        user_parts.append(
            "範例輸入 → 範例輸出（這是正確性的 ground truth，自測時務必實際跑一次確認對上）：\n"
            f"範例輸入：\n{example_input}\n"
            f"範例輸出：\n{example_output}"
        )

    checklist_lines = [
        _fmt_checklist("INPUT-來源型態", input_source or []),
        _fmt_checklist("INPUT-檔案篩選", file_filter or [], filter_detail),
        f"INPUT-資料夾層級：{folder_depth}" if folder_depth else None,
        _fmt_checklist("邏輯-抓取方式", extraction_method or []),
        _fmt_checklist("邏輯-判斷計算", calc_method or []),
        _fmt_checklist("邏輯-例外處理", exception_handling or []),
        _fmt_checklist("邏輯-比較範圍", comparison_scope or []),
        _fmt_checklist("OUTPUT-交付格式", output_format or []),
        _fmt_checklist("OUTPUT-完成回報", completion_report or [], result_format),
        f"OUTPUT-除錯log：{'保留完整執行過程 log' if keep_full_log else '只在出錯時保留 log'}",
    ]
    checklist_lines = [line for line in checklist_lines if line]
    if checklist_lines:
        user_parts.append("使用者勾選的規格（沒列出的項目代表不需要）：\n" + "\n".join(checklist_lines))

    if additional_notes:
        user_parts.append(f"補充說明：{additional_notes}")

    if test_cases:
        rows = []
        for i, c in enumerate(test_cases, 1):
            kind = "必須失敗（非 0 exit code）" if c.get("expect_fail") else "必須成功"
            rows.append(
                f"{i}. 參數：{c.get('args') or '(無)'}"
                + (f"｜stdin：{c['stdin']}" if c.get("stdin") else "")
                + f"｜{kind}"
                + (f"｜預期輸出：{c['expected']}" if c.get("expected") else "")
                + (f"（比對：{c.get('match', 'exact')}）" if c.get("expected") else "")
            )
        user_parts.append(
            "驗收案例（使用者提供的標準答案；你結束後系統會用這些案例自動跑你交付的成品，全部通過才算完成，"
            "所以請讓每一筆都通過，且要真的實作邏輯，不可以把答案寫死）：\n" + "\n".join(rows)
        )

    user_parts.append(tools_context)

    messages: list[dict] = [
        {
            "role": "system",
            "content": _SYSTEM_PROMPT
            + _delivery_rules(delivery_format, needs_gui, input_modes)
            + (web_tools.WEB_RULES_PROMPT if web_tools.web_enabled() else ""),
        },
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]

    deadline = asyncio.get_event_loop().time() + _MAX_TASK_SECONDS
    verify_retries_used = 0
    accept_retries_used = 0
    for step in range(_MAX_STEPS):
        if asyncio.get_event_loop().time() > deadline:
            raise TimeoutError(f"Exceeded {_MAX_TASK_SECONDS}s wall-clock budget after {step} step(s).")

        n_changed = _compact_messages(
            messages, _CONTEXT_BUDGET_TOKENS, _estimate_tokens(json.dumps(_tools_schema(), ensure_ascii=False))
        )
        if n_changed:
            logger.info("dev_agent step {}: compacted {} message(s) to stay under context budget", step, n_changed)

        try:
            message = await _call_local_chat(messages, model_name)
        except (httpx.TimeoutException, httpx.HTTPStatusError) as exc:
            raise TimeoutError(f"Local LLM call failed/timed out at step {step}: {exc}") from exc

        tool_calls = message.get("tool_calls") or []
        messages.append(message)

        if not tool_calls:
            content = message.get("content", "").strip()
            if acceptance_gate is not None:
                gate_ok, gate_feedback = await acceptance_gate(sandbox)
                if (
                    not gate_ok
                    and accept_retries_used < _MAX_ACCEPT_RETRIES
                    and step < _MAX_STEPS - 1
                ):
                    accept_retries_used += 1
                    logger.info("dev_agent acceptance failed; retry {}/{}", accept_retries_used, _MAX_ACCEPT_RETRIES)
                    messages.append({"role": "user", "content": gate_feedback})
                    continue
                return content, sandbox
            if (
                example_output
                and verify_retries_used < _MAX_VERIFY_RETRIES
                and step < _MAX_STEPS - 1
                and not _self_test_matches_example(example_output, sandbox.self_test_log)
            ):
                verify_retries_used += 1
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "自動比對發現你的自測結果跟範例輸出對不太起來——"
                            "請重新檢查邏輯，並用 run_command 再實際跑一次範例輸入，"
                            "確認輸出真的符合範例輸出後才能結束（不要只是重複宣告已經測過）。"
                        ),
                    }
                )
                continue
            return content, sandbox

        for call in tool_calls:
            fn = call.get("function", {})
            name = fn.get("name", "")
            args = fn.get("arguments", {})
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:
                    args = {}
            logger.info("dev_agent tool call: {}({})", name, args)
            if name in web_tools.WEB_TOOL_NAMES:
                result = await web_tools.run_web_tool(name, args, web_blocked_terms)
            else:
                result = sandbox.dispatch(name, args)
            tool_msg = {"role": "tool", "content": result}
            if call.get("id"):  # OpenAI format pairs results by id; Ollama's native one has none
                tool_msg["tool_call_id"] = call["id"]
            messages.append(tool_msg)

    raise TimeoutError(f"Exceeded {_MAX_STEPS} tool-call steps without finishing.")


async def _notify_failure(project_name: str, model_name: str, kind: str, detail: str, task_description: str) -> None:
    """Failures must never be silent: the task runs fire-and-forget, so the UI
    has no other way to learn it died. Sends Telegram (regardless of the form's
    notify flag, which only governs the success report) and drops a Dashboard
    todo. Each channel is best-effort and independent."""
    from backend.tasks.project_sync import _send_relay

    short_task = task_description.strip().replace("\n", " ")[:80]
    text = (
        f"❌ dev-agent（{model_name}）{kind}：{project_name}\n"
        f"需求：{short_task}\n原因：{detail[:600]}"
    )
    try:
        await _send_relay(text)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to send dev-agent failure notification: {}", exc)
    try:
        async with async_session_maker() as db:
            await crud.create_todo(
                db,
                content=f"dev-agent {kind}（{project_name}）：{short_task} — {detail[:200]}",
                source="dev_agent",
                raw_input=detail[:2000],
            )
            await db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to create dev-agent failure todo: {}", exc)


async def run_dev_agent_task(**kwargs) -> dict:
    """Public entry point (same keyword args as _run_dev_agent_task_inner).
    Backstop so ANY failure — including ones outside the agent loop, like
    review/build/DB errors — reaches the user instead of dying inside the
    fire-and-forget asyncio task."""
    try:
        result = await _run_dev_agent_task_inner(**kwargs)
    except Exception as exc:
        logger.exception("dev_agent task crashed for '{}'", kwargs.get("project_name"))
        await _notify_failure(
            kwargs.get("project_name", "?"), kwargs.get("local_model") or _DEFAULT_LOCAL_MODEL,
            "執行崩潰", str(exc) or type(exc).__name__, kwargs.get("task_description", ""),
        )
        return {"status": "crashed", "error": str(exc)}
    if result.get("status") in ("aborted", "no_changes"):
        kind = "自動執行失敗" if result["status"] == "aborted" else "完成但沒有任何檔案變更"
        detail = result.get("error") or result.get("summary") or "（沒有更多資訊）"
        await _notify_failure(
            kwargs.get("project_name", "?"), kwargs.get("local_model") or _DEFAULT_LOCAL_MODEL,
            kind, str(detail), kwargs.get("task_description", ""),
        )
    return result


async def _run_dev_agent_task_inner(
    *,
    project_name: str,
    task_description: str,
    repo_path: str,
    target_tool_name: str | None = None,
    new_tool_name: str | None = None,
    reference_path: str | None = None,
    attachment_path: str | None = None,
    task_type: str | None = None,
    example_input: str | None = None,
    example_output: str | None = None,
    input_source: list[str] | None = None,
    file_filter: list[str] | None = None,
    filter_detail: str | None = None,
    folder_depth: str | None = None,
    extraction_method: list[str] | None = None,
    calc_method: list[str] | None = None,
    exception_handling: list[str] | None = None,
    comparison_scope: list[str] | None = None,
    output_format: list[str] | None = None,
    completion_report: list[str] | None = None,
    result_format: str | None = None,
    keep_full_log: bool = True,
    additional_notes: str | None = None,
    local_model: str | None = None,
    notify: str = "default",
    delivery_format: str = "exe_bat",
    needs_gui: bool = False,
    input_modes: list[str] | None = None,
    base_description: str | None = None,
    test_cases: list[dict] | None = None,
    cases_waived_reason: str | None = None,
    spec: dict | None = None,
) -> dict:
    """Entry point — fire-and-forget background task, called right after a
    dev-task form submission. Drafts+writes+self-tests via the local model,
    then hands off to Claude Code (_run_review) for the confidence gate."""
    from backend.tasks.project_sync import write_instruction

    model_name = local_model or _DEFAULT_LOCAL_MODEL
    drafted_by = f"{model_name}-local"

    repo = Path(repo_path)
    ref = Path(reference_path) if reference_path else None
    tools_root = repo / "tools"

    async with async_session_maker() as db:
        existing_tools = await crud.list_tools(db)
    tools_context_lines = [f"- {t.name}（{t.repo_relative_path}）：{t.description or ''}" for t in existing_tools]
    if target_tool_name:
        tools_context = f"使用者已指定目標工具：{target_tool_name}（在 tools/{target_tool_name}/ 下修改）。"
    elif new_tool_name:
        tools_context = f"使用者要求建立新工具，建議資料夾：tools/{new_tool_name}/。"
    else:
        tools_context = (
            "使用者沒有指定目標工具。現有工具列表：\n" + ("\n".join(tools_context_lines) or "（目前沒有任何工具）")
            + "\n請自行判斷這是修改既有工具還是要新建一個（新建的話，在 tools/ 下取一個合理的資料夾名稱）。"
        )

    before_snapshot = _snapshot_tree(tools_root)

    # Acceptance gate: runs the user's cases against the shipped launcher (no LLM).
    # state is read again after the loop to build the report / final verdict.
    accept: dict = {"summary": None, "build": None, "slug": None, "retries": 0}

    async def _gate(live_sandbox: "_Sandbox") -> tuple[bool, str]:
        _, touched = _diff_snapshots(before_snapshot, _snapshot_tree(tools_root))
        slug = target_tool_name or new_tool_name or (sorted(touched)[0] if touched else None)
        if slug is None:
            return False, "你還沒有在 tools/ 底下建立任何檔案。請先把工具寫出來，再自測。"
        accept["slug"] = slug
        accept["runs"] = accept.get("runs", 0) + 1
        exe_mode = delivery_format == "exe_bat"
        if exe_mode:
            build = await _build_exe_package(repo, slug, live_sandbox, needs_gui)
            accept["build"] = build
            if not build["ok"]:
                return False, (
                    "系統在你結束後自動把 .py 打包成 exe，但失敗了，請修正（常見原因：用了標準函式庫以外的套件、"
                    "語法錯誤、bat 與主程式檔名對不上）：\n" + build["text"]
                )
            folder = repo / "release" / slug
        else:
            folder = repo / "tools" / slug
        bats = sorted(folder.glob("run_*.bat")) or sorted(folder.glob("*.bat"))
        if not bats:
            return False, f"{folder} 底下找不到 .bat 啟動檔，請建立 run_{slug}.bat。"
        result = await asyncio.to_thread(acceptance.run_acceptance, bats[0], test_cases or [], strip_path=exe_mode)
        accept["summary"] = result
        if result["all_ok"]:
            return True, ""
        return False, acceptance.feedback_for_model(result)

    use_gate = bool(test_cases)

    try:
        summary, sandbox = await _run_agent_loop(
            task_description, repo, ref, attachment_path, tools_context,
            model_name,
            task_type=task_type,
            example_input=example_input, example_output=example_output,
            input_source=input_source, file_filter=file_filter, filter_detail=filter_detail,
            folder_depth=folder_depth,
            extraction_method=extraction_method, calc_method=calc_method,
            exception_handling=exception_handling, comparison_scope=comparison_scope,
            output_format=output_format, completion_report=completion_report,
            result_format=result_format, keep_full_log=keep_full_log,
            additional_notes=additional_notes,
            delivery_format=delivery_format, needs_gui=needs_gui, input_modes=input_modes,
            base_description=base_description, test_cases=test_cases,
            acceptance_gate=_gate if use_gate else None,
        )
    except Exception as exc:
        logger.error("dev_agent task aborted for '{}': {}", project_name, exc)
        await write_instruction(
            project_name,
            f"dev-agent（{model_name}）自動執行失敗（{exc}）——原始需求：{task_description}",
        )
        return {"status": "aborted", "error": str(exc)}

    logger.info("dev_agent loop finished for '{}' ({} self-test run(s)); starting review.", project_name, len(sandbox.self_test_log))
    after_snapshot = _snapshot_tree(tools_root)
    diff_text, touched_top = _diff_snapshots(before_snapshot, after_snapshot)

    tool_slug = target_tool_name or new_tool_name or (sorted(touched_top)[0] if touched_top else None)
    if tool_slug is None:
        logger.warning(
            "dev_agent task for '{}' produced no file changes. Model summary: {}",
            project_name, summary,
        )
        summary_text = (summary or "（local model 沒有留下文字總結）")[:1500]
        await write_instruction(
            project_name,
            f"dev-agent（{model_name}）執行完成但沒有偵測到任何檔案變更，需要人工檢查——原始需求：{task_description}"
            f"｜模型結束前的總結：{summary_text}",
        )
        return {"status": "no_changes", "summary": summary}

    async with async_session_maker() as db:
        tool = await crud.get_tool_by_name(db, tool_slug)
        if tool is None:
            tool = await crud.create_tool(
                db,
                name=tool_slug,
                display_name=tool_slug,
                repo_relative_path=f"tools/{tool_slug}",
                reference_path=reference_path,
            )
        model_log = "\n\n".join(sandbox.self_test_log) or "(local model 沒有呼叫 run_command 自測)"
        # The gate already built + ran the cases on the final files; only build here
        # when there was no gate (cases waived).
        build_note = accept["build"] if use_gate else None
        if build_note is None and delivery_format == "exe_bat":
            build_note = await _build_exe_package(repo, tool_slug, sandbox, needs_gui)
        acc_summary = accept["summary"] if use_gate else None
        rounds = max(0, accept.get("runs", 1) - 1)
        report = acceptance.report_markdown(
            tool_slug, acc_summary,
            build_text=build_note["text"] if build_note else None,
            rounds=rounds,
            waived_reason=None if use_gate else (cases_waived_reason or "沒有提供驗收案例"),
        )
        shipped = build_note is not None and build_note["ok"]
        report_dir = repo / "release" / tool_slug if shipped else repo / "tools" / tool_slug
        try:
            report_dir.mkdir(parents=True, exist_ok=True)
            (report_dir / "TEST_REPORT.md").write_text(report, encoding="utf-8")
            if spec:
                (repo / "tools" / tool_slug / "TASK_SPEC.json").write_text(
                    json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8"
                )
        except OSError as exc:
            logger.error("Could not write TEST_REPORT.md/TASK_SPEC.json for '{}': {}", tool_slug, exc)
        # The reviewer reads the system-generated report first; the model's own
        # self-test log comes after it and is explicitly secondary.
        self_test_result = report + "\n\n【模型自己的自測紀錄（僅供參考，結果以上面的報告為準）】\n" + model_log

        block_reasons: list[str] = []
        if use_gate and not (acc_summary and acc_summary["all_ok"]):
            passed, total = (acc_summary["passed"], acc_summary["total"]) if acc_summary else (0, len(test_cases or []))
            block_reasons.append(f"驗收未通過：{passed}/{total} 筆案例通過（已退回修正 {rounds} 輪）")
        if delivery_format == "exe_bat" and build_note is not None and not build_note["ok"]:
            block_reasons.append("exe 打包失敗")
        force_block_reason = "；".join(block_reasons) or None
        change_log = await crud.create_tool_change_log(
            db,
            tool_id=tool.id,
            change_summary=summary or "(local model 沒有留下文字總結)",
            change_reason=task_description,
            diff_text=diff_text,
            drafted_by=drafted_by,
            self_test_result=self_test_result,
            reference_path=reference_path,
        )
        await db.commit()
        change_log_id = change_log.id

    review = await _run_review(
        change_log_id=change_log_id,
        repo_path=repo,
        change_summary=summary,
        diff_text=diff_text,
        self_test_result=self_test_result,
        force_block_reason=force_block_reason,
    )

    if build_note is not None:
        review["build"] = build_note
    review["acceptance"] = (
        {"passed": acc_summary["passed"], "total": acc_summary["total"], "all_ok": acc_summary["all_ok"], "rounds": rounds}
        if acc_summary
        else {"waived": cases_waived_reason or "沒有提供驗收案例"}
    )
    review["report_path"] = str(report_dir / "TEST_REPORT.md")
    if notify == "default":
        await _notify_result(tool_slug, review, model_name)

    return {"status": "completed", "tool": tool_slug, "review": review}


_BUILD_PYTHON = Path(__file__).resolve().parents[2] / "tools" / "exe_build" / ".venv" / "Scripts" / "python.exe"
_BUILD_SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "exe_build" / "build_exe.py"
_BUILD_TIMEOUT = 900.0
# [/\x5c] = "/" or "\" (written as \x5c so the backslash can't be mangled by quoting layers)
_BAT_RUN_RE = re.compile(r"^\$\s*(?:\.[/\x5c])?(?:[\w.\-]+[/\x5c])*(run_[\w.\-]*\.bat|[\w.\-]+\.bat)(?:\s+(.*))?$")


def _smoke_args_from_log(self_test_log: list[str], tool_slug: str) -> list[str]:
    """Argument strings of the model's own successful runs of the tool (via its
    .bat, or `python <tool>.py ...` when it skipped the bat), replayed against
    the built exe to prove it behaves like the source."""
    out: list[str] = []
    # [/\x5c] = "/" or "\" (the backslash is spelled \x5c so quoting layers can't mangle it)
    py_run_re = re.compile(
        r"^\$\s*(?:python3?|py)\s+(?:-X\s+\S+\s+)?\"?(?:[^\s\"]*[/\x5c])?"
        + re.escape(tool_slug)
        + r"\.py\"?(?:\s+(.*))?$"
    )
    for entry in self_test_log:
        head, _, rest = entry.partition("\n")
        if not rest.startswith("exit_code=0"):
            continue
        head = head.strip()
        if any(op in head for op in ("&&", "||", "|", ">", "<")):
            continue
        if (m := _BAT_RUN_RE.match(head)) is not None:
            args = (m.group(2) or "").strip()
        elif (m := py_run_re.match(head)) is not None:
            args = (m.group(1) or "").strip()
        else:
            continue
        if args and args not in out:
            out.append(args)
    return out[:5]


async def _build_exe_package(repo: Path, tool_slug: str, sandbox: "_Sandbox", needs_gui: bool) -> dict:
    """Deterministic post-step: PyInstaller exe + release folder + smoke replay.
    Never raises; returns {"ok": bool, "text": str} for the reviewer/notification."""
    if not _BUILD_PYTHON.is_file() or not _BUILD_SCRIPT.is_file():
        return {"ok": False, "text": "略過：找不到建置環境 tools/exe_build/.venv，沒有打包 exe。"}
    if not (repo / "tools" / tool_slug).is_dir():
        return {"ok": False, "text": f"略過：tools/{tool_slug}/ 不存在。"}
    cmd = [str(_BUILD_PYTHON), "-X", "utf8", str(_BUILD_SCRIPT), "--repo", str(repo), "--tool", tool_slug]
    if needs_gui:
        cmd.append("--gui")
    for args in _smoke_args_from_log(sandbox.self_test_log, tool_slug):
        cmd += ["--smoke", args]

    def _go() -> subprocess.CompletedProcess:
        return subprocess.run(cmd, capture_output=True, timeout=_BUILD_TIMEOUT)

    try:
        proc = await asyncio.to_thread(_go)
    except Exception as exc:  # noqa: BLE001 - includes TimeoutExpired
        logger.error("exe build crashed for '{}': {}", tool_slug, exc)
        return {"ok": False, "text": f"打包程序出錯：{exc}"}
    raw = proc.stdout.decode("utf-8", errors="replace").strip()
    try:
        data = json.loads(raw)
    except ValueError:
        logger.error("exe build gave unparsable output for '{}': {}", tool_slug, raw[-500:])
        return {"ok": False, "text": "打包失敗（輸出無法解析）：" + (raw or proc.stderr.decode("utf-8", errors="replace"))[-600:]}
    if not data.get("ok"):
        text = "打包失敗：" + str(data.get("error", "未知錯誤"))
        if data.get("pyinstaller_tail"):
            text += "\n" + data["pyinstaller_tail"][-600:]
        for sm in data.get("smoke", []):
            if not sm.get("match"):
                text += f"\n參數 {sm['args']}：exe 輸出 {sm.get('stdout_exe')!r} ≠ 原始輸出 {sm.get('stdout_source')!r}"
        logger.warning("exe build failed for '{}': {}", tool_slug, text)
        return {"ok": False, "text": text}
    n = len(data.get("smoke", []))
    text = (
        f"成功：{data['exe']}（{data['exe_mb']} MB），出貨資料夾 {data['release_dir']}。"
        + (f"在沒有 Python 的環境重跑 {n} 組自測，輸出都與原始工具一致。" if n else "沒有可重播的 bat 自測，未做 exe 輸出比對。")
        + "".join(f"\n警告：{w}" for w in data.get("warnings", []))
    )
    logger.info("exe build ok for '{}': {}", tool_slug, data["exe"])
    return {"ok": True, "text": text}


_CONFIDENCE_RE = re.compile(r"CONFIDENCE:\s*([0-9.]+)", re.IGNORECASE)
_VERDICT_RE = re.compile(r"VERDICT:\s*(landed|blocked)", re.IGNORECASE)

_REVIEW_NOTIFY_CHARS = 3000


def _tidy_review_text(output: str) -> str:
    """Drop the machine-readable CONFIDENCE/VERDICT lines (shown in the header
    instead) so the human-readable reasoning gets the whole character budget."""
    lines = [
        ln for ln in (output or "").splitlines()
        if not _CONFIDENCE_RE.match(ln.strip()) and not _VERDICT_RE.match(ln.strip())
    ]
    return "\n".join(lines).strip()


_REVIEW_PROMPT_TEMPLATE = """你是資深工程師，正在審查一個工廠測試工具的變更，這個變更由一個 local 模型自動草擬完成，你的工作是把關。

變更摘要：
{change_summary}

Diff：
{diff_text}

自測結果：
{self_test_result}

請檢查這個 diff 是否合理、有沒有明顯錯誤或遺漏，必要時可以自己在這個 repo 底下讀檔案/執行指令驗證。最後，在回覆的最後兩行，精確用這個格式輸出（不要有其他文字混在這兩行）：
CONFIDENCE: <0.0 到 1.0 之間的數字>
VERDICT: <landed 或 blocked>
"""


async def _run_review(
    change_log_id: uuid.UUID,
    repo_path: Path,
    change_summary: str,
    diff_text: str,
    self_test_result: str,
    force_block_reason: str | None = None,
) -> dict:
    from backend.tasks.claude_wake import _run_claude

    prompt = _REVIEW_PROMPT_TEMPLATE.format(
        change_summary=change_summary[:4000],
        diff_text=diff_text[:8000],
        self_test_result=self_test_result[:6000],
    )

    review_source = "claude-code"
    result = await _run_claude(prompt, str(repo_path), timeout=600.0)
    output = result.get("output", "") if result.get("ok") else ""

    if not result.get("ok"):
        logger.warning("Claude Code review failed ({}), falling back to cloud tier.", result.get("error"))
        try:
            from backend.main import get_model_router

            router = get_model_router()
            output = await router.chat("complex_reasoning", [{"role": "user", "content": prompt}])
            review_source = "cloud-fallback:complex_reasoning"
        except Exception as exc:
            logger.error("Review cloud fallback also failed: {}", exc)
            output = ""

    confidence_match = _CONFIDENCE_RE.search(output)
    verdict_match = _VERDICT_RE.search(output)
    if confidence_match and verdict_match:
        confidence = max(0.0, min(1.0, float(confidence_match.group(1))))
        verdict = verdict_match.group(1).lower()
    else:
        confidence = 0.0
        verdict = "blocked"
        output = (output or "") + "\n\n(審查回覆無法解析出 CONFIDENCE/VERDICT，預設視為 blocked。)"

    status = "landed" if (verdict == "landed" and confidence >= _CONFIDENCE_THRESHOLD) else "blocked"
    # Keep the review's *opening* (its conclusion and the fix list), not its
    # tail: the last chars are just the CONFIDENCE/VERDICT lines already parsed
    # above, and cutting from the front used to start the Telegram message
    # mid-sentence. Telegram's hard limit is 4096 chars, so 3000 leaves room
    # for the header line.
    blocked_reason = None if status == "landed" else _tidy_review_text(output)[:_REVIEW_NOTIFY_CHARS]
    if force_block_reason:
        # The system's own checks (acceptance cases / exe build) outrank the reviewer's opinion.
        status = "blocked"
        blocked_reason = (force_block_reason + "\n\n" + _tidy_review_text(output))[:_REVIEW_NOTIFY_CHARS]
    logger.info(
        "dev_agent review done: status={} confidence={:.2f} source={}",
        status, confidence, review_source,
    )

    async with async_session_maker() as db:
        await crud.update_tool_change_log_review(
            db,
            change_log_id=change_log_id,
            review_source=review_source,
            confidence_score=confidence,
            status=status,
            blocked_reason=blocked_reason,
        )
        await db.commit()

    return {
        "status": status,
        "confidence": confidence,
        "review_source": review_source,
        "reason": blocked_reason,
    }


async def _notify_result(tool_slug: str, review: dict, model_name: str) -> None:
    from backend.tasks.project_sync import _send_relay

    icon = "✅" if review["status"] == "landed" else "⚠️"
    text = (
        f"{icon} dev-agent（{model_name}）完成「{tool_slug}」\n"
        f"狀態：{review['status']}（信心分數 {review['confidence']:.2f}，審查來源 {review['review_source']}）"
    )
    acc = review.get("acceptance")
    if acc:
        if acc.get("waived"):
            text += f"\n\n🧪 驗收：未驗收（{acc['waived']}）"
        else:
            text += f"\n\n🧪 驗收案例：{acc['passed']}/{acc['total']} 通過{'✅' if acc['all_ok'] else '❌'}（退回修正 {acc['rounds']} 輪）"
    if review.get("report_path"):
        text += f"\n📄 測試報告：{review['report_path']}"
    build = review.get("build")
    if build:
        text += f"\n\n📦 exe：{'✅' if build['ok'] else '❌'} {build['text'][:600]}"
    if review.get("reason"):
        text += f"\n\n{review['reason']}"
        if len(review["reason"]) >= _REVIEW_NOTIFY_CHARS:
            text += "\n…（內容過長已截斷，完整審查結果在 tool_change_logs.blocked_reason）"
    try:
        await _send_relay(text)
    except Exception as exc:
        logger.error("Failed to send dev-agent result notification: {}", exc)
