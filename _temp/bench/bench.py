import json, time, copy, sys
from pathlib import Path
sys.path.insert(0, ".")
from osda_scene.spec import load_spec, ordered_elements
from osda_scene.layout import apply_layout
from osda_scene.render import prepare_elements, build_canvas
from osda_scene.render import _plot_svg

specs = ["heterostructure", "panel_grid", "multi_series", "panel_full"]
for name in specs:
    p = f"examples/specs/{name}.json"
    t0 = time.perf_counter()
    spec = load_spec(p); spec["_base"] = str(Path(p).resolve().parent)
    apply_layout(spec)
    t1 = time.perf_counter()
    work = Path(f"_temp/bench/{name}/_work"); work.mkdir(parents=True, exist_ok=True)
    els = prepare_elements(spec, work)
    t2 = time.perf_counter()
    canvas = build_canvas(spec, els)
    t3 = time.perf_counter()
    out = Path(f"_temp/bench/{name}"); out.mkdir(parents=True, exist_ok=True)
    canvas.save(out / "fig.svg")
    t4 = time.perf_counter()
    n = len(spec["elements"])
    print(f"{name}: {n} elements | load+layout {1000*(t1-t0):.0f} ms | prepare {1000*(t2-t1):.0f} ms | canvas {1000*(t3-t2):.0f} ms | save {1000*(t4-t3):.0f} ms | total {1000*(t4-t0):.0f} ms")

# pure matplotlib single plot cost
spec = load_spec("examples/specs/multi_series.json"); spec["_base"]="examples/specs"
plots=[e for e in spec["elements"] if e["type"]=="data_plot"]
if plots:
    t=time.perf_counter(); _plot_svg(plots[0], Path("examples/specs"), Path("_temp/bench/mpl")); print(f"one matplotlib data_plot: {1000*(time.perf_counter()-t):.0f} ms")
