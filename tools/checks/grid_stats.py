#!/usr/bin/env python3
"""
Grid quality statistics (SUB-18): where density exists in the source data,
where it survived the tile budget, and where the map will look empty.

This is the tool that turns a vague "density looks patchy in places" into
numbers with coordinates: per-cell building counts and footprint coverage
from the cleaned Overture set, the same per cell from the game's buildings
index, rendered building counts per zoom straight out of the PMTiles
archive (so drop-smallest-as-needed and LOD losses are visible), and road
length per cell so empty-but-roaded cells (the ones a player will notice)
can be listed by location.

Inputs (artifacts of the M1 build, paths from city.yml, single source of
truth): demand.out_dir/buildings_cleaned.json, buildings_index.json,
<CODE>.pmtiles, roads.geojson. Optional with --source: the raw Overture
buildings.geojson (adds a filter-loss section; slow, ~839 MB).

Outputs, written next to the artifacts:
    grid_stats_report.txt   the human report
    grid_stats_cells.csv   one row per report cell (all metrics), for
                           spreadsheet or follow-up analysis

Run from the repo root, inside the depot conda env:

    conda run --no-capture-output -n depot \
        python tools/checks/grid_stats.py
    conda run --no-capture-output -n depot \
        python tools/checks/grid_stats.py --source

Metrics used in the report, defined exactly (also printed in the report):
    spacing       median great-circle distance between the centres of
                  neighbouring built cells (8-neighbourhood)
    locality      share of the total building footprint area held by the
                  10% of cells with the largest footprint
    polycentrism  count of 8-connected components of cells whose building
                  count is at least 25% of the busiest cell, with the
                  component centres listed
Everything streams; peak memory is one report grid (about 11k cells).
"""

import argparse
import csv
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
try:
    from tools.checks import streams
except ImportError:
    print("\n!! Run this from the repo root:\n"
          "    conda run --no-capture-output -n depot "
          "python tools/checks/grid_stats.py\n",
          file=sys.stderr)
    raise

DEFAULT_CITY_YML = REPO / "cities" / "bogota" / "city.yml"
DEFAULT_CELL_DEG = 0.0045
METRES_PER_DEG = 111320.0
RENDER_ZOOMS = (12, 13, 14, 15)


def die(msg):
    print("\n!!! " + msg + "\n", file=sys.stderr)
    sys.exit(1)


def load_city_cfg(path):
    try:
        import yaml
    except ImportError:
        die("PyYAML is not installed in this Python environment.\n"
            "    conda run -n depot pip install pyyaml")
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    for key in ("code", "extent", "demand"):
        if not isinstance(cfg, dict) or key not in cfg:
            die(f"{path} is missing required key '{key}'.")
    out_dir = cfg["demand"].get("out_dir")
    if not out_dir:
        die(f"{path} is missing demand.out_dir (where the build artifacts live).")
    return cfg


class Grid:
    """Report grid: ~square cells in metres over the city bbox."""

    def __init__(self, bbox, cell_deg):
        self.bbox = [float(v) for v in bbox]
        self.cell_lat = float(cell_deg)
        self.lat_mid = (self.bbox[1] + self.bbox[3]) / 2
        self.cell_lon = self.cell_deg_to_lon(self.cell_lat, self.lat_mid)
        # epsilon guards against FP artifacts: a span that is an exact
        # multiple of the cell size must not round up to an extra cell
        # (e.g. 4.64 - 4.60 = 0.04000000000000026 / 0.002 -> 20.000000000000004)
        self.cols = max(1, math.ceil((self.bbox[2] - self.bbox[0]) / self.cell_lon - 1e-9))
        self.rows = max(1, math.ceil((self.bbox[3] - self.bbox[1]) / self.cell_lat - 1e-9))

    @staticmethod
    def cell_deg_to_lon(cell_deg, lat_deg):
        return cell_deg / math.cos(math.radians(lat_deg))

    def cell_of(self, lon, lat):
        cx = int((lon - self.bbox[0]) / self.cell_lon)
        cy = int((lat - self.bbox[1]) / self.cell_lat)
        if not (0 <= cx < self.cols and 0 <= cy < self.rows):
            return None
        return cx, cy

    def cell_center(self, cx, cy):
        return (self.bbox[0] + (cx + 0.5) * self.cell_lon,
                self.bbox[1] + (cy + 0.5) * self.cell_lat)

    def cell_area_m2(self):
        return (self.cell_lat * METRES_PER_DEG) * \
               (self.cell_lon * METRES_PER_DEG * math.cos(math.radians(self.lat_mid)))

    def size_str(self):
        lat_m = self.cell_lat * METRES_PER_DEG
        lon_m = self.cell_lon * METRES_PER_DEG * math.cos(math.radians(self.lat_mid))
        return f"{self.cols} x {self.rows} cells, {lat_m:.0f} m x {lon_m:.0f} m"


def outer_rings(geometry):
    """Yield the outer ring of every polygon of a GeoJSON geometry."""
    if not geometry:
        return
    gtype = geometry.get("type")
    if gtype == "Polygon":
        coords = geometry.get("coordinates") or []
        if coords:
            yield coords[0]
    elif gtype == "MultiPolygon":
        for poly in geometry.get("coordinates") or []:
            if poly:
                yield poly[0]


def ring_area_m2(ring):
    """Shoelace area of one ring, equirectangular-corrected at the ring's
    own latitude. Holes are ignored (buildings rarely have meaningful
    courtyards in the cleaned set; this is a statistics tool)."""
    if len(ring) < 3:
        return 0.0
    twice = 0.0
    lat_sum = 0.0
    for i in range(len(ring) - 1):
        x0, y0 = ring[i][0], ring[i][1]
        x1, y1 = ring[i + 1][0], ring[i + 1][1]
        twice += x0 * y1 - x1 * y0
        lat_sum += y0
    lat = lat_sum / (len(ring) - 1)
    area_deg2 = abs(twice) / 2
    return area_deg2 * (METRES_PER_DEG ** 2) * math.cos(math.radians(lat))


def ring_centroid(ring):
    n = len(ring)
    if n == 0:
        return None
    lon = sum(p[0] for p in ring) / n
    lat = sum(p[1] for p in ring) / n
    return lon, lat


def line_length_m(coords):
    total = 0.0
    for i in range(len(coords) - 1):
        x0, y0 = coords[i][0], coords[i][1]
        x1, y1 = coords[i + 1][0], coords[i + 1][1]
        dx = (x1 - x0) * METRES_PER_DEG * math.cos(math.radians((y0 + y1) / 2))
        dy = (y1 - y0) * METRES_PER_DEG
        total += math.hypot(dx, dy)
    return total


class CellStats:
    def __init__(self, grid):
        self.grid = grid
        n = grid.cols * grid.rows
        self.n_cleaned = [0] * n
        self.area_m2 = [0.0] * n
        self.n_index = [0] * n
        self.n_raw = [0] * n
        self.road_m = [0.0] * n
        self.render = {z: [0.0] * n for z in RENDER_ZOOMS}

    def idx(self, cell):
        return cell[1] * self.grid.cols + cell[0]


def tile_bounds(z, x, y):
    n = 2 ** z
    lon0 = x / n * 360.0 - 180.0
    lon1 = (x + 1) / n * 360.0 - 180.0
    lat0 = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 1) / n))))
    lat1 = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    return lon0, lat0, lon1, lat1


def pass_geojson_buildings(path, cells, field, label, count_only):
    t0 = time.time()
    seen = 0
    for feature in streams.iter_geojson_features(path):
        seen += 1
        if seen % 200000 == 0:
            print(f"    {label}: {seen:,} features...", flush=True)
        geom = feature.get("geometry") or {}
        rings = list(outer_rings(geom))
        if not rings:
            continue
        if count_only:
            ring = rings[0]
            best_area = 0.0
        else:
            best_area = -1.0
            ring = None
            for candidate in rings:
                area = ring_area_m2(candidate)
                if area > best_area:
                    best_area = area
                    ring = candidate
        centre = ring_centroid(ring)
        if centre is None:
            continue
        cell = cells.grid.cell_of(*centre)
        if cell is None:
            continue
        i = cells.idx(cell)
        if field == "n_raw":
            cells.n_raw[i] += 1
        else:
            cells.n_cleaned[i] += 1
            if not count_only:
                cells.area_m2[i] += best_area
    print(f"    {label}: {seen:,} features in {time.time() - t0:.0f}s", flush=True)
    return seen


def pass_roads(path, cells):
    t0 = time.time()
    seen = 0
    for feature in streams.iter_geojson_features(path):
        seen += 1
        geom = feature.get("geometry") or {}
        gtype = geom.get("type")
        lines = []
        if gtype == "LineString":
            lines.append(geom.get("coordinates") or [])
        elif gtype == "MultiLineString":
            lines.extend(geom.get("coordinates") or [])
        for coords in lines:
            for i in range(len(coords) - 1):
                x0, y0 = coords[i][0], coords[i][1]
                x1, y1 = coords[i + 1][0], coords[i + 1][1]
                seg = line_length_m([coords[i], coords[i + 1]])
                mid_lon = (x0 + x1) / 2
                mid_lat = (y0 + y1) / 2
                cell = cells.grid.cell_of(mid_lon, mid_lat)
                if cell is not None:
                    cells.road_m[cells.idx(cell)] += seg
    print(f"    roads: {seen:,} features in {time.time() - t0:.0f}s", flush=True)


def pass_index(path, cells):
    """Map the game's 100 m grid cells onto report cells and validate the
    index against its own header."""
    t0 = time.time()
    header = streams.read_index_header(path)
    stats = header.get("stats") or {}
    declared = stats.get("count")
    cs = header["cs"]
    bb = header["bbox"]
    lat_mid = (bb[1] + bb[3]) / 2
    cs_lon = cs / math.cos(math.radians(lat_mid))
    grid_cols = header["grid"][0] - 1
    grid_rows = header["grid"][1] - 1
    rows_done = 0
    max_idx = -1
    total = 0
    for gx, gy, n, hi in streams.iter_index_cells(path):
        total += n
        max_idx = max(max_idx, hi)
        rows_done += 1
        if not (0 <= gx < grid_cols and 0 <= gy < grid_rows):
            continue
        lon = bb[0] + (gx + 0.5) * cs_lon
        lat = bb[1] + (gy + 0.5) * cs
        cell = cells.grid.cell_of(lon, lat)
        if cell is not None:
            cells.n_index[cells.idx(cell)] += n
    print(f"    index: {rows_done:,} cells, {total:,} buildings in {time.time() - t0:.0f}s",
          flush=True)
    problems = []
    if declared is not None and declared != total:
        problems.append(f"stats.count {declared} != streamed total {total}")
    if max_idx >= (declared or total):
        problems.append(f"cell references building index {max_idx} >= count {declared}")
    return total, declared, problems


def pass_pmtiles(path, cells):
    """Per-layer, per-zoom feature totals for every layer, plus per-cell
    rendered building counts at the zooms the game displays close-up."""
    t0 = time.time()
    header = streams.pmtiles_header(path)
    entries = streams.pmtiles_entries(path, header)
    try:
        meta = streams.pmtiles_metadata(path, header)
    except Exception:
        meta = {}
    vector_layers = [l.get("id") for l in meta.get("vector_layers", []) if l.get("id")]
    building_layers = [name for name in vector_layers if "building" in name.lower()]
    if len(building_layers) > 1:
        building_layers = [n for n in building_layers if n.lower() == "buildings"] or building_layers
    building_layer = building_layers[0] if building_layers else None
    totals = {}
    tiles_done = 0
    for z, x, y, layers in streams.iter_tiles(path, header, entries):
        tiles_done += 1
        for name, count in layers.items():
            totals.setdefault(z, {})
            totals[z][name] = totals[z].get(name, 0) + count
        if building_layer and z in cells.render and building_layer in layers:
            count = layers[building_layer]
            if count:
                lon0, lat0, lon1, lat1 = tile_bounds(z, x, y)
                overlap_lon = min(lon1, cells.grid.bbox[2]) - max(lon0, cells.grid.bbox[0])
                overlap_lat = min(lat1, cells.grid.bbox[3]) - max(lat0, cells.grid.bbox[1])
                if overlap_lon <= 0 or overlap_lat <= 0:
                    continue
                tile_area = (lon1 - lon0) * (lat1 - lat0)
                cx0 = max(0, int((max(lon0, cells.grid.bbox[0]) - cells.grid.bbox[0])
                                 / cells.grid.cell_lon))
                cx1 = min(cells.grid.cols - 1,
                          int((min(lon1, cells.grid.bbox[2]) - cells.grid.bbox[0])
                              / cells.grid.cell_lon))
                cy0 = max(0, int((max(lat0, cells.grid.bbox[1]) - cells.grid.bbox[1])
                                 / cells.grid.cell_lat))
                cy1 = min(cells.grid.rows - 1,
                          int((min(lat1, cells.grid.bbox[3]) - cells.grid.bbox[1])
                              / cells.grid.cell_lat))
                for cy in range(cy0, cy1 + 1):
                    for cx in range(cx0, cx1 + 1):
                        cl = cells.grid.bbox[0] + max(cx, (lon0 - cells.grid.bbox[0])
                                                      / cells.grid.cell_lon) * cells.grid.cell_lon
                        cl2 = cells.grid.bbox[0] + min(cx + 1, (lon1 - cells.grid.bbox[0])
                                                       / cells.grid.cell_lon) * cells.grid.cell_lon
                        cb = cells.grid.bbox[1] + max(cy, (lat0 - cells.grid.bbox[1])
                                                      / cells.grid.cell_lat) * cells.grid.cell_lat
                        cb2 = cells.grid.bbox[1] + min(cy + 1, (lat1 - cells.grid.bbox[1])
                                                       / cells.grid.cell_lat) * cells.grid.cell_lat
                        w = max(0.0, cl2 - cl) * max(0.0, cb2 - cb) / tile_area
                        cells.render[z][cells.idx((cx, cy))] += count * w
    print(f"    pmtiles: {tiles_done:,} tiles in {time.time() - t0:.0f}s "
          f"(buildings layer: {building_layer})", flush=True)
    return header, meta, vector_layers, building_layer, totals, tiles_done


def spacing_median(cells):
    """Median distance between the centres of adjacent built cells
    (8-neighbourhood), in metres."""
    import statistics
    dists = []
    cols = cells.grid.cols
    built = [i for i, n in enumerate(cells.n_cleaned) if n > 0]
    built_set = set(built)
    for i in built:
        cx, cy = i % cols, i // cols
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                if dx == 0 and dy == 0:
                    continue
                j = i + dy * cols + dx
                if j in built_set and 0 <= cx + dx < cols:
                    if dx == -1 and cx == 0:
                        continue
                    if dx == 1 and cx == cols - 1:
                        continue
                    if j < 0 or j >= len(cells.n_cleaned):
                        continue
                    lon1, lat1 = cells.grid.cell_center(cx, cy)
                    lon2, lat2 = cells.grid.cell_center(cx + dx, cy + dy)
                    dists.append(line_length_m([[lon1, lat1], [lon2, lat2]]))
    return statistics.median(dists) if dists else 0.0


def locality_share(cells):
    """Share of total footprint area held by the top 10% of cells."""
    areas = sorted((a for a in cells.area_m2 if a > 0), reverse=True)
    if not areas:
        return 0.0
    top = max(1, len(areas) // 10)
    return sum(areas[:top]) / sum(areas)


def polycentrism_clusters(cells, threshold=0.25):
    """8-connected components of cells at >= threshold * busiest cell."""
    cols = cells.grid.cols
    rows = cells.grid.rows
    peak = max(cells.n_cleaned) if cells.n_cleaned else 0
    if peak == 0:
        return 0, []
    hot = threshold * peak
    seen = [False] * (cols * rows)
    clusters = []
    for i in range(cols * rows):
        if seen[i] or cells.n_cleaned[i] < hot:
            continue
        stack = [i]
        seen[i] = True
        members = []
        while stack:
            j = stack.pop()
            members.append(j)
            cx, cy = j % cols, j // cols
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    nx, ny = cx + dx, cy + dy
                    if not (0 <= nx < cols and 0 <= ny < rows):
                        continue
                    k = ny * cols + nx
                    if not seen[k] and cells.n_cleaned[k] >= hot:
                        seen[k] = True
                        stack.append(k)
        lon = sum(cells.grid.cell_center(m % cols, m // cols)[0] for m in members) / len(members)
        lat = sum(cells.grid.cell_center(m % cols, m // cols)[1] for m in members) / len(members)
        clusters.append((lon, lat, len(members), sum(cells.n_cleaned[m] for m in members)))
    clusters.sort(key=lambda c: -c[3])
    return len(clusters), clusters


def write_cells_csv(path, cells):
    cols = cells.grid.cols
    rows = cells.grid.rows
    cell_area = cells.grid.cell_area_m2()
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["cell_id", "lon", "lat", "n_cleaned", "area_m2_cleaned",
                     "coverage_pct", "n_index", "n_raw",
                     "n_z12", "n_z13", "n_z14", "n_z15", "road_m"])
        for cy in range(rows - 1, -1, -1):
            for cx in range(cols):
                i = cy * cols + cx
                lon, lat = cells.grid.cell_center(cx, cy)
                w.writerow([f"{cx:03d}_{cy:03d}", f"{lon:.6f}", f"{lat:.6f}",
                            cells.n_cleaned[i], f"{cells.area_m2[i]:.1f}",
                            f"{100 * cells.area_m2[i] / cell_area:.2f}",
                            cells.n_index[i], cells.n_raw[i],
                            f"{cells.render[12][i]:.3f}", f"{cells.render[13][i]:.3f}",
                            f"{cells.render[14][i]:.3f}", f"{cells.render[15][i]:.3f}",
                            f"{cells.road_m[i]:.0f}"])


def fmt_int(n):
    return f"{n:,}"


def main():
    ap = argparse.ArgumentParser(
        description="Grid quality statistics over the build artifacts (SUB-18).",
        epilog=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--city-yml", default=str(DEFAULT_CITY_YML),
                    help="city config (default: cities/bogota/city.yml)")
    ap.add_argument("--source", action="store_true",
                    help="also scan the raw Overture buildings (adds the filter-loss section)")
    ap.add_argument("--cell-deg", type=float, default=None,
                    help="report cell size in degrees of latitude (default 0.0045, ~500 m)")
    args = ap.parse_args()

    cfg = load_city_cfg(args.city_yml)
    code = cfg["code"]
    bbox = cfg["extent"]["bbox"]
    out_dir = REPO / cfg["demand"]["out_dir"]
    qa = ((cfg.get("qa") or {}).get("checks") or {})
    cell_deg = args.cell_deg or qa.get("report_cell_deg") or DEFAULT_CELL_DEG

    cleaned = out_dir / "buildings_cleaned.json"
    index = out_dir / "buildings_index.json"
    pmtiles = out_dir / f"{code}.pmtiles"
    roads = out_dir / "roads.geojson"
    for p in (cleaned, index, pmtiles, roads):
        if not p.exists():
            die(f"artifact not found: {p}\n"
                f"    Build it first (cities/bogota/build_basemap.py), or point "
                f"demand.out_dir in city.yml at the right directory.")
    source = out_dir / "buildings.geojson"
    if args.source and not source.exists():
        die(f"--source needs the raw Overture file at {source}")

    grid = Grid(bbox, cell_deg)
    cells = CellStats(grid)
    print(f"Grid quality statistics: {cfg.get('name', code)} ({code})")
    print(f"  grid: {grid.size_str()} over bbox {bbox}")

    print("  [1/5] cleaned buildings (buildings_cleaned.json)", flush=True)
    n_cleaned = pass_geojson_buildings(cleaned, cells, "n_cleaned",
                                       "cleaned", count_only=False)
    print("  [2/5] buildings index (buildings_index.json)", flush=True)
    n_index, declared, index_problems = pass_index(index, cells)
    print("  [3/5] rendered buildings (BOG.pmtiles)", flush=True)
    pm_header, meta, vector_layers, building_layer, totals, n_tiles = \
        pass_pmtiles(pmtiles, cells)
    print("  [4/5] roads (roads.geojson)", flush=True)
    pass_roads(roads, cells)
    n_raw = 0
    if args.source:
        print("  [5/6] raw Overture buildings (buildings.geojson)", flush=True)
        n_raw = pass_geojson_buildings(source, cells, "n_raw", "raw", count_only=True)

    print("  writing report + csv...", flush=True)

    cell_area = grid.cell_area_m2()
    built_cells = sum(1 for n in cells.n_cleaned if n > 0)
    total_area = sum(cells.area_m2)
    total_roads = sum(cells.road_m)
    report_path = out_dir / "grid_stats_report.txt"
    csv_path = out_dir / "grid_stats_cells.csv"

    lines = []
    lines.append(f"Grid quality statistics — {cfg.get('name', code)} ({code})")
    lines.append(f"generated {datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    lines.append(f"tool: tools/checks/grid_stats.py (SUB-18), cell size {grid.size_str()}")
    lines.append("")
    lines.append("Totals")
    lines.append(f"  cleaned buildings (buildings_cleaned.json): {fmt_int(n_cleaned)}")
    lines.append(f"  index buildings (buildings_index.json):    {fmt_int(n_index)}"
                 + ("" if n_index == n_cleaned else "  !! does not match cleaned"))
    if declared is not None and declared != n_index:
        lines.append(f"  !! index stats.count claims {fmt_int(declared)} but the cells stream to {fmt_int(n_index)}")
    for problem in index_problems:
        lines.append(f"  !! index problem: {problem}")
    lines.append(f"  building footprint area: {total_area / 1e6:.1f} km2")
    lines.append(f"  road length: {total_roads / 1000:.0f} km")
    lines.append(f"  cells with buildings: {fmt_int(built_cells)} of {fmt_int(grid.cols * grid.rows)} "
                 f"({100 * built_cells / (grid.cols * grid.rows):.1f}% of the grid)")
    peak = max(cells.n_cleaned) if cells.n_cleaned else 0
    lines.append(f"  busiest cell: {fmt_int(peak)} buildings")
    lines.append("")

    if args.source:
        lines.append("Source filter loss (raw -> cleaned, buildings over 40 m2 kept)")
        kept = 100.0 * n_cleaned / n_raw if n_raw else 0.0
        lines.append(f"  raw Overture features: {fmt_int(n_raw)}, kept {kept:.1f}%")
        worst = sorted(range(len(cells.n_raw)),
                       key=lambda i: -(cells.n_raw[i] - cells.n_cleaned[i]))[:10]
        lines.append("  cells losing the most features (lon, lat, raw, cleaned, kept %):")
        for i in worst:
            if cells.n_raw[i] == 0:
                continue
            lon, lat = grid.cell_center(i % grid.cols, i // grid.cols)
            kp = 100.0 * cells.n_cleaned[i] / cells.n_raw[i]
            lines.append(f"    {lon:.4f}, {lat:.4f}  raw {cells.n_raw[i]:5d}  "
                         f"cleaned {cells.n_cleaned[i]:5d}  kept {kp:5.1f}%")
        lines.append("")

    lines.append(f"Rendered buildings per zoom ({pmtiles.name}, layer '{building_layer}')")
    if building_layer is None:
        lines.append("  !! no buildings layer found in pmtiles metadata; "
                     "render counts are zero")
        lines.append(f"  metadata vector_layers: {', '.join(vector_layers) or '(none)'}")
    else:
        for z in sorted(totals):
            b = totals[z].get(building_layer, 0)
            allf = sum(totals[z].values())
            lines.append(f"  z{z:2d}: {fmt_int(b)} building features "
                         f"(all layers: {fmt_int(allf)})")
        for z in RENDER_ZOOMS:
            total_render = sum(cells.render[z])
            lines.append(f"  z{z}: {fmt_int(round(total_render))} building features "
                         f"allocated inside the grid")
        hot_cells = sum(1 for i in range(len(cells.n_cleaned))
                       if cells.n_cleaned[i] >= 50 and cells.render[14][i] < 0.5)
        lines.append(f"  cells with >= 50 cleaned buildings but < 1 rendered at z14: "
                     f"{fmt_int(hot_cells)}")
        if hot_cells:
            shown = 0
            lines.append("  worst offenders (lon, lat, cleaned, rendered z14):")
            order = sorted(range(len(cells.n_cleaned)),
                          key=lambda i: -(cells.n_cleaned[i] - cells.render[14][i]))
            for i in order:
                if cells.n_cleaned[i] >= 50 and cells.render[14][i] < 0.5:
                    lon, lat = grid.cell_center(i % grid.cols, i // grid.cols)
                    lines.append(f"    {lon:.4f}, {lat:.4f}  cleaned {cells.n_cleaned[i]:5d}  "
                                 f"rendered {cells.render[14][i]:5.0f}")
                    shown += 1
                    if shown >= 15:
                        break
    lines.append("")

    empty_roaded = [i for i in range(len(cells.road_m))
                   if cells.road_m[i] >= 250 and cells.n_cleaned[i] == 0]
    lines.append("Coverage gaps (cells with >= 250 m of road but no buildings)")
    lines.append(f"  count: {fmt_int(len(empty_roaded))}")
    shown = 0
    for i in sorted(empty_roaded, key=lambda i: -cells.road_m[i]):
        lon, lat = grid.cell_center(i % grid.cols, i // grid.cols)
        lines.append(f"    {lon:.4f}, {lat:.4f}  road {cells.road_m[i] / 1000:6.2f} km")
        shown += 1
        if shown >= 30:
            lines.append("    ...")
            break
    lines.append("")

    mismatches = [i for i in range(len(cells.n_cleaned))
                 if abs(cells.n_cleaned[i] - cells.n_index[i]) > max(2, 0.05 * cells.n_cleaned[i])]
    lines.append("Index vs cleaned per cell (game-cell to report-cell mapping)")
    lines.append(f"  cells where index and cleaned disagree by > 5%: {fmt_int(len(mismatches))}"
                 "  (small boundary effects are expected)")
    for i in sorted(mismatches, key=lambda i: -abs(cells.n_cleaned[i] - cells.n_index[i]))[:10]:
        lon, lat = grid.cell_center(i % grid.cols, i // grid.cols)
        lines.append(f"    {lon:.4f}, {lat:.4f}  cleaned {cells.n_cleaned[i]:6d}  "
                     f"index {cells.n_index[i]:6d}")
    lines.append("")

    spacing = spacing_median(cells)
    locality = locality_share(cells)
    n_clusters, clusters = polycentrism_clusters(cells)
    lines.append("Shape metrics (definitions at the end of this report)")
    lines.append(f"  spacing:     {spacing:.0f} m median built-cell separation")
    lines.append(f"  locality:    top 10% of cells hold {100 * locality:.1f}% of footprint area")
    lines.append(f"  polycentrism: {n_clusters} cluster(s) at >= 25% of peak cell density")
    for lon, lat, size, bld in clusters[:8]:
        lines.append(f"    centre {lon:.4f}, {lat:.4f}  ({size} cells, {fmt_int(bld)} buildings)")
    lines.append("")
    lines.append("Definitions")
    lines.append("  spacing       median distance between centres of 8-adjacent built cells")
    lines.append("  locality      share of total footprint area in the top 10% of cells by area")
    lines.append("  polycentrism  8-connected components of cells at >= 25% of the busiest cell")
    lines.append("  rendered      building features per tile read from the pmtiles archive,")
    lines.append("                allocated to report cells by tile/cell overlap area")
    lines.append("")

    write_cells_csv(csv_path, cells)
    report_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"  report: {report_path}")
    print(f"  cells:  {csv_path}")
    print("done.")


if __name__ == "__main__":
    main()
