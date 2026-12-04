"""Execute user-authorized project commands in a disposable copy."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from local_workspace import file_path, tracked_files
from config import PROJECT_COMMAND_TIMEOUT, WORKER_COMMAND_TIMEOUT, KILL_WAIT_TIMEOUT

MANIFEST = "workflow-checks.json"
PROJECT_CHECK_TIMEOUT = PROJECT_COMMAND_TIMEOUT
KINDS = {"setup", "build", "unit", "smoke", "browser"}
EXECUTABLES = {"node", "npm", "pnpm", "yarn", "uv", "pytest", "go", "cargo", "dotnet", "java", "mvn", "gradle"}


def available_executables():
    return ["python", *(name for name in sorted(EXECUTABLES) if shutil.which(name))]


def evidence(name, kind, ok, detail):
    return {"kind": "project_command", "command_kind": kind, "command_id": name, "ok": ok, "detail": detail}


def _argv(command):
    if not isinstance(command, list) or not 1 <= len(command) <= 30 or any(
        not isinstance(arg, str) or not arg or len(arg) > 500 or re.search(r'[&|<>^%!\r\n\x00"]', arg)
        for arg in command
    ):
        raise ValueError("项目命令须提供参数数组，不接受 Shell 表达式")
    executable, *args = command
    if executable in {"python", "python3"}:
        return [sys.executable, "-E", "-s", *args]
    if executable not in EXECUTABLES:
        raise ValueError("不支持的项目命令：" + executable)
    resolved = shutil.which(executable)
    if not resolved:
        raise ValueError("本机缺少运行工具：" + executable)
    return [str(Path(resolved).resolve()), *args]


def command_environment(temp_dir):
    environment = {key: os.environ[key] for key in (
        "PATH", "SystemRoot", "WINDIR", "PATHEXT", "USERPROFILE", "HOME",
        "APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
        "PLAYWRIGHT_BROWSERS_PATH", "WORKFLOW_BROWSER_CHANNEL"
    ) if key in os.environ}
    temp_path = str(temp_dir.resolve())
    environment.update(PYTHONIOENCODING="utf-8", CI="true", TEMP=temp_path, TMP=temp_path, TMPDIR=temp_path)
    return environment


def _execute(root, command, timeout=PROJECT_CHECK_TIMEOUT):
    args = _argv(command)
    options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
               else {"start_new_session": True})
    with tempfile.TemporaryDirectory(dir=root.parent) as temp_dir, tempfile.TemporaryFile(dir=temp_dir) as output:
        with subprocess.Popen(args, cwd=root, env=command_environment(Path(temp_dir)), stdin=subprocess.DEVNULL,
                              stdout=output, stderr=subprocess.STDOUT, **options) as proc:
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    killer = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
                    try:
                        subprocess.run([str(killer), "/PID", str(proc.pid), "/T", "/F"],
                                       timeout=KILL_WAIT_TIMEOUT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except (OSError, subprocess.TimeoutExpired):
                        proc.kill()
                else:
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                return False, f"命令运行超过 {timeout} 秒"
            size = output.seek(0, os.SEEK_END)
            output.seek(max(size - 5000, 0))
            detail = output.read().decode("utf-8", errors="replace").strip()
            return proc.returncode == 0, detail or f"退出码 {proc.returncode}"


def _copy(root, destination):
    for name, source in tracked_files(root):
        target = file_path(destination, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def run_worker_command(root, changes, command):
    try:
        with tempfile.TemporaryDirectory() as scratch:
            stage = Path(scratch)
            _copy(root, stage)
            for name, content in changes.items():
                path = file_path(stage, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8", newline="")
            ok, detail = _execute(stage, command, timeout=WORKER_COMMAND_TIMEOUT)
        return {"ok": ok, "detail": detail}
    except (ValueError, OSError) as exc:
        return {"ok": False, "detail": str(exc)}


def _manifest(root, web_product):
    data = json.loads((root / MANIFEST).read_text(encoding="utf-8"))
    commands = data.get("commands") if isinstance(data, dict) else None
    if not isinstance(commands, list) or not 1 <= len(commands) <= 12:
        raise ValueError("workflow-checks.json 应包含 1–12 个 commands")
    names, kinds = set(), set()
    for entry in commands:
        if not isinstance(entry, dict):
            raise ValueError("检查项须为对象")
        name, kind = entry.get("id"), entry.get("kind")
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", name) or name in names:
            raise ValueError("检查 ID 须唯一，使用字母、数字、下划线或短横线")
        if not isinstance(kind, str) or kind not in KINDS:
            raise ValueError("检查类型须为 setup、build、unit、smoke 或 browser")
        _argv(entry.get("argv"))
        names.add(name)
        kinds.add(kind)
    required = {"unit", "smoke"} | ({"browser"} if web_product else set())
    if required - kinds:
        raise ValueError("缺少产品检查：" + "、".join(sorted(required - kinds)))
    return commands


def _browser_executed(detail):
    # Recognize runner summaries. Browser commands can also be standalone scripts.
    skipped = re.search(r"(?m)^OK \([^\r\n]*\bskipped=[1-9]\d*\b[^\r\n]*\)\s*$", detail)
    no_unittest = re.search(r"(?m)^Ran 0 tests? in ", detail)
    pytest_summary = re.search(r"(?m)^\s*=*\s*(?:\d+ \w+(?:, )?)+ in \d[^\r\n]*$", detail)
    if skipped or no_unittest:
        return False
    if pytest_summary:
        summary = pytest_summary.group()
        return not re.search(r"\b[1-9]\d* skipped\b", summary) and bool(re.search(r"\b[1-9]\d* passed\b", summary))
    return True


def run(root, web_product):
    try:
        commands = _manifest(root, web_product)
        with tempfile.TemporaryDirectory() as scratch:
            stage = Path(scratch)
            _copy(root, stage)
            results = []
            for entry in commands:
                name, kind = entry["id"], entry["kind"]
                if any(not r["ok"] and r["command_kind"] in {"setup", "build"} for r in results):
                    results.append(evidence(name, kind, False, "前置准备或构建失败"))
                    continue
                ok, detail = _execute(stage, entry["argv"])
                if ok and kind == "browser" and not _browser_executed(detail):
                    ok, detail = False, "浏览器验收未完整执行。请检查浏览器及测试依赖。\n" + detail
                results.append(evidence(name, kind, ok, detail))
            return results
    except (ValueError, OSError) as exc:
        return [evidence(MANIFEST, "configuration", False, str(exc))]
