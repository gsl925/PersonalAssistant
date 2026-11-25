"""Package one factory tool into a single-file Windows exe plus its .bat launcher.

Run it with the dedicated build venv (PyInstaller is installed only there):

    tools\\exe_build\\.venv\\Scripts\\python.exe tools\\exe_build\\build_exe.py ^
        --repo D:\\_SideProject\\factory-tools --tool sn_converter ^
        --smoke "C3FC0100" --smoke "82160200"

What it does (all deterministic - no LLM involved):
  1. finds <repo>\\tools\\<tool>\\<tool>.py (or the one .py with a __main__ block)
     and the launcher .bat next to it;
  2. builds <tool>.exe with PyInstaller (--onefile);
  3. rebuilds <repo>\\release\\<tool>\\ from scratch with exe + bat + SPEC.md,
     pointing the release .bat at the exe instead of "python <tool>.py";
  4. smoke test: for every --smoke ARGS, runs the release .bat with a stripped
     PATH (no Python reachable, like a production PC) and the source .bat, and
     checks that stdout and exit code are identical.

Prints one JSON object on stdout; exit code 0 only if everything succeeded.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

BUILD_TIMEOUT = 600
RUN_TIMEOUT = 60
HERE = Path(__file__).resolve().parent
WORK_ROOT = HERE / "work"


def _find_entry(tool_dir: Path, tool: str, warnings: list[str]) -> Path | None:
    exact = tool_dir / f"{tool}.py"
    if exact.is_file():
        return exact
    candidates = [
        p for p in sorted(tool_dir.glob("*.py"))
        if not p.name.startswith("test_") and "__main__" in p.read_text(encoding="utf-8", errors="replace")
    ]
    if not candidates:
        return None
    if len(candidates) > 1:
        warnings.append(f"multiple entry candidates {[c.name for c in candidates]}; using {candidates[0].name}")
    return candidates[0]


def _find_bat(tool_dir: Path, tool: str) -> Path | None:
    for name in (f"run_{tool}.bat", f"{tool}.bat"):
        if (tool_dir / name).is_file():
            return tool_dir / name
    bats = sorted(tool_dir.glob("*.bat"))
    return bats[0] if bats else None


_PY_CALL = re.compile(
    r'(?im)^(\s*)(?:python3?|py(?:\s+-3)?)\s+"?(%~dp0)?([^"\s%]+?)\.py"?(?=\s|$)'
)


def _point_bat_at_exe(text: str, exe_name: str) -> tuple[str, bool]:
    """Rewrite `python "%~dp0x.py" %*` lines to call the sibling exe."""
    changed = False

    def repl(m: re.Match) -> str:
        nonlocal changed
        changed = True
        return f'{m.group(1)}"%~dp0{exe_name}"'

    return _PY_CALL.sub(repl, text), changed


def _run(cmd: list[str], *, env: dict | None = None, cwd: Path | None = None, timeout: int = RUN_TIMEOUT):
    try:
        p = subprocess.run(
            cmd, capture_output=True, timeout=timeout, env=env, cwd=str(cwd) if cwd else None,
        )
    except subprocess.TimeoutExpired:
        return -1, "", f"timed out after {timeout}s"
    dec = lambda b: b.decode("utf-8", errors="replace").replace("\r\n", "\n").strip()
    return p.returncode, dec(p.stdout), dec(p.stderr)


def _stripped_env() -> dict:
    root = os.environ.get("SystemRoot", r"C:\Windows")
    return {"SystemRoot": root, "PATH": rf"{root}\System32", "TEMP": os.environ.get("TEMP", rf"{root}\Temp")}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True, help="factory-tools repo root")
    ap.add_argument("--tool", required=True, help="tool folder name under tools/")
    ap.add_argument("--gui", action="store_true", help="windowed exe (no console)")
    ap.add_argument("--smoke", action="append", default=[], help="argument string for one smoke run")
    a = ap.parse_args()

    repo = Path(a.repo).resolve()
    tool_dir = repo / "tools" / a.tool
    res: dict = {"ok": False, "tool": a.tool, "warnings": [], "smoke": []}

    def fail(msg: str) -> int:
        res["error"] = msg
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 1

    if not tool_dir.is_dir():
        return fail(f"tool folder not found: {tool_dir}")
    entry = _find_entry(tool_dir, a.tool, res["warnings"])
    if entry is None:
        return fail(f"no Python entry script (.py with __main__) in {tool_dir}")
    bat = _find_bat(tool_dir, a.tool)
    if bat is None:
        return fail(f"no .bat launcher in {tool_dir}")

    work = WORK_ROOT / a.tool
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    cmd = [
        sys.executable, "-m", "PyInstaller", "--onefile", "--noconfirm", "--clean",
        "--name", a.tool, "--distpath", str(work / "dist"), "--workpath", str(work / "build"),
        "--specpath", str(work), "--paths", str(tool_dir),
        # UTF-8 mode baked in: stdout/stderr/files default to UTF-8 even when piped, matching `chcp 65001` in the .bat.
        "--python-option", "X utf8",
    ]
    if a.gui:
        cmd.append("--noconsole")
    cmd.append(str(entry))
    code, out, err = _run(cmd, cwd=tool_dir, timeout=BUILD_TIMEOUT)
    exe = work / "dist" / f"{a.tool}.exe"
    if code != 0 or not exe.is_file():
        res["pyinstaller_tail"] = (err or out)[-1500:]
        return fail("PyInstaller build failed")

    release = repo / "release" / a.tool
    shutil.rmtree(release, ignore_errors=True)
    release.mkdir(parents=True)
    shutil.copy2(exe, release / exe.name)
    bat_text = bat.read_text(encoding="utf-8", errors="replace")
    new_text, changed = _point_bat_at_exe(bat_text, exe.name)
    if not changed and exe.name.lower() not in bat_text.lower():
        res["warnings"].append("launcher .bat never references the exe or a python call; copied unchanged")
    (release / bat.name).write_bytes(new_text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8"))
    spec = tool_dir / "SPEC.md"
    if spec.is_file():
        shutil.copy2(spec, release / "SPEC.md")
    else:
        res["warnings"].append("no SPEC.md in the tool folder")
    # Settings files the field is meant to edit (read next to the exe at run time).
    for ini in sorted(tool_dir.glob("*.ini")):
        shutil.copy2(ini, release / ini.name)
        res.setdefault("copied_settings", []).append(ini.name)

    res.update(
        exe=str(release / exe.name), exe_mb=round(exe.stat().st_size / 1048576, 1),
        release_dir=str(release), bat=bat.name,
    )

    all_match = True
    for args in a.smoke:
        argv = shlex.split(args, posix=False)
        rc_exe, out_exe, err_exe = _run([str(release / bat.name), *argv], env=_stripped_env())
        rc_src, out_src, err_src = _run([str(bat), *argv])
        match = rc_exe == rc_src and out_exe == out_src
        all_match &= match
        res["smoke"].append({
            "args": args, "match": match, "exit_code_exe": rc_exe, "exit_code_source": rc_src,
            "stdout_exe": out_exe[:300], "stdout_source": out_src[:300],
            **({"stderr_exe": err_exe[:300]} if err_exe else {}),
        })
    if a.smoke and not all_match:
        res["error"] = "release exe output differs from the source tool for at least one smoke run"
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 1

    res["ok"] = True
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
