#!/usr/bin/env python3
"""
Colombia demand adapter (SUB-13): DANE CNPV 2018 manzana-level residents.

First country adapter and the template for the rest of the portfolio:
turn one country's official statistics into the repo's common demand schema,
with every knob in the city.yml, the single source of truth. Jobs (SUB-14)
and home-work pairs (SUB-15) extend the same pattern.

Input (sources.residents in city.yml):
    MGN2018 integrado con CNPV2018, nivel de Manzana Censal: manzana
    polygons carrying anonymised CNPV 2018 census counts (national
    shapefile, ~400 MB, DANE geoportal). The 'nivel de Municipio' shapefile
    (~20 MB) provides control totals for the reconciliation report.

What the build stage does:
    1. keeps manzanas intersecting the city bbox; every municipality inside
       counts, and the report breaks them out so scope stays reviewable
    2. reads persons in private households (TPERSON_S) as the commuting pool
    3. treats special tracts properly: persons in Lugares Especiales de
       Alojamiento (TPERSON_L: prisons, barracks, hospitals, convents) never
       join the commuting pool. Mixed manzanas keep their point but carry a
       nonCommuting flag in the sidecar; pure-institutional manzanas are
       excluded and counted in the report. No later stage can mint phantom
       commuters out of a jail.
    4. counts anonymisation-suppressed manzanas (null counts) instead of
       guessing, and reconciles manzana sums against municipio control
       totals: delta = rural/dispersed + suppressed + bbox clipping
    5. snaps each point onto real dwelling blocks: the area-weighted
       centroid of building footprints inside the manzana (from the M1
       buildings_cleaned.json), falling back to the polygon representative
       point where no building matched

Output (demand.out_dir in city.yml, gitignored):
    residents_points.json   intermediate demand file: common-schema points
                            plus a per-manzana census sidecar, consumed by
                            SUB-14/SUB-15/SUB-16
    residents_report.txt    control totals, suppressed and LEA counts,
                            placement stats, municipio reconciliation

Run from the repo root inside the depot conda env:
    conda run --no-capture-output -n depot \
        python tools/adapters/colombia/dane_cnpv.py download
    conda run --no-capture-output -n depot \
        python tools/adapters/colombia/dane_cnpv.py build
    conda run --no-capture-output -n depot \
        python tools/adapters/colombia/dane_cnpv.py report

Stages:
    download    fetch + unzip the manzana and municipio shapefiles into
                sources.residents.dir and print sha256 sums (the SUB-29
                data-cache manifest reads them later)
    build       filter to bbox, snap to buildings, write the intermediate
                and the report
    report      reprint the report from the last build
"""

import argparse
import gc
import hashlib
import json
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
try:
    from tools.adapters import common
except ImportError:
    print("\n!! Run this from the repo root:\n"
          "    conda run --no-capture-output -n depot "
          "python tools/adapters/colombia/dane_cnpv.py <stage>\n",
          file=sys.stderr)
    raise

DEFAULT_CITY_YML = REPO / "cities" / "bogota" / "city.yml"

UA = "subway-builder-maps/0.1 (+https://github.com/bandicoutts/subway-builder-maps)"

# Rows to grab from the DANE geoportal download page (sources.residents.url).
# Each entry is (row text to keep, row text that disqualifies): the
# 'municipio clase' shapefile must not be mistaken for 'nivel de Municipio'.
# Fallback only since 2026-12-10: the download page is now a JS single-page
# app whose raw HTML has no table rows, so the pins live in city.yml
# (sources.residents.files) and stage_download prefers those. The scrape
# stays for the day DANE serves static HTML again, and dies loudly with its
# candidates whenever it finds nothing, as designed.
GEOPORTAL_ROWS = {
    "manzana": ("nivel de Manzana Censal", None),
    "municipio": (r"nivel de Municipio\b", "clase"),
}
# The municipality-level file must not match the 'municipio clase' shapefile
SHAPEFILE_PATTERNS = {
    "manzana": (["manzana"], []),
    "municipio": (["mpio", "municipio"], ["clase"]),
}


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
    for key in ("extent", "sources", "demand"):
        if not isinstance(cfg, dict) or key not in cfg:
            die(f"{path} is missing required key '{key}' (needed by the demand build).")
    res = cfg["sources"].get("residents")
    if not isinstance(res, dict) or "dir" not in res or "fields" not in res:
        die(f"{path} needs sources.residents.dir and sources.residents.fields (SUB-13).")
    dem = cfg["demand"]
    for key in ("min_manzana_persons", "snap_points_to", "out_dir"):
        if key not in dem:
            die(f"{path} is missing demand.{key} (SUB-13).")
    return cfg


def geo_libs():
    try:
        import geopandas as gpd
        import numpy as np
        import pandas as pd
        import shapely
        return gpd, np, pd, shapely
    except ImportError as e:
        die(f"Missing Python library: {e}\n"
            "    The demand build runs inside the depot conda env:\n"
            "    conda run --no-capture-output -n depot "
            "python tools/adapters/colombia/dane_cnpv.py build")


def sha256_of(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def find_geoportal_asset(page_url, row_match, what):
    """Pin the direct download URL for one row of the DANE geoportal page.
    row_match is (keep_pattern, exclude_pattern). Dies with the candidates
    it found if the page structure changed, so a human can pick the right
    file instead of the script guessing."""
    row_text, exclude = row_match
    try:
        import httpx
    except ImportError:
        die("httpx is not installed (depot env has it).")
    r = httpx.get(page_url, follow_redirects=True, timeout=60,
                  headers={"User-Agent": UA})
    r.raise_for_status()
    hits = []
    for row in r.text.split("<tr"):
        link = re.search(r'href="([^"]+)"', row)
        if not link:
            continue
        text = " ".join(re.sub(r"<[^>]+>", " ", row).split())
        if re.search(row_text, text, re.IGNORECASE):
            if exclude and re.search(exclude, text, re.IGNORECASE):
                continue
            hits.append((link.group(1), text[:140]))
    hits = [h for h in hits if not h[0].lower().endswith(".pdf")]
    if len(hits) != 1:
        die(f"Could not pin the download URL for the {what} shapefile.\n"
            f"    Found {len(hits)} candidate links on {page_url}:\n    "
            + ("\n    ".join(f"{u}  ({t})" for u, t in hits) or "(none)"))
    return urljoin(str(r.url), hits[0][0])


def fetch_to(url, dest):
    """Streamed download with resume-skipping (caller checks existence) and
    a sha256 of the bytes actually written."""
    import httpx
    tmp = dest.with_suffix(dest.suffix + ".part")
    h = hashlib.sha256()
    print(f"Downloading {url}\n    -> {dest}")
    with httpx.stream("GET", url, follow_redirects=True, timeout=900.0,
                      headers={"User-Agent": UA}) as r:
        r.raise_for_status()
        total = int(r.headers.get("content-length") or 0)
        done, last = 0, -1
        with open(tmp, "wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
                h.update(chunk)
                done += len(chunk)
                if total:
                    pct = 100 * done // total
                    if pct != last and pct % 5 == 0:
                        print(f"    {pct:3d}%  {done / 1e6:.0f} / {total / 1e6:.0f} MB",
                              flush=True)
                        last = pct
    tmp.rename(dest)
    return h.hexdigest()


def unzip_into(zpath, dest_dir):
    out = dest_dir / zpath.stem
    out.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zpath) as z:
        z.extractall(out)
    return out


def stage_download(cfg):
    res = cfg["sources"]["residents"]
    data_dir = (REPO / res["dir"]).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    pinned = res.get("files") or {}
    results = {}
    for key, row_text in GEOPORTAL_ROWS.items():
        if pinned.get(key):
            url = pinned[key]
            print(f"{key}: using the pinned URL from city.yml "
                  f"(page scrape skipped)")
        else:
            url = find_geoportal_asset(res["url"], row_text, key)
        name = url.split("?")[0].split("/")[-1]
        if not name.lower().endswith(".zip"):
            name = key + ".zip"
        dest = data_dir / name
        if dest.exists() and dest.stat().st_size > 0:
            print(f"Already downloaded: {dest}")
            sha = sha256_of(dest)
        else:
            sha = fetch_to(url, dest)
        out_dir = unzip_into(dest, data_dir)
        results[key] = (url, dest.name, sha, str(out_dir.relative_to(REPO)))
        print(f"    sha256 {sha}\n")
    print("Downloaded (record these in the data manifest, SUB-29):")
    for key, (url, fname, sha, out) in results.items():
        print(f"    {key}: {url}\n        file {fname}  sha256 {sha}\n        unzipped to {out}")


def find_shapefile(data_dir, key):
    patterns, excludes = SHAPEFILE_PATTERNS[key]
    found = []
    for p in sorted(data_dir.rglob("*.shp")):
        low = p.name.lower()
        if any(x in low for x in excludes):
            continue
        if any(x in low for x in patterns):
            found.append(p)
    if len(found) == 1:
        return found[0]
    present = sorted(str(p.relative_to(REPO)) for p in data_dir.rglob("*.shp"))
    if not found:
        die(f"No .shp for '{key}' under {data_dir}.\n"
            "    Run the download stage first.\n"
            "    .shp files present:\n    " + ("\n    ".join(present) or "(none)"))
    die(f"Multiple .shp files could be the '{key}' level:\n    "
        + "\n    ".join(str(f) for f in found)
        + "\n    Move or rename all but the right one and re-run.")


def resolve_column(columns, candidates, what, required=True):
    lower = {c.lower(): c for c in columns}
    for cand in candidates:
        got = lower.get(cand.lower())
        if got is not None:
            return got
    if not required:
        return None
    die(f"Could not find the {what} column.\n"
        f"    Tried: {', '.join(candidates)}\n"
        f"    Available: {', '.join(map(str, columns))}\n"
        "    DANE may have renamed fields; check the instructivo linked in city.yml.")


def read_level(data_dir, key, bbox, shapely):
    import geopandas as gpd
    path = find_shapefile(data_dir, key)
    print(f"Reading {path.relative_to(REPO)} (bbox prefilter: {bbox}) ...")
    gdf = gpd.read_file(path, bbox=tuple(bbox))
    if gdf.empty:
        die(f"No {key} features inside the bbox: {path}")
    box = shapely.geometry.box(*bbox)
    gdf = gdf[gdf.geometry.intersects(box)].reset_index(drop=True)
    gdf = gdf[gdf.geometry.notna() & (~gdf.geometry.is_empty)].reset_index(drop=True)
    if gdf.crs is not None and gdf.crs.is_projected:
        print("    input is projected; reprojecting to EPSG:4326 ...")
        gdf = gdf.to_crs(4326)
    print(f"    {len(gdf)} {key} features intersect the bbox")
    return gdf


def repair_dbf_text(value):
    """Undo cp1252 mojibake in DANE DBF municipio names.

    GDAL decodes some MGN2018 DBFs as latin-1/cp1252 even though the text
    is UTF-8, so accented names arrive double-encoded (accented letters
    turn into stray A-tilde sequences). Encoding back to cp1252 and
    decoding as UTF-8 restores them; text that does not survive the
    round trip is already fine and passes through."""
    if not isinstance(value, str):
        return value
    for enc in ("cp1252", "latin-1"):
        try:
            return value.encode(enc).decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
    return value


def mpio_names_from_municipio(data_dir, cfg, shapely, mpio_v):
    """Backfill municipio names by code from the municipio shapefile.

    The manzana level of MGN2018 integrado carries no municipio name
    column, so report names come from the 'nivel de Municipio' file
    (MPIO_CDPMP -> MPIO_CNMBR). Returns '' per manzana when that file or
    its name column is unavailable; codes still identify every row."""
    import numpy as np
    try:
        muni = read_level(data_dir, "municipio", cfg["extent"]["bbox"], shapely)
    except SystemExit:
        return np.full(len(mpio_v), "", dtype=object)
    col_n = resolve_column(muni.columns, ["MPIO_CNMBR", "MPIO_NOMBRE",
                                          "MPIO_NAME", "NOMBRE"],
                           "municipality name", required=False)
    col_c = resolve_column(muni.columns, ["MPIO_CDPMP", "MPIO_CCDGO"],
                           "municipality code", required=False)
    if col_n is None or col_c is None:
        return np.full(len(mpio_v), "", dtype=object)
    names = {}
    for _, row in muni.iterrows():
        names[str(row[col_c]).strip()] = repair_dbf_text(str(row[col_n]).strip())
    return np.array([names.get(str(c).strip(), "") for c in mpio_v],
                     dtype=object)


def stage_build(cfg):
    gpd, np, pd, shapely = geo_libs()

    bbox = cfg["extent"]["bbox"]
    res = cfg["sources"]["residents"]
    dem = cfg["demand"]
    fields = res["fields"]
    data_dir = (REPO / res["dir"]).resolve()
    out_dir = (REPO / dem["out_dir"]).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    manz = read_level(data_dir, "manzana", bbox, shapely)

    col_persons = resolve_column(
        manz.columns, [fields.get("persons", "TPERSON_S"), "PERSONAS_S",
                       "STPERSON_S"],
        "persons in private households")
    col_lea = resolve_column(
        manz.columns, [fields.get("persons_lea", "TPERSON_L"), "PERSONAS_L",
                       "STPERSON_L"],
        "persons in LEA")
    col_leau = resolve_column(
        manz.columns, [fields.get("lea_units", "TP9_4_USO"), "STP9_4_USO"],
        "LEA dwelling units")
    col_mpio = resolve_column(manz.columns, ["MPIO_CDPMP", "MPIO_CCDGO"],
                              "municipality code")
    col_mpionm = resolve_column(manz.columns, ["MPIO_CNMBR", "MPIO_NOMBRE",
                                              "MPIO_NAME"],
                                "municipality name", required=False)

    persons = pd.to_numeric(manz[col_persons], errors="coerce")
    persons_lea = pd.to_numeric(manz[col_lea], errors="coerce").fillna(0)
    lea_units = pd.to_numeric(manz[col_leau], errors="coerce").fillna(0)
    suppressed = persons.isna().to_numpy()
    min_p = int(dem["min_manzana_persons"])
    keep = (~suppressed) & (persons.to_numpy() >= min_p)
    non_commuting = ((lea_units.to_numpy() > 0) | (persons_lea.to_numpy() > 0))
    pure_lea = non_commuting & (suppressed | (persons.to_numpy() <= 0))

    code_cols = sorted(
        c for c in manz.columns
        if str(c).endswith(("_CCDGO", "_CCNCT", "_CDPMP"))
    )
    codes = manz[code_cols].astype(str).to_numpy()

    def stable_ids():
        seen = {}
        out = []
        for i in range(len(manz)):
            key = "-".join(codes[i])
            pid = "RES-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
            if pid in seen:
                die("Manzana code collision between rows "
                    f"{seen[pid]} and {i}: '{key}'.\n"
                    "    Point ids must be stable and unique; extend the "
                    "code columns before continuing.")
            seen[pid] = i
            out.append(pid)
        return out

    print("Assigning stable point ids ...")
    ids = stable_ids()

    print(f"Loading building footprints from {dem['snap_points_to']} ...")
    bld = gpd.read_file(REPO / dem["snap_points_to"])
    n_bld = len(bld)
    cent = bld.geometry.representative_point()
    lons = cent.x.to_numpy()
    lats = cent.y.to_numpy()
    areas = bld.geometry.area.to_numpy()
    del bld, cent
    gc.collect()
    print(f"    {n_bld} buildings loaded")

    print("Snapping manzana points onto building footprints ...")
    geoms = manz.geometry.to_numpy()
    tree = shapely.STRtree(shapely.points(lons, lats))
    inp, res_idx = tree.query(geoms)
    pt_lons, pt_lats = lons[res_idx], lats[res_idx]
    inside = shapely.contains(geoms[inp], shapely.points(pt_lons, pt_lats))
    pairs = pd.DataFrame({
        "g": inp[inside],
        "w": areas[res_idx[inside]],
        "lon": pt_lons[inside],
        "lat": pt_lats[inside],
    })
    del tree, inp, res_idx, pt_lons, pt_lats, inside
    gc.collect()
    pairs["wx"] = pairs["lon"] * pairs["w"]
    pairs["wy"] = pairs["lat"] * pairs["w"]
    gsum = pairs.groupby("g").sum(numeric_only=True)
    snap_lon = np.full(len(manz), np.nan)
    snap_lat = np.full(len(manz), np.nan)
    gs = gsum.index.to_numpy()
    snap_lon[gs] = (gsum["wx"] / gsum["w"]).to_numpy()
    snap_lat[gs] = (gsum["wy"] / gsum["w"]).to_numpy()
    del pairs, gsum, gs
    gc.collect()

    fallback = manz.geometry.representative_point().to_numpy()
    persons_v = persons.to_numpy()
    lea_v = persons_lea.to_numpy()
    leau_v = lea_units.to_numpy()
    mpio_v = manz[col_mpio].astype(str).to_numpy()
    mpionm_v = (manz[col_mpionm].astype(str).to_numpy()
                if col_mpionm else np.full(len(manz), ""))
    if not col_mpionm:
        print("Manzana level has no municipio name column; "
              "backfilling names by code from the municipio shapefile ...")
        mpionm_v = mpio_names_from_municipio(data_dir, cfg, shapely, mpio_v)

    points, sidecar = [], []
    n_snap = 0
    for i in np.flatnonzero(keep):
        if np.isnan(snap_lon[i]):
            lon, lat, snapped = fallback[i].x, fallback[i].y, False
        else:
            lon, lat, snapped = snap_lon[i], snap_lat[i], True
            n_snap += 1
        pid = ids[i]
        points.append(common.point(pid, lon, lat, residents=persons_v[i]))
        sidecar.append({
            "pointId": pid,
            "codes": {c: codes[i][j] for j, c in enumerate(code_cols)},
            "persons": int(persons_v[i]),
            "personsLea": int(lea_v[i]),
            "leaUnits": int(leau_v[i]),
            "nonCommuting": bool(non_commuting[i]),
            "snapped": snapped,
        })
    common.validate_points(points)

    payload = {
        "schema": "residents-v1",
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "adapter": "colombia/dane_cnpv.py",
        "card": "SUB-13",
        "source": {"dataset": res.get("dataset"), "shapefile": str(find_shapefile(data_dir, "manzana").relative_to(REPO))},
        "bbox": bbox,
        "points": points,
        "pops": [],
        "manzanas": sidecar,
    }
    out_json = out_dir / "residents_points.json"
    common.save_intermediate(out_json, payload)

    report = build_report(cfg, manz, mpio_v, mpionm_v, persons_v, lea_v,
                          leau_v, suppressed, keep, pure_lea, non_commuting,
                          n_snap, n_bld, min_p, data_dir, shapely)
    (out_dir / "residents_report.txt").write_text(report, encoding="utf-8")
    print("\n" + report)
    print(f"\nWrote {out_json.relative_to(REPO)} "
          f"({out_json.stat().st_size / 1e6:.1f} MB) and residents_report.txt")


def build_report(cfg, manz, mpio_v, mpionm_v, persons_v, lea_v, leau_v,
                 suppressed, keep, pure_lea, non_commuting, n_snap, n_bld,
                 min_p, data_dir, shapely):
    """Control totals, special tracts, placement and reconciliation."""
    import pandas as pd

    lines = []
    lines.append("=== DANE CNPV 2018 residents build report (SUB-13) ===")
    lines.append("generated: "
                 + datetime.now(timezone.utc).isoformat(timespec="seconds"))
    lines.append(f"bbox: {cfg['extent']['bbox']}")
    lines.append("")

    lines.append(f"manzanas intersecting bbox: {len(manz)}")
    lines.append(f"points kept (min_manzana_persons={min_p}): {int(keep.sum())}")
    lines.append(f"residents (persons in private households): {int(persons_v[keep].sum()):,}")
    lines.append(f"manzanas suppressed by anonymisation (null counts): "
                 f"{int(suppressed.sum())} (persons unknown, excluded, see reconciliation)")
    lines.append(f"pure-institutional manzanas excluded (LEA only): "
                 f"{int(pure_lea.sum())} ({int(lea_v[pure_lea].sum()):,} persons in LEA)")
    mixed = keep & non_commuting
    lines.append(f"mixed manzanas flagged nonCommuting (normal + LEA): "
                 f"{int(mixed.sum())} ({int(lea_v[mixed].sum()):,} LEA persons stay out of the commuting pool)")
    lines.append(f"placement: snapped to buildings {n_snap}, "
                 f"polygon fallback {int(keep.sum()) - n_snap} (from {n_bld:,} buildings)")
    lines.append("")

    lines.append("per municipality (bbox-clipped):")
    lines.append(f"  {'code':<7} {'name':<28} {'manzanas':>8} {'persons':>12} "
                 f"{'suppressed':>10} {'LEA pers.':>10}")
    frame = pd.DataFrame({
        "code": mpio_v, "name": mpionm_v, "persons": persons_v,
        "supp": suppressed, "lea": lea_v,
    })
    frame["persons"] = frame["persons"].fillna(0)
    for (code, name), g in frame.groupby(["code", "name"], sort=True):
        lines.append(f"  {code:<7} {name[:28]:<28} {len(g):>8} "
                     f"{int(g['persons'].sum()):>12,} "
                     f"{int(g['supp'].sum()):>10} {int(g['lea'].sum()):>10,}")
    lines.append("")

    lines.append("top 10 LEA tracts by persons (sanity check: the big prisons")
    lines.append("and hospital institutions should be visible here):")
    order = sorted(range(len(lea_v)), key=lambda i: -lea_v[i])[:10]
    n_lea_rows = 0
    for i in order:
        if lea_v[i] <= 0:
            break
        n_lea_rows += 1
        lines.append(f"  {mpionm_v[i]:<24} persons in LEA {int(lea_v[i]):>7,}   "
                     f"LEA units {int(leau_v[i]):>4}   manzanas kept: {bool(keep[i])}")
    if n_lea_rows == 0:
        lines.append("  (none: this release of the manzana level zeroes LEA")
        lines.append("   persons and LEA dwelling units, so institutional sites")
        lines.append("   surface as zero-person manzanas, already excluded by")
        lines.append("   min_manzana_persons)")
    lines.append("")

    lines.append("reconciliation against municipio control totals")
    lines.append("  (delta = rural/dispersed persons + suppressed manzanas + LEA-only")
    lines.append("   manzanas + bbox clipping; all are out of M2 v1 scope):")
    try:
        muni = read_level(data_dir, "municipio", cfg["extent"]["bbox"], shapely)
    except SystemExit:
        muni = None
    if muni is None:
        lines.append("  municipio shapefile not found; skipped (run download first)")
    else:
        col_m = resolve_column(muni.columns, ["TP27_PERSO", "TP27_PERS",
                                              "STP27_PERS", "PERSONAS"],
                               "municipality total persons", required=False)
        col_mc = resolve_column(muni.columns, ["MPIO_CDPMP", "MPIO_CCDGO"],
                                "municipality code", required=False)
        if col_m is None or col_mc is None:
            lines.append("  could not resolve count columns; skipped")
        else:
            totals = {}
            for _, row in muni.iterrows():
                totals[str(row[col_mc])] = pd.to_numeric(row[col_m], errors="coerce")
            lines.append(f"  {'code':<7} {'name':<28} {'manzana sum':>12} "
                         f"{'municipio total':>16} {'delta':>12}")
            for (code, name), g in frame.groupby(["code", "name"], sort=True):
                total = totals.get(code)
                msum = int(g["persons"].sum())
                if total is None or pd.isna(total):
                    lines.append(f"  {code:<7} {name[:28]:<28} {msum:>12,} "
                                 f"{'n/a':>16} {'n/a':>12}")
                else:
                    lines.append(f"  {code:<7} {name[:28]:<28} {msum:>12,} "
                                 f"{int(total):>16,} {int(total) - msum:>12,}")
    lines.append("")
    lines.append("end of report")
    return "\n".join(lines)


def stage_report(cfg):
    dem = cfg["demand"]
    path = REPO / dem["out_dir"] / "residents_report.txt"
    if not path.exists():
        die(f"No report at {path}; run the build stage first.")
    print(path.read_text(encoding="utf-8"))


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=["download", "build", "report"])
    ap.add_argument("--city", default=str(DEFAULT_CITY_YML),
                    help="path to the city.yml (default: %(default)s)")
    args = ap.parse_args()
    cfg = load_city_cfg(Path(args.city))
    {"download": stage_download, "build": stage_build,
     "report": stage_report}[args.stage](cfg)


if __name__ == "__main__":
    main()
