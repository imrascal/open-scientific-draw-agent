# SPDX-License-Identifier: GPL-3.0-or-later
"""常驻绘图会话：在内存里增量改 spec，并把 SVG 版本推给预览端。

三条设计约束：
- 内存 spec 是唯一状态，文件只用于初次载入和可选同步；
- 矢量元素每次全量重建（实测 0.5 ms），重活（matplotlib / Blender / PDF 转换）
  走内容缓存，改动后先显示旧图或占位图，后台算完再提版本；
- 预览绝不阻塞在 Blender 上，3D 一律先占位再回填。
"""

from __future__ import annotations

import copy
import json
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from osda_vector.export import convert_to_svg
from osda_vector.verify import verify_svg

from ..layout import apply_layout
from ..render import _blender_png, _plot_svg, build_canvas, render_scene
from ..spec import (SpecError, _bbox, _validate_schema, _validate_semantics,
                    load_spec, ordered_elements)
from .cache import LiveCache, element_key, is_heavy, resolve_path
from .ops import EDIT_OPS, OpError, apply_op

MAX_UNDO = 50
MAX_NOTES = 20


class LiveSession:
    """一个常驻的 Scene Spec 会话。线程安全，读多写少。"""

    def __init__(self, spec: dict[str, Any], *, workdir: str | Path | None = None,
                 outdir: str | Path | None = None) -> None:
        self.spec = spec
        self.base = str(spec.get("_base") or Path.cwd())
        self.workdir = Path(workdir) if workdir else Path(
            tempfile.mkdtemp(prefix="osda-live-"))
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.outdir = Path(outdir) if outdir else (
            Path.cwd() / "outputs" / str(spec.get("name", "figure")))

        self.rev = 0
        self._lock = threading.RLock()
        self._cache = LiveCache()
        self._prepared: dict[str, dict[str, Any]] = {}
        self._stale: set[str] = set()
        self._notes: list[str] = []
        self._undo: list[tuple[list[dict[str, Any]], list[str]]] = []
        self._pending: dict[str, str] = {}
        self._futures: set[Future] = set()
        self._subscribers: list[Callable[[dict[str, Any]], None]] = []
        self._closed = False
        self._executor = ThreadPoolExecutor(max_workers=1,
                                            thread_name_prefix="osda-live")

        apply_layout(self.spec)
        self._prepare_all()

    # ---------------- 构造 ----------------

    @classmethod
    def from_path(cls, path: str | Path, *, workdir: str | Path | None = None,
                  outdir: str | Path | None = None) -> "LiveSession":
        spec_path = Path(path)
        spec = load_spec(spec_path)
        spec["_base"] = str(spec_path.resolve().parent)
        return cls(spec, workdir=workdir, outdir=outdir)

    # ---------------- 对外状态 ----------------

    @property
    def notes(self) -> list[str]:
        return list(self._notes)

    @property
    def stale(self) -> list[str]:
        return sorted(self._stale)

    def note(self, message: str) -> None:
        self._note(message)

    def state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "name": self.spec.get("name", "figure"),
                "rev": self.rev,
                "stale": sorted(self._stale),
                "notes": list(self._notes),
                "elements": len(self.spec["elements"]),
                "canvas": dict(self.spec["canvas"]),
            }

    def subscribe(self, callback: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        with self._lock:
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return unsubscribe

    def _emit(self, event: dict[str, Any]) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for callback in subscribers:
            try:
                callback(event)
            except Exception:
                continue

    # ---------------- 编辑入口 ----------------

    def apply(self, op: dict[str, Any]) -> dict[str, Any]:
        """应用一条 op；不合法时抛 OpError/SpecError，且不改动会话状态。"""
        if not isinstance(op, dict):
            raise OpError("op 必须是 JSON 对象")
        name = op.get("op")

        with self._lock:
            if self._closed:
                raise OpError("会话已关闭")
            if name == "undo":
                changed = self._undo_last()
            elif name in EDIT_OPS:
                elements, order, changed = apply_op(
                    self.spec["elements"],
                    list(self.spec["layout"].get("order") or []),
                    op)
                self._commit(elements, order, changed, name)
            else:
                raise OpError(f"未知 op: {name!r}")
            self.rev += 1
            event = self._event(changed)
        self._emit(event)
        return event

    def sync_from(self, spec: dict[str, Any]) -> int:
        """把外部文件的新 spec 合并进来（watch 用）；返回实际应用的 op 数。"""
        from .watch import diff_spec  # 避免循环导入

        with self._lock:
            apply_layout(spec)
            ops = diff_spec(self.spec, spec)
            if ops is None:
                self.reload(spec)
                return 1
            applied = 0
            for op in ops:
                try:
                    self.apply(op)
                except (OpError, SpecError) as exc:
                    self._note(f"同步失败，已整份重载：{exc}")
                    self.reload(spec)
                    return applied + 1
                applied += 1
            return applied

    def reload(self, spec: dict[str, Any]) -> None:
        """整份替换 spec（画布、字体、布局模式变更时用）。"""
        with self._lock:
            spec["_base"] = str(spec.get("_base") or self.base)
            self.spec = spec
            self.base = spec["_base"]
            self._cache.clear()
            self._prepared.clear()
            self._stale.clear()
            self._pending.clear()
            self._undo.clear()
            apply_layout(self.spec)
            self._prepare_all()
            self.rev += 1
            event = self._event(["*"])
        self._emit(event)

    # ---------------- 提交与校验 ----------------

    def _commit(self, elements: list[dict[str, Any]], order: list[str],
                changed: list[str], op_name: str) -> None:
        self._validate(elements, order, op_name)
        self._undo.append((copy.deepcopy(self.spec["elements"]),
                           list(self.spec["layout"].get("order") or [])))
        if len(self._undo) > MAX_UNDO:
            self._undo.pop(0)

        self.spec["elements"] = elements
        self.spec["layout"]["order"] = order
        apply_layout(self.spec)
        self._sync_prepared(changed)

    def _validate(self, elements: list[dict[str, Any]], order: list[str],
                  op_name: str) -> None:
        candidate = dict(self.spec)
        candidate["elements"] = elements
        candidate["layout"] = {**self.spec["layout"], "order": order}
        try:
            _validate_semantics(candidate, Path(self.base))
        except SpecError:
            raise
        except Exception as exc:  # 结构缺字段时可能是 KeyError，统一成可读错误
            raise SpecError(f"op 导致 spec 非法：{type(exc).__name__}: {exc}") from exc
        if op_name in ("add", "patch"):
            # 根 schema 是 additionalProperties=false，_base 这类内部字段要剔掉
            payload = {k: v for k, v in candidate.items() if not k.startswith("_")}
            _validate_schema(payload)

    def _undo_last(self) -> list[str]:
        if not self._undo:
            raise OpError("没有可撤销的操作")
        elements, order = self._undo.pop()
        before = {el["id"]: json.dumps(el, sort_keys=True, ensure_ascii=False,
                                      default=str) for el in self.spec["elements"]}
        self.spec["elements"] = elements
        self.spec["layout"]["order"] = order
        apply_layout(self.spec)
        after = {el["id"]: json.dumps(el, sort_keys=True, ensure_ascii=False,
                                     default=str) for el in self.spec["elements"]}
        changed = [eid for eid in set(before) | set(after)
                   if before.get(eid) != after.get(eid)]
        self._sync_prepared(changed)
        return changed

    # ---------------- 元素准备（缓存 + 后台） ----------------

    def _prepare_all(self) -> None:
        for el in ordered_elements(self.spec):
            self._ensure_prepared(el["id"], blocking=True)

    def _element(self, element_id: str) -> dict[str, Any] | None:
        for el in self.spec["elements"]:
            if el.get("id") == element_id:
                return el
        return None

    def _sync_prepared(self, changed: list[str]) -> None:
        live_ids = {el["id"] for el in self.spec["elements"]}
        for element_id in [eid for eid in self._prepared if eid not in live_ids]:
            self._prepared.pop(element_id, None)
            self._cache.drop(element_id)
            self._stale.discard(element_id)
            self._pending.pop(element_id, None)
        for element_id in changed:
            if element_id in live_ids:
                self._ensure_prepared(element_id)

    def _ensure_prepared(self, element_id: str, *, blocking: bool = False) -> None:
        el = self._element(element_id)
        if el is None:
            return
        if not is_heavy(el):
            self._prepared[element_id] = self._prepare_light(el)
            self._cache.drop(element_id)
            self._stale.discard(element_id)
            return

        key = element_key(el, self.base)
        if key is None:
            return
        hit = self._cache.get(element_id, key)
        if hit is not None:
            self._prepared[element_id] = hit
            self._stale.discard(element_id)
            return

        # Blender 永远不阻塞预览：先占位，后台渲染完再回填
        if el["type"] == "blender_asset" or not blocking:
            self._prepared.setdefault(element_id, self._placeholder(el))
            self._stale.add(element_id)
            self._schedule(element_id, key, el)
            return

        try:
            resolved = self._prepare_heavy(el, key)
        except Exception as exc:
            self._prepared.setdefault(element_id, self._placeholder(el))
            self._stale.add(element_id)
            self._note(f"{element_id} 预渲染失败：{type(exc).__name__}: {exc}")
            return
        self._cache.put(element_id, key, resolved)
        self._prepared[element_id] = resolved

    def _prepare_light(self, el: dict[str, Any]) -> dict[str, Any]:
        kind = el["type"]
        if kind == "image":
            return {**el, "src": str(resolve_path(str(el["src"]), self.base)),
                    "embed": True}
        if kind == "panel":
            return {**el, "src": str(resolve_path(str(el["src"]), self.base))}
        return el

    def _prepare_heavy(self, el: dict[str, Any], key: str) -> dict[str, Any]:
        kind = el["type"]
        suffix = key[:8]
        if kind == "data_plot":
            target = self.workdir / "plots" / f"{el['id']}_{suffix}"
            target.mkdir(parents=True, exist_ok=True)
            svg = _plot_svg(el, Path(self.base), target)
            return {**el, "type": "panel", "src": str(svg)}

        if kind == "blender_asset":
            target = self.workdir / "assets" / f"{el['id']}_{suffix}"
            png, width, used = _blender_png(el, Path(self.base), target, None)
            return {**el, "type": "image", "src": str(png),
                    "w_mm": width or el["w_mm"], "embed": True, "_renderer": used}

        src = resolve_path(str(el["src"]), self.base)
        target = self.workdir / "panels" / f"{el['id']}_{suffix}.svg"
        target.parent.mkdir(parents=True, exist_ok=True)
        return {**el, "src": str(convert_to_svg(src, target))}

    def _placeholder(self, el: dict[str, Any]) -> dict[str, Any]:
        box = _bbox(el)
        x, y, w, h = box if box else (0.0, 0.0, 10.0, 6.0)
        return {"id": el["id"], "type": "rect", "x_mm": x, "y_mm": y,
                "w_mm": max(float(w), 1.0), "h_mm": max(float(h), 1.0),
                "fill": "#F4F4F4", "stroke": "#C8C8C8", "stroke_pt": 0.6}

    def _schedule(self, element_id: str, key: str, el: dict[str, Any]) -> None:
        if self._closed or self._pending.get(element_id) == key:
            return
        self._pending[element_id] = key
        future = self._executor.submit(self._recompute, element_id, key,
                                       copy.deepcopy(el))
        with self._lock:
            if not future.done():
                self._futures.add(future)
                future.add_done_callback(self._forget_future)

    def _forget_future(self, future: Future) -> None:
        with self._lock:
            self._futures.discard(future)

    def _recompute(self, element_id: str, key: str, el: dict[str, Any]) -> None:
        try:
            resolved = self._prepare_heavy(el, key)
        except Exception as exc:
            with self._lock:
                if self._current_key(element_id) == key:
                    self._note(f"{element_id} 后台重算失败：{type(exc).__name__}: {exc}")
                    self._pending.pop(element_id, None)
            return

        with self._lock:
            if self._closed or self._current_key(element_id) != key:
                if self._pending.get(element_id) == key:
                    self._pending.pop(element_id, None)
                return
            self._cache.put(element_id, key, resolved)
            self._prepared[element_id] = resolved
            self._stale.discard(element_id)
            self._pending.pop(element_id, None)
            self.rev += 1
            event = self._event([element_id])
        self._emit(event)

    def _current_key(self, element_id: str) -> str | None:
        el = self._element(element_id)
        return element_key(el, self.base) if el else None

    def _note(self, message: str) -> None:
        with self._lock:
            if message in self._notes:
                return
            self._notes.append(message)
            del self._notes[:-MAX_NOTES]

    # ---------------- 输出 ----------------

    def _event(self, changed: list[str]) -> dict[str, Any]:
        return {"rev": self.rev, "changed": list(changed),
                "stale": sorted(self._stale), "notes": list(self._notes),
                "ok": True}

    def svg(self) -> tuple[int, bytes, dict[str, Any]]:
        """返回 (rev, SVG 字节, 合规报告)。纯矢量场景约 1–3 ms。"""
        with self._lock:
            elements: list[dict[str, Any]] = []
            for el in ordered_elements(self.spec):
                prepared = self._prepared.get(el["id"])
                elements.append(prepared if prepared is not None
                                else self._placeholder(el))
            canvas = build_canvas(self.spec, elements)
            path = self.workdir / "live.svg"
            canvas.save(path)
            report = verify_svg(
                path,
                expected_size_mm=(self.spec["canvas"]["width_mm"],
                                  self.spec["canvas"]["height_mm"]),
                min_font_pt=self.spec["journal"]["min_font_pt"],
                min_stroke_pt=self.spec["journal"]["min_stroke_pt"])
            data = path.read_bytes()
            return self.rev, data, report

    def export(self, outdir: str | Path | None = None,
               formats: tuple[str, ...] | None = None) -> dict[str, Any]:
        """按完整管线导出并校验；慢，但结果是可交付的。"""
        with self._lock:
            spec = copy.deepcopy(self.spec)
        return render_scene(spec, Path(outdir) if outdir else self.outdir,
                            formats=formats)

    # ---------------- 生命周期 ----------------

    def wait_idle(self, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                running = any(not f.done() for f in self._futures)
            if not running:
                return True
            time.sleep(0.01)
        return False

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._executor.shutdown(wait=False, cancel_futures=True)
