# SPDX-License-Identifier: GPL-3.0-or-later
"""脏元素缓存：只有内容或物理尺寸变了才重算 data_plot / panel / image / 3D。

缓存 key 由元素字段 + 引用文件的 mtime/size 组成；文件内容变了但 mtime
没变（极少见）会沿用旧图，这是实时预览可以接受的取舍。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

HEAVY_TYPES = {"data_plot", "blender_asset"}
CONVERT_SUFFIXES = {".pdf", ".eps", ".ps", ".emf", ".wmf"}


def resolve_path(src: str, base: str | Path) -> Path:
    path = Path(src)
    return path if path.is_absolute() else Path(base) / path


def _fingerprint(path: Path) -> str:
    try:
        stat = path.stat()
    except OSError:
        return f"{path}:missing"
    return f"{path}:{stat.st_mtime_ns}:{stat.st_size}"


def is_heavy(el: dict[str, Any]) -> bool:
    """是否需要走缓存/后台：matplotlib、Blender、PDF→SVG 转换。"""
    kind = el.get("type")
    if kind in HEAVY_TYPES:
        return True
    if kind == "panel":
        return Path(str(el.get("src", ""))).suffix.lower() in CONVERT_SUFFIXES
    return False


def element_key(el: dict[str, Any], base: str | Path) -> str | None:
    """返回元素的缓存 key；轻量元素不缓存，返回 None。"""
    kind = el.get("type")
    if not is_heavy(el):
        return None

    payload = {k: v for k, v in el.items() if k not in ("id", "label")}
    refs: list[str] = []
    if kind == "data_plot":
        refs.append(_fingerprint(resolve_path(str(el.get("csv", "")), base)))
    elif kind in ("panel", "image"):
        refs.append(_fingerprint(resolve_path(str(el.get("src", "")), base)))
    elif kind == "blender_asset":
        asset_dir = resolve_path(str(el.get("asset_dir", "")), base)
        refs.append(_fingerprint(asset_dir / str(el.get("build", "build.py"))))

    raw = json.dumps({"el": payload, "refs": refs}, sort_keys=True,
                     ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


class LiveCache:
    """元素 id -> (key, 已准备好的元素)。"""

    def __init__(self) -> None:
        self._items: dict[str, tuple[str, dict[str, Any]]] = {}

    def get(self, element_id: str, key: str) -> dict[str, Any] | None:
        item = self._items.get(element_id)
        if item and item[0] == key:
            return item[1]
        return None

    def put(self, element_id: str, key: str, element: dict[str, Any]) -> None:
        self._items[element_id] = (key, element)

    def drop(self, element_id: str) -> None:
        self._items.pop(element_id, None)

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)
