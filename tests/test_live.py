# SPDX-License-Identifier: GPL-3.0-or-later
"""实时预览：op、缓存、会话、HTTP 与文件 diff 的离线测试。"""

import json
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from lxml import etree

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from osda_scene.live import session as session_mod
from osda_scene.live.ops import OpError, apply_op
from osda_scene.live.server import start_background
from osda_scene.live.session import LiveSession
from osda_scene.live.watch import diff_elements, diff_spec
from osda_scene.spec import SpecError, load_spec


def _spec(elements, **over):
    data = {
        "version": "1.0",
        "name": "live",
        "canvas": {"width_mm": 80, "height_mm": 56},
        "journal": {"font_family": "Arial", "min_font_pt": 7,
                    "min_stroke_pt": 0.5, "dpi": 200},
        "layout": {"mode": "free"},
        "output": {"formats": ["svg"], "dpi": 200},
        "elements": elements,
    }
    data.update(over)
    return data


RECT = {"id": "r1", "type": "rect", "x_mm": 5, "y_mm": 5, "w_mm": 20, "h_mm": 10,
        "fill": "#DDDDDD", "stroke": "#333333", "stroke_pt": 0.5}
TEXT = {"id": "t1", "type": "text", "x_mm": 5, "y_mm": 25,
        "content": "Si", "size_pt": 7}
TEXT2 = {"id": "t2", "type": "text", "x_mm": 30, "y_mm": 25,
         "content": "Ge", "size_pt": 7}


def _write(tmp, data, name="scene.json"):
    path = Path(tmp) / name
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _load(tmp, data):
    spec = load_spec(_write(tmp, data))
    spec["_base"] = str(Path(tmp).resolve())
    return spec


def _session(tmp, data):
    return LiveSession(_load(tmp, data),
                       workdir=Path(tmp) / "_work", outdir=Path(tmp) / "out")


def _plot_font_sizes(svg_bytes, group_id):
    """取某个元素组里所有 text 的 font-size，用于确认重算不改变字号。"""
    ns = "http://www.w3.org/2000/svg"
    root = etree.fromstring(svg_bytes)
    sizes = set()
    for group in root.iter(f"{{{ns}}}g"):
        if group.get("id") == group_id:
            for node in group.iter(f"{{{ns}}}text"):
                sizes.add(node.get("font-size"))
    return sizes


class TestOps(unittest.TestCase):
    def setUp(self):
        self.elements = [dict(RECT), dict(TEXT)]

    def test_patch_does_not_mutate_input(self):
        elements, order, changed = apply_op(self.elements, [], {
            "op": "patch", "id": "t1", "set": {"content": "Ge"}})
        self.assertEqual(self.elements[1]["content"], "Si")
        self.assertEqual(elements[1]["content"], "Ge")
        self.assertEqual(changed, ["t1"])
        self.assertEqual(order, [])

    def test_patch_unset(self):
        elements, _, _ = apply_op(self.elements, [], {
            "op": "patch", "id": "r1", "unset": ["fill"]})
        self.assertNotIn("fill", elements[0])

    def test_add_and_remove(self):
        elements, _, changed = apply_op(self.elements, [], {
            "op": "add", "element": dict(TEXT2)})
        self.assertEqual([el["id"] for el in elements], ["r1", "t1", "t2"])
        self.assertEqual(changed, ["t2"])
        left, _, _ = apply_op(elements, [], {"op": "remove", "id": "t2"})
        self.assertEqual([el["id"] for el in left], ["r1", "t1"])

    def test_reorder(self):
        _, order, changed = apply_op(self.elements, [], {
            "op": "reorder", "order": ["t1", "r1"]})
        self.assertEqual(order, ["t1", "r1"])
        self.assertEqual(changed, [])

    def test_rejects_bad_ops(self):
        with self.assertRaises(OpError):
            apply_op(self.elements, [], {"op": "nope"})
        with self.assertRaises(OpError):
            apply_op(self.elements, [], {"op": "add", "element": dict(RECT)})
        with self.assertRaises(OpError):
            apply_op(self.elements, [], {"op": "patch", "id": "missing",
                                         "set": {"content": "x"}})
        with self.assertRaises(OpError):
            apply_op(self.elements, [], {"op": "patch", "id": "t1",
                                         "set": {"id": "x"}})
        with self.assertRaises(OpError):
            apply_op(self.elements, [], {"op": "remove", "id": "t1", "x": 1})
        with self.assertRaises(OpError):
            apply_op(self.elements, [], {"op": "reorder", "order": ["t1", "t1"]})


class TestSession(unittest.TestCase):
    def test_patch_latency_below_100ms(self):
        elements = [dict(RECT), dict(TEXT)]
        for i in range(22):
            elements.append({"id": f"x{i}", "type": "rect", "x_mm": 2 + i,
                             "y_mm": 30, "w_mm": 2, "h_mm": 2,
                             "fill": "#EEE", "stroke": "none"})
        with tempfile.TemporaryDirectory() as tmp:
            session = _session(tmp, _spec(elements))
            try:
                samples = []
                for i in range(100):
                    start = time.perf_counter()
                    session.apply({"op": "patch", "id": "t1",
                                   "set": {"content": f"Si{i}"}})
                    session.svg()
                    samples.append(time.perf_counter() - start)
                samples.sort()
                self.assertLess(samples[94], 0.1,
                                f"p95={samples[94] * 1000:.1f} ms")
            finally:
                session.close()

    def test_undo_restores_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = _session(tmp, _spec([dict(RECT), dict(TEXT)]))
            try:
                session.apply({"op": "patch", "id": "t1",
                               "set": {"content": "Ge"}})
                self.assertIn("Ge", session.svg()[1].decode("utf-8"))
                event = session.apply({"op": "undo"})
                self.assertIn("t1", event["changed"])
                self.assertIn(">Si<", session.svg()[1].decode("utf-8"))
            finally:
                session.close()

    def test_invalid_add_keeps_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = _session(tmp, _spec([dict(RECT), dict(TEXT)]))
            try:
                before = session.rev
                with self.assertRaises((OpError, SpecError)):
                    session.apply({"op": "add", "element": {
                        "id": "t9", "type": "text", "content": "no position"}})
                self.assertEqual(session.rev, before)
                self.assertEqual(len(session.spec["elements"]), 2)
            finally:
                session.close()

    def test_data_plot_cache_and_background_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "data.csv"
            csv_path.write_text("x,y\n1,2\n2,3\n3,5\n", encoding="utf-8")
            plot = {"id": "p1", "type": "data_plot", "csv": "data.csv",
                    "x": "x", "y": "y", "x_mm": 5, "y_mm": 5,
                    "w_mm": 30, "h_mm": 18}
            real_plot = session_mod._plot_svg
            calls = {"n": 0}

            def spy(*args, **kwargs):
                calls["n"] += 1
                return real_plot(*args, **kwargs)

            with mock.patch.object(session_mod, "_plot_svg", side_effect=spy):
                session = _session(tmp, _spec([dict(TEXT), plot]))
                try:
                    self.assertEqual(calls["n"], 1)
                    before = _plot_font_sizes(session.svg()[1], "el_p1")
                    self.assertTrue(before, "没有取到 data_plot 内的文字字号")
                    session.apply({"op": "patch", "id": "t1",
                                   "set": {"content": "Ge"}})
                    session.svg()
                    self.assertEqual(calls["n"], 1)

                    event = session.apply({"op": "patch", "id": "p1",
                                           "set": {"w_mm": 40}})
                    self.assertIn("p1", event["stale"])
                    self.assertEqual(calls["n"], 1)
                    session.svg()
                    self.assertTrue(session.wait_idle(30))
                    self.assertNotIn("p1", session.stale)
                    self.assertEqual(calls["n"], 2)
                    after = _plot_font_sizes(session.svg()[1], "el_p1")
                    self.assertEqual(before, after)
                finally:
                    session.close()

    def test_added_data_plot_uses_placeholder_then_resolves(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "data.csv"
            csv_path.write_text("x,y\n1,1\n2,2\n", encoding="utf-8")
            session = _session(tmp, _spec([dict(RECT)]))
            try:
                event = session.apply({"op": "add", "element": {
                    "id": "p2", "type": "data_plot", "csv": "data.csv",
                    "x": "x", "y": "y", "x_mm": 5, "y_mm": 5,
                    "w_mm": 30, "h_mm": 18}})
                self.assertIn("p2", event["stale"])
                rev, data, report = session.svg()
                self.assertIn("<svg", data.decode("utf-8"))
                self.assertTrue(report["ok"])
                self.assertTrue(session.wait_idle(30))
                self.assertNotIn("p2", session.stale)
            finally:
                session.close()


class TestServer(unittest.TestCase):
    def _start(self, tmp):
        session = _session(tmp, _spec([dict(RECT), dict(TEXT)]))
        httpd, thread = start_background(session)
        self.addCleanup(session.close)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return session, httpd.url.rstrip("/")

    def test_page_state_ops_svg(self):
        with tempfile.TemporaryDirectory() as tmp:
            session, base = self._start(tmp)
            page = urllib.request.urlopen(base + "/", timeout=5).read()
            self.assertIn(b"OSDA Live", page)
            state = json.loads(urllib.request.urlopen(base + "/state",
                                                      timeout=5).read())
            self.assertEqual(state["rev"], 0)

            request = urllib.request.Request(
                base + "/ops",
                data=json.dumps({"op": "patch", "id": "t1",
                                 "set": {"content": "Ge"}}).encode("utf-8"),
                headers={"Content-Type": "application/json"})
            event = json.loads(urllib.request.urlopen(request, timeout=5).read())
            self.assertEqual(event["rev"], 1)
            svg = urllib.request.urlopen(base + "/scene.svg", timeout=5).read()
            self.assertIn("Ge".encode("utf-8"), svg)

    def test_bad_op_returns_400(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, base = self._start(tmp)
            request = urllib.request.Request(
                base + "/ops", data=b'{"op":"nope"}',
                headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()

    def test_export_endpoint_calls_full_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            session, base = self._start(tmp)
            with mock.patch.object(session, "export",
                                   return_value={"ok": True, "files": {}}) as spy:
                request = urllib.request.Request(base + "/export?formats=svg",
                                                 data=b"{}")
                summary = json.loads(urllib.request.urlopen(request,
                                                            timeout=5).read())
                self.assertTrue(summary["ok"])
                spy.assert_called_once()
                self.assertEqual(spy.call_args.kwargs["formats"], ("svg",))

    def test_export_runs_full_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = _session(tmp, _spec([dict(RECT), dict(TEXT)]))
            try:
                summary = session.export(formats=("svg",))
                self.assertTrue(summary["ok"])
                self.assertIn("svg", summary["files"])
                self.assertTrue(Path(summary["files"]["svg"]).is_file())
            finally:
                session.close()

    def test_sse_stream_sends_initial_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, base = self._start(tmp)
            response = urllib.request.urlopen(base + "/events", timeout=5)
            try:
                chunk = response.read(64)
            finally:
                response.close()
            self.assertIn(b"event: revision", chunk)


class TestWatchDiff(unittest.TestCase):
    def test_diff_elements(self):
        old = [dict(RECT), dict(TEXT)]
        new = [dict(RECT), {**TEXT, "content": "Ge"}, dict(TEXT2)]
        ops = diff_elements(old, new)
        kinds = [op["op"] for op in ops]
        self.assertEqual(kinds, ["patch", "add", "reorder"])
        patch = [op for op in ops if op["op"] == "patch"][0]
        self.assertEqual(patch["set"], {"content": "Ge"})

    def test_diff_elements_removed(self):
        ops = diff_elements([dict(RECT), dict(TEXT)], [dict(RECT)])
        self.assertEqual(ops[0]["op"], "remove")
        self.assertEqual(ops[0]["id"], "t1")

    def test_diff_spec_reloads_on_canvas_change(self):
        old = _spec([dict(RECT)])
        new = _spec([dict(RECT)], canvas={"width_mm": 85, "height_mm": 56})
        self.assertIsNone(diff_spec(old, new))

    def test_diff_spec_order_only(self):
        old = _spec([dict(RECT), dict(TEXT)])
        new = _spec([dict(TEXT), dict(RECT)])
        ops = diff_spec(old, new)
        self.assertIsNotNone(ops)
        self.assertEqual(ops[-1]["op"], "reorder")

    def test_sync_from_applies_file_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = _session(tmp, _spec([dict(RECT), dict(TEXT)]))
            try:
                changed = _load(tmp, _spec([dict(RECT),
                                            {**TEXT, "content": "Ge"}]))
                count = session.sync_from(changed)
                self.assertGreaterEqual(count, 1)
                self.assertIn("Ge", session.svg()[1].decode("utf-8"))
            finally:
                session.close()


if __name__ == "__main__":
    unittest.main()
