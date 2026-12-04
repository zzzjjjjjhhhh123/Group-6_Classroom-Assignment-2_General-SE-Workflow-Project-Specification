"""Snapshot and publish a project directory selected by the local user."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from config import UI_DIALOG_TIMEOUT

SPEC_PATH = "docs/design-spec.md"
DELIVERY_SPEC_PATH = "docs/delivery-spec.md"
MAX_FILES = 3000
MAX_BYTES = 100 * 1024 * 1024
IGNORED_DIRS = {"node_modules", "__pycache__", "venv", "dist", "build", "coverage"}
PRIVATE_SUFFIXES = (".pem", ".key", ".pfx", ".p12")
WINDOWS_DEVICES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def choose_directory():
    if os.name == "nt":
        powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Windows.Forms
$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
try {
    $dialog.ShowNewFolderButton = $true
    if ($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
        [Console]::WriteLine($dialog.SelectedPath)
    }
} finally {
    $dialog.Dispose()
}
"""
        command = [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-STA", "-Command", script]
    else:
        script = """
from tkinter import Tk, filedialog
root = Tk()
root.withdraw()
root.attributes("-topmost", True)
try:
    print(filedialog.askdirectory(parent=root, title="Choose local project folder", mustexist=True))
finally:
    root.destroy()
"""
        command = [sys.executable, "-I", "-X", "utf8", "-c", script]
    try:
        result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=UI_DIALOG_TIMEOUT,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("选择文件夹超时，可直接填写路径") from exc
    except OSError as exc:
        raise ValueError("系统文件夹选择器不可用，可直接填写路径") from exc
    if result.returncode:
        raise ValueError("系统文件夹选择器不可用，可直接填写路径")
    return result.stdout.strip()


def directory(value, create=False):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("请输入本地工作区的绝对路径")
    path = Path(value.strip())
    if not path.is_absolute() or path == Path(path.anchor):
        raise ValueError("请选择一个本地项目文件夹")
    path = path.resolve()
    if create and not path.exists():
        path.mkdir()
    if not path.is_dir():
        raise ValueError("工作区不存在或不是文件夹")
    return path


def file_path(root, name):
    if not isinstance(name, str) or "\\" in name:
        raise ValueError("工作区文件路径无效")
    parts = name.split("/")
    if any(not part or part.startswith(".") or part.endswith((" ", "."))
           or part.lower().split(".")[0] in WINDOWS_DEVICES
           or any(c in part for c in ':*?"<>|\x00') for part in parts) or parts[-1].lower().endswith(PRIVATE_SUFFIXES):
        raise ValueError("工作区文件路径无效")
    path = root
    for part in parts:
        path /= part
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError(f"工作区路径经过链接：{name}")
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("路径超出工作区")
    return path


def tracked_files(root):
    for parent, dirs, files in os.walk(root):
        base = Path(parent)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d.lower() not in IGNORED_DIRS
                         and not (base / d).is_symlink()
                         and not getattr(base / d, "is_junction", lambda: False)())
        for name in sorted(files):
            if name.startswith(".") or name.lower().endswith(PRIVATE_SUFFIXES):
                continue
            path = base / name
            relative = path.relative_to(root).as_posix()
            try:
                if file_path(root, relative).is_file():
                    yield relative, path
            except ValueError:
                continue


def digest(path):
    if not path.exists():
        return None
    if not path.is_file():
        raise ValueError(f"文件位置已被目录占用：{path.name}")
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def snapshot(root, staged):
    baseline, text_files = {}, {}
    size = 0
    for name, source in tracked_files(root):
        size += source.stat().st_size
        if len(baseline) >= MAX_FILES or size > MAX_BYTES:
            raise ValueError("工作区超过 3000 个文件或 100 MB，请选用更小的项目目录")
        target = file_path(staged, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        baseline[name] = digest(target)
        if target.stat().st_size <= 1_000_000:
            try:
                if "\0" not in target.read_text(encoding="utf-8"):
                    text_files[name] = []
            except UnicodeDecodeError:
                pass
    return baseline, text_files


class PublishConflict(ValueError):
    def __init__(self, names):
        self.names = sorted(names)
        super().__init__("工作区文件已变更：" + "、".join(self.names))


def publish(root, staged, baseline, names):
    """Check the entire change set before writing, then replace each file atomically."""
    operations, conflicts = [], []
    for name in sorted(set(names)):
        try:
            target = file_path(root, name)
            current = digest(target)
        except ValueError:
            conflicts.append(name)
            continue
        source = file_path(staged, name)
        staged_hash = digest(source)
        if staged_hash is None:
            raise ValueError(f"缺少已审查的暂存文件：{name}")
        if current == staged_hash:
            continue
        if current != baseline.get(name):
            conflicts.append(name)
            continue
        operations.append((name, source, target, current))
    if conflicts:
        raise PublishConflict(conflicts)
    if not operations:
        return

    completed = []
    with tempfile.TemporaryDirectory(prefix=".se-workflow-", dir=root) as scratch:
        scratch = Path(scratch)
        try:
            for index, (name, source, target, expected) in enumerate(operations):
                if digest(file_path(root, name)) != expected:
                    raise PublishConflict([name])
                backup = scratch / f"{index}.backup"
                if expected is not None:
                    shutil.copy2(target, backup)
                replacement = scratch / f"{index}.new"
                shutil.copyfile(source, replacement)
                if expected is not None:
                    shutil.copymode(target, replacement)
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(replacement, target)
                completed.append((target, backup, expected, digest(source)))
        except (OSError, ValueError):
            for target, backup, expected, written in reversed(completed):
                if digest(target) == written:
                    if expected is None:
                        target.unlink()
                    else:
                        os.replace(backup, target)
            raise
