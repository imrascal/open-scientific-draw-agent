# SPDX-License-Identifier: GPL-3.0-or-later
"""监听 spec 文件，把整份改动折算成增量 op。

没有 agent 也能用：编辑器或脚本改 scene.json，预览按元素粒度更新。
"""

from __future__ import annotations

import copy
import threading
import time
from pathlib import Path
from typing import Any

from ..spec import SpecError, load_spec

# 这些顶层字段变化无法用元素 op 表达，直接整份重载
_TOP_KEYS = ("version", "name", "canvas", "journal", "backend", "output")


def diff_elements(old: list[dict[str, Any]],
                  new: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 id 比对两组元素，返回 remove / add / patch / reorder 序列。"""
    old_by = {el["id"]: el for el in old}
    new_by = {el["id"]: el for el in new}
    ops: list[dict[str, Any]] = []

    for element_id in old_by:
        if element_id not in new_by:
            ops.append({"op": "remove", "id": element_id})

    for el in new:
        element_id = el["id"]
        if element_id not in old_by:
            ops.append({"op": "add", "element": copy.deepcopy(el)})
            continue
        before = old_by[element_id]
        changes = {k: copy.deepcopy(v) for k, v in el.items()
                   if before.get(k) != v}
        removed = [k for k in before if k not in el]
        if changes or removed:
            op: dict[str, Any] = {"op": "patch", "id": element_id, "set": changes}
            if removed:
                op["unset"] = removed
            ops.append(op)

    old_ids = [el["id"] for el in old]
    new_ids = [el["id"] for el in new]
    if old_ids != new_ids:
        ops.append({"op": "reorder", "order": new_ids})
    return ops


def diff_spec(old: dict[str, Any], new: dict[str, Any]) -> list[dict[str, Any]] | None:
    """返回 op 列表；顶层结构变了则返回 None，表示整份重载。"""
    for key in _TOP_KEYS:
        if old.get(key) != new.get(key):
            return None
    old_layout = {k: v for k, v in (old.get("layout") or {}).items() if k != "order"}
    new_layout = {k: v for k, v in (new.get("layout") or {}).items() if k != "order"}
    if old_layout != new_layout:
        return None
    return diff_elements(old["elements"], new["elements"])


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def watch(session: Any, path: str | Path, *, interval: float = 0.15,
          stop: threading.Event | None = None) -> None:
    """轮询 spec 文件；改动稳定后合并进 session。阻塞，放在后台线程里跑。"""
    spec_path = Path(path)
    last = _stamp(spec_path)
    while not (stop and stop.is_set()):
        time.sleep(interval)
        current = _stamp(spec_path)
        if current is None or current == last:
            continue
        # 等文件写完：连续两次 stat 一致才解析
        for _ in range(5):
            time.sleep(0.05)
            nxt = _stamp(spec_path)
            if nxt == current:
                break
            current = nxt
        last = current
        try:
            spec = load_spec(spec_path)
        except SpecError as exc:
            session.note(f"监听跳过：{exc}")
            continue
        except Exception as exc:  # 文件被删/权限变化，不让监听线程死掉
            session.note(f"监听异常：{type(exc).__name__}: {exc}")
            continue
        spec["_base"] = str(spec_path.resolve().parent)
        session.sync_from(spec)


def start_watcher(session: Any, path: str | Path, *,
                  interval: float = 0.15) -> tuple[threading.Thread, threading.Event]:
    stop = threading.Event()
    thread = threading.Thread(target=watch, args=(session, path),
                              kwargs={"interval": interval, "stop": stop},
                              name="osda-live-watch", daemon=True)
    thread.start()
    return thread, stop
