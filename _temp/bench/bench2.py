import json, time, sys, copy
from pathlib import Path
sys.path.insert(0, ".")
import matplotlib; matplotlib.use("Agg")
from osda_scene.spec import load_spec
from osda_scene.layout import apply_layout
from osda_scene.render import prepare_elements, build_canvas, _plot_svg
from osda_scene.render import _draw
from osda_vector.verify import verify_svg

spec = load_spec("examples/specs/multi_series.json"); spec["_base"]="examples/specs"
plot = spec["elements"][0]

t=time.perf_counter(); _plot_svg(plot, Path("examples/specs"), Path("_temp/bench/mpl")); first=time.perf_counter()-t
ts=[]
for i in range(5):
    t=time.perf_counter(); _plot_svg(plot, Path("examples/specs"), Path("_temp/bench/mpl")); ts.append(time.perf_counter()-t)
print(f"matplotlib data_plot: first {first*1000:.0f} ms, steady {sum(ts)/len(ts)*1000:.0f} ms")

spec2 = load_spec("examples/specs/heterostructure.json"); spec2["_base"]="examples/specs"; apply_layout(spec2)
els = copy.deepcopy(spec2["elements"])
# full rebuild latency (what a naive patch loop would cost)
t=time.perf_counter()
for _ in range(20):
    c=build_canvas(spec2, els); c.save(Path("_temp/bench/live.svg"))
print(f"full 24-element rebuild+save: {(time.perf_counter()-t)/20*1000:.1f} ms/次")

svg=Path("_temp/bench/live.svg")
t=time.perf_counter(); r=verify_svg(svg, expected_size_mm=(80,56), min_font_pt=7, min_stroke_pt=0.5); print(f"verify_svg: {(time.perf_counter()-t)*1000:.1f} ms, ok={r['ok']}")
import importlib.util
for m in ("cairosvg","playwright","websockets","watchdog","PIL"):
    print(m, bool(importlib.util.find_spec(m)))
