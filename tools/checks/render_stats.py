#!/usr/bin/env python3
"""
Render-harness data checks (SUB-37): the numbers behind the screenshots.

Scripted versions of what M1 verified by eye, straight from the pack's
<CODE>.pmtiles, reusing the SUB-18 streaming reader (tools/checks/streams.py,
stdlib only):

    - per-zoom tile counts and per-layer feature counts
    - the buildings LOD curve z12 -> maxzoom (the drop-smallest thinning
      check: counts must not invert as zoom increases, and a zoom with
      buildings at z+1 but none at z is a hard fail)
    - largest stored tile size vs depot's 450 KB budget / 500 KB hard
      ceiling
    - layer presence: buildings/water/landuse core + the three label tiers
    - label feature counts per tier per zoom

Run from the repo root (depot env on the build machine, any Python 3.10+
elsewhere):

    conda run --no-capture-output -n depot \
        python tools/checks/render_stats.py --dir cities/bogota/build/BOG

    python tools/checks/render_stats.py --dir <pack dir> --json stats.json

Exit 0 clean (warnings allowed), 1 on hard anomalies.
"""

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from tools.checks import streams  # noqa: E402

CORE_LAYERS = ["buildings", "water", "landuse"]
LABEL_LAYERS = ["city_labels", "suburb_labels", "neighborhood_labels"]

KB = 1024


class Check:
    def __init__(self):
        self.failures = 0
        self.warnings = 0
        self.results = []

    def ok(self, label, detail=""):
        print(f"  ok    {label}" + (f"  [{detail}]" if detail else ""))
        self.results.append({"label": label, "status": "ok", "detail": detail})

    def warn(self, label, detail=""):
        print(f"  WARN  {label}" + (f"  [{detail}]" if detail else ""))
        self.warnings += 1
        self.results.append({"label": label, "status": "warn", "detail": detail})

    def fail(self, label, detail=""):
        print(f"  FAIL  {label}" + (f"  [{detail}]" if detail else ""))
        self.failures += 1
        self.results.append({"label": label, "status": "fail", "detail": detail})


def scan_pack(pack_dir):
    """One pass over the archive: per-zoom tile/feature stats + largest
    stored tile per zoom."""
    cfg = json.loads((pack_dir / "config.json").read_text())
    code = cfg.get("code")
    if not code:
        raise SystemExit("config.json in " + str(pack_dir) + " has no code")
    pmtiles = pack_dir / (code + ".pmtiles")
    if not pmtiles.exists():
        raise SystemExit("no " + pmtiles.name + " in " + str(pack_dir))

    header = streams.pmtiles_header(str(pmtiles))
    entries = streams.pmtiles_entries(str(pmtiles), header)

    per_zoom = {}
    for z, x, y, layers in streams.iter_tiles(str(pmtiles), header, entries):
        s = per_zoom.setdefault(z, {"tiles": 0, "max_tile_bytes": 0,
                                    "layers": {}})
        s["tiles"] += 1
        for name, n in layers.items():
            s["layers"][name] = s["layers"].get(name, 0) + n
    # stored (gzip) tile sizes per zoom, from the directory entries
    for e in entries:
        z = streams.tileid_to_zxy(e["tile_id"])[0]
        s = per_zoom.setdefault(z, {"tiles": 0, "max_tile_bytes": 0,
                                    "layers": {}})
        s["max_tile_bytes"] = max(s["max_tile_bytes"], e["length"])
    return cfg, header, per_zoom


def run(args):
    lint = Check()
    pack_dir = Path(args.dir)
    cfg, header, per_zoom = scan_pack(pack_dir)

    zooms = sorted(per_zoom)
    print(f"\n{cfg['code']} pmtiles: zooms {zooms[0]}..{zooms[-1]}, "
          f"{sum(s['tiles'] for s in per_zoom.values())} tiles, "
          f"bbox {header.bbox}")

    for problem in header.sanity():
        lint.fail("pmtiles header", problem)

    layers_present = set()
    for s in per_zoom.values():
        layers_present.update(s["layers"])

    print("\nlayers")
    for layer in sorted(layers_present):
        total = sum(s["layers"].get(layer, 0) for s in per_zoom.values())
        where = [z for z in zooms if layer in per_zoom[z]["layers"]]
        print(f"  {layer:<22} {total:>10} features  z{where[0]}..z{where[-1]}")

    print("\nchecks")
    for core in CORE_LAYERS:
        if core in layers_present:
            lint.ok(f"core layer {core}")
        else:
            lint.fail(f"core layer {core}", "absent from every tile")
    labels_present = [l for l in LABEL_LAYERS if l in layers_present]
    if not labels_present:
        lint.fail("label tiers", "none of " + ", ".join(LABEL_LAYERS))
    elif len(labels_present) < len(LABEL_LAYERS):
        lint.warn("label tiers", "only " + ", ".join(labels_present))
    else:
        lint.ok("label tiers", "all three present")

    for z in zooms:
        s = per_zoom[z]
        top = ", ".join(f"{n}={c}"
                        for n, c in sorted(s["layers"].items(),
                                           key=lambda kv: -kv[1])[:3])
        print(f"  z{z:<3} {s['tiles']:>6} tiles  {top}"
              f"  max tile {s['max_tile_bytes'] / KB:.0f} KB")
        over_ceiling = s["max_tile_bytes"] > args.ceiling_kb * KB
        over_budget = s["max_tile_bytes"] > args.budget_kb * KB
        if over_ceiling:
            lint.fail(f"z{z} tile size",
                      f"{s['max_tile_bytes'] / KB:.0f} KB over the "
                      f"{args.ceiling_kb} KB hard ceiling")
        elif over_budget:
            lint.warn(f"z{z} tile size",
                      f"{s['max_tile_bytes'] / KB:.0f} KB over the "
                      f"{args.budget_kb} KB buildings budget")

    # buildings LOD curve: feature counts must not drop as zoom increases
    # (drop-smallest thins going OUT, not in), and no zoom may be empty
    # while its neighbour has buildings.
    b = {z: per_zoom[z]["layers"].get("buildings", 0) for z in zooms}
    for zi in range(len(zooms) - 1):
        z0, z1 = zooms[zi], zooms[zi + 1]
        if b[z1] and not b[z0]:
            lint.fail(f"buildings LOD z{z0}",
                      f"empty at z{z0} but {b[z1]} at z{z1}")
        elif b[z0] and b[z0] > b[z1]:
            lint.warn(f"buildings LOD z{z0}->z{z1}",
                      f"{b[z0]} at z{z0} > {b[z1]} at z{z1}")
    if b:
        peak = max(b)
        if b[peak]:
            lint.ok("buildings LOD curve",
                    " ".join(f"z{z}:{b[z]}" for z in zooms))
        labels_per_zoom = {
            str(z): {tier: per_zoom[z]["layers"].get(tier, 0)
                     for tier in LABEL_LAYERS} for z in zooms}
        print("\nlabels per tier per zoom")
        for z in zooms:
            row = labels_per_zoom[str(z)]
            print(f"  z{z:<3} " + "  ".join(
                f"{tier.split('_')[0]} {n}" for tier, n in row.items()))
        if any(any(row.values()) for row in labels_per_zoom.values()):
            lint.ok("label features", "decoded per tier per zoom")
        else:
            lint.warn("label features", "zero label features at every zoom")

    if args.json:
        Path(args.json).write_text(json.dumps({
            "code": cfg["code"], "bbox": list(header.bbox),
            "zooms": zooms, "per_zoom": per_zoom,
            "layers": sorted(layers_present),
            "checks": lint.results,
        }, indent=2))
        print(f"\nwrote {args.json}")

    print(f"\n{lint.failures} failure(s), {lint.warnings} warning(s)")
    return lint


def main():
    ap = argparse.ArgumentParser(description="pmtiles render-data stats")
    ap.add_argument("--dir", required=True,
                    help="pack build dir holding config.json + <CODE>.pmtiles")
    ap.add_argument("--json", help="optional path for a JSON dump")
    ap.add_argument("--budget-kb", type=int, default=450,
                    help="warn over this stored tile size (depot default 450)")
    ap.add_argument("--ceiling-kb", type=int, default=500,
                    help="fail over this stored tile size (hard ceiling 500)")
    args = ap.parse_args()
    lint = run(args)
    sys.exit(1 if lint.failures else 0)


if __name__ == "__main__":
    main()
