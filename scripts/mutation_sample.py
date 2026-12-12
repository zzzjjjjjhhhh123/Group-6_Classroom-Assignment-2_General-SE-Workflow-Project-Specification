"""变异抽样（ADR-007 S5 的降级版）：用"改坏了能不能被抓到"来验证测试是否真的有牙齿。

思路：把目标文件复制到临时目录，做几处等价类变异（== 换成 !=、加一、True 换成 False……），
每次只改一处，然后跑给定的验收命令。命令失败 = 这个变异被"杀死"（说明测试真的覆盖到了）；
命令仍然通过 = 变异"存活"（说明这段逻辑没被测到，测试只是摆设）。

全程只在临时副本里改文件，不碰仓库里的原文件；跑完自动清理。

用法（在仓库根目录执行）：
    python scripts/mutation_sample.py --target validators.py
    python scripts/mutation_sample.py --target validators.py --command "python -m unittest discover -s tests" --max 5
"""
from __future__ import annotations

import argparse
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# 变异算子：每个算子给出 (名字, 正则, 替换)。只改第一处命中，避免一次改太多看不清原因。
OPERATORS = (
    ("eq_flip", re.compile(r"=="), "!="),
    ("add_one", re.compile(r"(?<![\w.])(\d+)(?![\w.])"), None),  # 数字 +1，替换时现算
    ("and_flip", re.compile(r"\band\b"), "or"),
    ("true_flip", re.compile(r"\bTrue\b"), "False"),
    ("lt_flip", re.compile(r"(?<![<>=!])<(?![=])"), "<="),
)


def _candidates(text, name, pattern):
    return [m.start() for m in pattern.finditer(text)]


def _mutate(text, name, pattern, replacement, position):
    if name == "add_one":
        match = pattern.match(text, position)
        if not match:
            return None
        return text[:match.start()] + str(int(match.group(1)) + 1) + text[match.end():]
    match = pattern.match(text, position)
    if not match:
        return None
    return text[:match.start()] + replacement + text[match.end():]


def _run(commands, cwd):
    """跑验收命令；任意一条失败即视为"变异被杀死"。"""
    for argv in commands:
        try:
            done = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, timeout=600)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return True, f"{argv[0]} 无法执行：{exc}"
        if done.returncode != 0:
            tail = (done.stderr or done.stdout or "").strip().splitlines()
            return True, tail[-1][:160] if tail else f"退出码 {done.returncode}"
    return False, ""


def main(argv=None):
    parser = argparse.ArgumentParser(description="对单个文件做变异抽样，检查测试能否发现改动")
    parser.add_argument("--target", required=True, help="相对仓库根目录的目标文件，如 validators.py")
    parser.add_argument("--root", default=".", help="仓库根目录，默认当前目录")
    parser.add_argument("--command", action="append", default=[],
                        help="验收命令，可重复；缺省为 python -m unittest discover -s tests")
    parser.add_argument("--max", type=int, default=5, help="最多抽几个变异，默认 5")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    target = (root / args.target).resolve()
    if not target.is_file():
        print(f"目标文件不存在：{target}")
        return 2
    commands = [cmd.split() for cmd in args.command] or [[sys.executable, "-m", "unittest", "discover", "-s", "tests"]]

    original = target.read_text(encoding="utf-8")
    picked = []
    for name, pattern, replacement in OPERATORS:
        for position in _candidates(original, name, pattern):
            mutated = _mutate(original, name, pattern, replacement, position)
            if mutated and mutated != original:
                picked.append((name, position, mutated))
                break  # 每个算子只取第一处，保证变异类型多样

    temp = Path(tempfile.mkdtemp(prefix="mutation-"))
    results = []
    try:
        work = temp / root.name
        shutil.copytree(root, work, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "projects"))
        copy = work / args.target
        for name, position, mutated in picked[: max(1, args.max)]:
            line = original[:position].count("\n") + 1
            copy.write_text(mutated, encoding="utf-8")
            try:
                py_compile.compile(str(copy), doraise=True)
                syntax_ok = True
            except py_compile.PyCompileError:
                syntax_ok = False  # 改出了语法错误，不能算"测试抓到了逻辑错误"
            if syntax_ok:
                killed, detail = _run(commands, work)
            else:
                killed, detail = False, "变异后语法不合法，跳过"
            results.append({"operator": name, "line": line, "killed": killed, "detail": detail})
            copy.write_text(original, encoding="utf-8")
    finally:
        shutil.rmtree(temp, ignore_errors=True)

    total = len([item for item in results if item["detail"] != "变异后语法不合法，跳过"])
    killed = len([item for item in results if item["killed"]])
    print(f"目标：{args.target}　抽样 {len(results)} 处，有效 {total} 处，杀死 {killed} 处，"
          f"变异得分 {killed}/{total if total else 0}")
    for item in results:
        mark = "KILLED " if item["killed"] else ("SKIP   " if "语法" in item["detail"] else "SURVIVED")
        print(f"  {mark} {item['operator']:<10} 第 {item['line']} 行　{item['detail']}")
    if total and killed < total:
        print("存在存活变异：这些位置的逻辑没有被任何验收覆盖，建议补测试或在答辩时说明。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())