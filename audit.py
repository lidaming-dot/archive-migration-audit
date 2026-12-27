"""根据维护经历事后新写的独立工具。按逻辑编号只读核对两张清单和一个目录，不执行迁移。"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True, order=True)
class Issue:
    kind: str
    subject: str


@dataclass(frozen=True)
class Report:
    source_rows: int
    target_rows: int
    target_files: int
    verified: int
    issues: tuple[Issue, ...]

    @property
    def ok(self):
        return not self.issues

    def to_dict(self):
        return {"ok": self.ok, **asdict(self)}


def _rows(path: Path, columns: tuple[str, ...]):
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        if next(reader, None) != list(columns):
            raise ValueError("表头应为 " + ",".join(columns))
        for row in reader:
            if len(row) != len(columns) or not all(value.strip() == value and value for value in row):
                raise ValueError(f"第 {reader.line_num} 行字段数量或空白异常")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", row[0]):
                raise ValueError(f"第 {reader.line_num} 行逻辑编号格式不符")
            yield row


def _relative(name: str) -> str:
    # 清单统一使用 / 和规范相对路径。目标文件只从当前目录枚举，不按清单任意打开文件。
    if "\\" in name or ":" in name or any(part in ("", ".", "..") for part in name.split("/")):
        raise ValueError("文件列须为规范相对路径")
    if any(not c.isprintable() for c in name):
        raise ValueError("文件列含控制字符")
    return name


def _is_link(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def _inventory(folder: Path) -> dict[str, Path]:
    if _is_link(folder) or not folder.is_dir():
        raise ValueError("需要普通的本地文件目录")
    files = {}
    stack = [folder]
    while stack:
        for item in stack.pop().iterdir():
            if _is_link(item):
                raise ValueError("目录中存在链接，请先准备静态普通文件快照")
            if item.is_dir():
                stack.append(item)
            elif item.is_file():
                files[_relative(item.relative_to(folder).as_posix())] = item
            else:
                raise ValueError("目录中存在非常规文件")
    return files


def _stamp(state):
    return state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns


def inspect_file(path: Path) -> tuple[int, str]:
    """分块读取一次，遇到读取期间可观察的文件变化时停止出具结论。"""
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        digest = hashlib.sha256()
        count = 0
        for chunk in iter(lambda: stream.read(1024 * 256), b""):
            digest.update(chunk)
            count += len(chunk)
        after = os.fstat(stream.fileno())
    if count != before.st_size or not (_stamp(before) == _stamp(after) == _stamp(path.stat())):
        raise ValueError("核验期间文件有变化，请重取静态快照")
    return count, digest.hexdigest()


def compare(baseline: Path, index: Path, folder: Path) -> Report:
    """核对逻辑编号、目标引用、存储文件三者的一一对应关系。"""
    expected = defaultdict(list)
    assignments = defaultdict(list)
    owners = defaultdict(set)
    for reference, size, checksum in _rows(baseline, ("reference", "size", "sha256")):
        if not re.fullmatch(r"0|[1-9][0-9]{0,18}", size) or not re.fullmatch(r"[a-fA-F0-9]{64}", checksum):
            raise ValueError("清单的字节数或摘要格式错误")
        expected[reference].append((int(size), checksum.lower()))
    if not expected:
        raise ValueError("基线为空，不能据此确认迁移完整")
    for reference, value in _rows(index, ("reference", "file")):
        name = _relative(value)
        assignments[reference].append(name)
        owners[name].add(reference)

    files = _inventory(folder)
    issues = set()
    verified = 0
    for reference in set(expected) | set(assignments):
        wanted, found = expected.get(reference, []), assignments.get(reference, [])
        if not wanted:
            issues.add(Issue("unexpected_reference", reference))
        if not found:
            issues.add(Issue("missing_reference", reference))
        if len(wanted) > 1:
            issues.add(Issue("duplicate_source", reference))
        if len(found) > 1:
            issues.add(Issue("duplicate_target", reference))
        if len(wanted) != 1 or len(found) != 1:
            continue
        name = found[0]
        if name not in files or len(owners[name]) != 1:
            continue
        size, digest = inspect_file(files[name])
        if size != wanted[0][0]:
            issues.add(Issue("size_mismatch", reference))
        elif digest != wanted[0][1]:
            issues.add(Issue("content_mismatch", reference))
        else:
            verified += 1

    for name, refs in owners.items():
        if name not in files:
            issues.add(Issue("missing_file", name))
        if len(refs) > 1:
            issues.add(Issue("shared_file", name))
    for name in set(files) - set(owners):
        issues.add(Issue("unreferenced_file", name))

    return Report(sum(map(len, expected.values())), sum(map(len, assignments.values())),
                  len(files), verified, tuple(sorted(issues)))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="按基线逐件核验本地静态文件。只读，不搬迁。")
    parser.add_argument("--sample", choices=("clean", "swapped", "incomplete", "duplicate"))
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--index", type=Path)
    parser.add_argument("--files", type=Path)
    parser.add_argument("--json", action="store_true", help="输出结构化结果")
    args = parser.parse_args(argv)
    custom = (args.baseline, args.index, args.files)
    if any(custom):
        if not all(custom) or args.sample:
            parser.error("请同时提供三项本地输入，且不要与 --sample 混用")
        baseline, index, folder = custom
    else:
        sample = Path(__file__).resolve().parent / "samples"
        baseline, folder = sample / "baseline.csv", sample / "files"
        index = sample / ((args.sample or "clean") + ".csv")
    try:
        report = compare(baseline, index, folder)
    except OSError:
        print("无法完整读取本机输入，请核对文件位置和读权限。", file=sys.stderr)
        return 2
    except (csv.Error, ValueError) as exc:
        print("无法核验，" + str(exc), file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"源条目 {report.source_rows}，目标条目 {report.target_rows}，目标文件 {report.target_files}")
        print(f"逐件一致 {report.verified}，差异 {len(report.issues)}")
        for issue in report.issues:
            print(issue.kind, issue.subject)
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
