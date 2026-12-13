"""core/jsonio 的直接单测：原子写（整份替换、建父目录、跨进程各写各的临时文件）
与紧凑 JSON 文本形态。"""

from __future__ import annotations

import json
from pathlib import Path

from feedscope.core import jsonio
from feedscope.core.jsonio import dump_atomic, json_text, write_atomic


def test_write_atomic_replaces_the_file_whole_and_leaves_no_temp(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    write_atomic(path, "旧内容")
    write_atomic(path, "新内容")
    assert path.read_text(encoding="utf-8") == "新内容"
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"], "临时文件用完即走"


def test_write_atomic_creates_missing_parent_dirs(tmp_path: Path) -> None:
    path = tmp_path / "a" / "b" / "notes.txt"
    write_atomic(path, "x")
    assert path.read_text(encoding="utf-8") == "x"


def test_json_text_is_compact_and_keeps_non_ascii() -> None:
    text = json_text({"标题": "观流", "items": [1, 2]})
    assert text == '{"标题":"观流","items":[1,2]}'
    assert json.loads(text) == {"标题": "观流", "items": [1, 2]}


def test_dump_atomic_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "favorites.json"
    dump_atomic(path, {"version": 1, "items": [{"id": "a/1"}]})
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "version": 1,
        "items": [{"id": "a/1"}],
    }


def test_concurrent_writers_keep_separate_temp_files(tmp_path: Path, monkeypatch) -> None:
    """两个进程写同一个文件（两个 TUI 的 state.json、TUI 与 `feedscope rss add` 的
    sources.toml）：各写各的临时文件，谁换上去的都是自己写完整的那份。

    临时文件名要是固定的「<名>.tmp」，下面这个交错就会出事——A 写完还没来得及换，
    B 把同一个临时文件重写了并先换走：A 再换，要么把 B 的文件换上去、要么文件
    已经不在了（那一更新悄悄丢掉）。"""
    path = tmp_path / "state.json"
    deferred: list[tuple[Path, Path]] = []
    real_replace = jsonio.os.replace

    def hold_replace(src, dst) -> None:
        deferred.append((Path(src), Path(dst)))  # A 写完了临时文件，还没来得及换

    monkeypatch.setattr(jsonio.os, "getpid", lambda: 101)
    monkeypatch.setattr(jsonio.os, "replace", hold_replace)
    write_atomic(path, "进程 A 的完整内容")
    assert deferred and not path.exists()

    monkeypatch.setattr(jsonio.os, "getpid", lambda: 202)
    monkeypatch.setattr(jsonio.os, "replace", real_replace)
    write_atomic(path, "进程 B 的完整内容")  # B 后动手，先换上
    assert path.read_text(encoding="utf-8") == "进程 B 的完整内容"

    real_replace(*deferred[0])  # A 这才换：换上去的必须是 A 自己写的那份
    assert path.read_text(encoding="utf-8") == "进程 A 的完整内容"
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"], "谁的临时文件都不剩"
