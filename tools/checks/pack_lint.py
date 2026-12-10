#!/usr/bin/env python3
"""
Pack linter (SUB-18): the last gate before anything leaves the machine.

Mirrors the registry's inspectMapZip rules so a validation surprise like
Melbourne #2561 can never happen to us:
    - top-level layout only (no wrapping folder inside the zip)
    - config.json present with the required keys
    - <CODE>.pmtiles named exactly after the config code
    - version equals the release tag (when --tag is given)
    - both buildings index forms present (.bin for game 1.4+, .json for 1.3)
    - population equals the sum of pop sizes (the registry recomputes it)
    - demand referential integrity: no phantom points, no orphan pops
    - pmtiles archive internally consistent (header vs directory totals)

Run from the repo root, inside the depot conda env (stdlib only, but the
env keeps every repo tool runnable the same way):

    conda run --no-capture-output -n depot \
        python tools/checks/pack_lint.py --dir cities/bogota/build/BOG

    conda run --no-capture-output -n depot \
        python tools/checks/pack_lint.py --zip cities/bogota/releases/BOG-v1.0.0.zip \
        --tag v1.0.0-BOG

Modes:
    --dir PATH   lint the staged build artifacts. demand_data.json may be
                 absent during M2 (reported as a warning, not a failure).
    --zip PATH   lint a release zip the way the registry will: every file
                 at the top level, demand_data.json required.
    --tag TAG    the release tag the zip was cut from; config.version must
                 equal it (registry rule). Optional before the first tag.
    --deep       also stream-count the buildings in buildings_index.json
                 against stats.count, and fully parse roads/runways
                 GeoJSON instead of checking their headers.

Exit code 0 when every check passed (warnings allowed), 1 otherwise.
"""

import argparse
import json
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
try:
    from tools.checks import streams
except ImportError:
    print("\n!! Run this from the repo root:\n"
          "    conda run --no-capture-output -n depot "
          "python tools/checks/pack_lint.py --dir <build dir>\n",
          file=sys.stderr)
    raise

REQUIRED_FILES = [
    "config.json",
    "demand_data.json",
    "roads.geojson",
    "runways_taxiways.geojson",
    "buildings_index.bin",
    "buildings_index.json",
]

KNOWN_OPTIONAL = [
    "ocean_depth_index.json",
    "building_tags.json",
    "walk_graph.bin.gz",
]

CONFIG_KEYS = ["code", "name", "country", "version", "population", "bbox",
               "initialViewState"]


class Lint:
    def __init__(self):
        self.failures = 0
        self.warnings = 0
        self.checks = 0

    def check(self, ok, label, detail=""):
        self.checks += 1
        state = "PASS" if ok else "FAIL"
        print(f"  [{state}] {label}" + (f"  {detail}" if detail else ""))
        if not ok:
            self.failures += 1
        return ok

    def warn(self, label, detail=""):
        self.checks += 1
        print(f"  [WARN] {label}" + (f"  {detail}" if detail else ""))
        self.warnings += 1

    def fail(self, label, detail=""):
        self.checks += 1
        print(f"  [FAIL] {label}" + (f"  {detail}" if detail else ""))
        self.failures += 1


def lint_config(raw, lint, tag):
    try:
        cfg = json.loads(raw)
    except Exception as exc:
        lint.fail("config.json parses as JSON", f"({exc})")
        return None
    if not isinstance(cfg, dict):
        lint.fail("config.json is a JSON object")
        return None
    missing = [k for k in CONFIG_KEYS if k not in cfg]
    lint.check(not missing, "config.json has every required key",
               ("missing: " + ", ".join(missing)) if missing else "")
    if missing:
        return None
    code = cfg["code"]
    lint.check(isinstance(code, str) and 2 <= len(code) <= 3 and code.isupper(),
               "config code is a 2-3 letter uppercase string", f"({code})")
    bbox = cfg["bbox"]
    ok = (isinstance(bbox, list) and len(bbox) == 4
          and all(isinstance(v, (int, float)) for v in bbox)
          and bbox[0] < bbox[2] and bbox[1] < bbox[3])
    lint.check(ok, "config bbox is [min_lon, min_lat, max_lon, max_lat]", str(bbox))
    ivs = cfg["initialViewState"]
    ok = (isinstance(ivs, dict)
          and all(k in ivs for k in ("latitude", "longitude", "zoom")))
    lint.check(ok, "config initialViewState has latitude/longitude/zoom")
    lint.check(isinstance(cfg["population"], int) and cfg["population"] >= 0,
               "config population is a non-negative integer",
               f"({cfg['population']})")
    if tag:
        expected = (f"v{cfg['version']}-{code}", str(cfg["version"]))
        lint.check(tag in expected, "config version matches the release tag",
                   f"(config {cfg['version']!r} accepts {expected[0]!r} or "
                   f"{expected[1]!r}, got tag {tag!r})")
    return cfg


def lint_demand(raw, lint, cfg):
    try:
        demand = json.loads(raw)
    except Exception as exc:
        lint.fail("demand_data.json parses as JSON", f"({exc})")
        return
    points = demand.get("points")
    pops = demand.get("pops")
    if not isinstance(points, list) or not isinstance(pops, list):
        lint.fail("demand_data.json has points and pops arrays")
        return
    point_ids = set()
    dup_points = 0
    for p in points:
        pid = p.get("id")
        if pid in point_ids:
            dup_points += 1
        point_ids.add(pid)
    lint.check(dup_points == 0, "demand point ids are unique",
               f"({dup_points} duplicates)")
    pop_ids = set()
    dup_pops = 0
    bad_refs = 0
    bad_sizes = 0
    total_size = 0
    for pop in pops:
        pop_id = pop.get("id")
        if pop_id in pop_ids:
            dup_pops += 1
        pop_ids.add(pop_id)
        size = pop.get("size")
        if not isinstance(size, int) or size <= 0:
            bad_sizes += 1
        else:
            total_size += size
        for key in ("residenceId", "jobId"):
            if pop.get(key) not in point_ids:
                bad_refs += 1
    lint.check(dup_pops == 0, "pop ids are unique", f"({dup_pops} duplicates)")
    lint.check(bad_sizes == 0, "every pop has a positive integer size",
               f"({bad_sizes} bad)")
    lint.check(bad_refs == 0,
               "every pop residenceId/jobId points at an existing point",
               f"({bad_refs} dangling)")
    declared_ids = set()
    for p in points:
        for pop_id in p.get("popIds", []):
            declared_ids.add(pop_id)
    orphan_pops = len(pop_ids - declared_ids)
    lint.check(orphan_pops == 0,
               "no pop is orphaned (every pop is in a point's popIds)",
               f"({orphan_pops} orphaned)")
    phantom = len(declared_ids - pop_ids)
    lint.check(phantom == 0, "no point references a pop that does not exist",
               f"({phantom} phantom)")
    if cfg is not None:
        lint.check(cfg["population"] == total_size,
                   "config population equals the sum of pop sizes",
                   f"(config {cfg['population']} vs pops {total_size})")


def lint_pmtiles(name, raw, lint, cfg):
    if raw is None:
        lint.fail(f"{name} present", "(missing)")
        return
    try:
        header = streams.pmtiles_header(raw)
    except Exception as exc:
        lint.fail(f"{name} is a readable PMTiles v3 archive", f"({exc})")
        return
    lint.check(header.tile_type == 1, f"{name} carries MVT tiles",
               f"(tile type {header.tile_type})")
    problems = header.sanity()
    lint.check(not problems, f"{name} header is internally consistent",
               ("; ".join(problems)) if problems else "")
    try:
        entries = streams.pmtiles_entries(raw, header)
    except Exception as exc:
        lint.fail(f"{name} directory validates against its header", f"({exc})")
        return
    lint.check(True, f"{name} directory validates against its header",
               f"({len(entries)} entries, {header.addressed_tiles} tiles, "
               f"z{header.min_zoom}-{header.max_zoom})")
    if cfg is not None and isinstance(cfg.get("bbox"), list):
        pb = header.bbox
        cb = [float(v) for v in cfg["bbox"]]
        inside = (pb[0] >= cb[0] - 0.05 and pb[1] >= cb[1] - 0.05
                  and pb[2] <= cb[2] + 0.05 and pb[3] <= cb[3] + 0.05)
        lint.check(inside, f"{name} bbox sits inside the config bbox",
                   f"(pmtiles {pb})")


def lint_buildings_index(name, raw, lint, deep):
    if raw is None:
        lint.fail(f"{name} present", "(missing)")
        return
    try:
        header = streams.read_index_header(raw)
    except Exception as exc:
        lint.fail(f"{name} index header parses", f"({exc})")
        return
    stats = header.get("stats") or {}
    count = stats.get("count")
    grid = header.get("grid") or [0, 0]
    max_idx = -1
    cells = 0
    for gx, gy, n, hi in streams.iter_index_cells(raw):
        cells += 1
        max_idx = max(max_idx, hi)
    lint.check(isinstance(count, int) and count > 0,
               "index stats.count is a positive integer", str(count))
    lint.check(count is None or max_idx < count,
               "every cell references an existing building index",
               f"(max referenced {max_idx}, count {count})")
    lint.check(cells <= grid[0] * grid[1], "cell count fits the declared grid",
               f"({cells} cells in grid {grid})")
    if deep:
        seen = sum(1 for _ in streams.iter_json_array(raw, "buildings"))
        lint.check(seen == count,
                   "buildings array length equals stats.count (--deep)",
                   f"({seen} vs {count})")


def lint_geojson(name, raw, lint, deep):
    if raw is None:
        lint.fail(f"{name} present", "(missing)")
        return
    if deep and isinstance(raw, Path):
        try:
            n = sum(1 for _ in streams.iter_geojson_features(raw))
            lint.check(True, f"{name} parses as a FeatureCollection",
                       f"({n} features)")
        except Exception as exc:
            lint.fail(f"{name} is not valid GeoJSON", f"({exc})")
        return
    head = raw[:4096] if isinstance(raw, bytes) else \
        raw.open("r", encoding="utf-8", errors="ignore").read(4096)
    probe = b'"FeatureCollection"' if isinstance(head, bytes) else '"FeatureCollection"'
    lint.check(probe in head, f"{name} starts like a FeatureCollection")


def lint_zip_layout(names, lint):
    wrapped = [n for n in names if "/" in n]
    lint.check(not wrapped, "zip has no wrapping folder (top-level layout only)",
               (", ".join(wrapped[:3]) + "...") if wrapped else "")
    missing = [n for n in REQUIRED_FILES if n not in names]
    lint.check(not missing, "every required pack file is present",
               ("missing: " + ", ".join(missing)) if missing else "")
    extras = [n for n in names
              if n not in REQUIRED_FILES and n not in KNOWN_OPTIONAL]
    if extras:
        lint.warn("unexpected top-level files in the pack",
                  ": " + ", ".join(sorted(extras)))


def run_zip(args):
    lint = Lint()
    print(f"\n=== SUB-18 pack lint (zip): {args.zip} ===")
    with zipfile.ZipFile(args.zip) as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
        lint_zip_layout(names, lint)
        cfg = None
        if "config.json" in names:
            cfg = lint_config(zf.read("config.json"), lint, args.tag)
        else:
            lint.fail("config.json is in the zip")
        if cfg:
            pm_name = f"{cfg['code']}.pmtiles"
            lint.check(pm_name in names,
                       "the pmtiles file is named exactly after the code",
                       f"({pm_name})")
            if pm_name in names:
                lint_pmtiles(pm_name, zf.read(pm_name), lint, cfg)
        if "demand_data.json" in names:
            lint_demand(zf.read("demand_data.json"), lint, cfg)
        else:
            lint.fail("demand_data.json is in the zip", "(required for a release)")
        if "buildings_index.bin" in names:
            lint.check(zf.getinfo("buildings_index.bin").file_size > 0,
                       "buildings_index.bin is not empty")
        lint_buildings_index("buildings_index.json",
                             zf.read("buildings_index.json")
                             if "buildings_index.json" in names else None,
                             lint, args.deep)
        for geo in ("roads.geojson", "runways_taxiways.geojson"):
            lint_geojson(geo, zf.read(geo) if geo in names else None, lint, args.deep)
    return lint


def run_dir(args):
    lint = Lint()
    src = Path(args.dir)
    print(f"\n=== SUB-18 pack lint (staged): {src} ===")
    names = [p.name for p in src.iterdir() if p.is_file()]
    cfg = None
    if "config.json" in names:
        cfg = lint_config((src / "config.json").read_text(encoding="utf-8"),
                          lint, args.tag)
    else:
        lint.fail("config.json is present in the staged pack")
    if cfg:
        pm_name = f"{cfg['code']}.pmtiles"
        lint.check(pm_name in names,
                   "the pmtiles file is named exactly after the code",
                   f"({pm_name})")
        if pm_name in names:
            lint_pmtiles(pm_name, src / pm_name, lint, cfg)
    if "demand_data.json" in names:
        lint_demand((src / "demand_data.json").read_text(encoding="utf-8"),
                    lint, cfg)
    else:
        lint.warn("demand_data.json not staged yet",
                  "(fine during M2; required before the SUB-21 release tag)")
    for name in ("buildings_index.bin", "buildings_index.json"):
        if name in names:
            if name.endswith(".bin"):
                lint.check((src / name).stat().st_size > 0,
                           "buildings_index.bin is not empty")
            else:
                lint_buildings_index(name, src / name, lint, args.deep)
        else:
            lint.fail(f"{name} present in the staged pack", "(missing)")
    for geo in ("roads.geojson", "runways_taxiways.geojson"):
        lint_geojson(geo, src / geo if geo in names else None, lint, args.deep)
    return lint


def main():
    ap = argparse.ArgumentParser(
        description="Lint a Subway Builder map pack (SUB-18).",
        epilog=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", help="staged build artifacts directory")
    ap.add_argument("--zip", help="release zip")
    ap.add_argument("--tag", help="release tag; config.version must equal it")
    ap.add_argument("--deep", action="store_true",
                    help="also stream-count the index buildings and parse GeoJSON")
    args = ap.parse_args()
    if bool(args.dir) == bool(args.zip):
        print("!! Give exactly one of --dir or --zip", file=sys.stderr)
        sys.exit(2)
    lint = run_zip(args) if args.zip else run_dir(args)
    print(f"\n{lint.checks} checks: {lint.checks - lint.failures - lint.warnings} passed, "
          f"{lint.warnings} warnings, {lint.failures} failures")
    sys.exit(1 if lint.failures else 0)


if __name__ == "__main__":
    main()
