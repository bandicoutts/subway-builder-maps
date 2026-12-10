#!/usr/bin/env python3
"""
Self-test for the SUB-37 render harness (tools/render/).

Builds a tiny synthetic map pack (config.json, TST.pmtiles with real MVT
geometry, roads/runways geojson) and exercises the harness the way a real
run would:

    1. serve_pack.py serves the fixture on 127.0.0.1; tiles, roads and
       the decoded label points are fetched and checked against the
       fixture's ground truth
    2. tools/checks/render_stats.py runs on the fixture and its LOD
       checks are asserted (buildings thin z14 -> z12, labels present)
    3. if node + tools/render/node_modules are installed, render_shots.mjs
       renders the fixture shot list headlessly (--ref none; no network
       needed) and the PNGs + report.json are checked

Stdlib only. Run from the repo root:

    python tools/render/test_fixture.py            # parts 1-2 (+3 if installed)
    python tools/render/test_fixture.py --keep    # keep the tmp dir, print it

Exit 0 when everything that ran passed; part 3 reports SKIP when the
node_modules are absent (it needs `npm install` first, so it runs on the
build machine, not in CI without a browser).
"""

import argparse
import gzip
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from tools.checks import streams  # noqa: E402

PASS = 0
FAIL = 0
SKIPPED = 0


def check(ok, label):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ok    {label}")
    else:
        FAIL += 1
        print(f"  FAIL  {label}")


def skip(label):
    global SKIPPED
    SKIPPED += 1
    print(f"  skip  {label}")


# ---------------------------------------------------------------------------
# Minimal MVT + PMTiles writer. The protobuf framing mirrors
# tools/checks/smoke_test.py's writer (same repo, same license); the
# feature encoder adds real point/line/polygon geometry with tags, which
# the smoke tests never needed.
# ---------------------------------------------------------------------------

def _varint(value):
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _field(field, wire, payload):
    return _varint((field << 3) | wire) + payload


def _len_field(field, payload):
    return _field(field, 2, _varint(len(payload)) + payload)


def _zz(v):
    return (v << 1) ^ (v >> 31)


def _geometry_commands(kind, coords):
    """coords: [[x, y], ...] in tile units. Points: single MoveTo; lines:
    MoveTo + LineTo; polygons: MoveTo + LineTo + ClosePath on an open ring."""
    cmds = bytearray()
    if kind == "point":
        cmds += _varint((1 << 3) | 1)
        cmds += _varint(_zz(coords[0][0])) + _varint(_zz(coords[0][1]))
        return bytes(cmds)
    cmds += _varint((1 << 3) | 1)
    cmds += _varint(_zz(coords[0][0])) + _varint(_zz(coords[0][1]))
    rest = coords[1:]
    cmds += _varint((len(rest) << 3) | 2)
    cx, cy = coords[0]
    for x, y in rest:
        cmds += _varint(_zz(x - cx)) + _varint(_zz(y - cy))
        cx, cy = x, y
    if kind == "polygon":
        cmds += _varint((1 << 3) | 7)  # ClosePath
    return bytes(cmds)


def mvt_feature(kind_num, geometry, tags=()):
    body = b""
    if tags:
        payload = b"".join(_varint(v) for v in tags)
        body += _len_field(2, payload)
    body += _field(3, 0, _varint(kind_num))  # 1 point, 2 line, 3 polygon
    body += _len_field(4, geometry)
    return body  # the layer frames each feature with its own field 2


def mvt_layer(name, features, keys, values, extent=4096):
    body = _field(15, 0, _varint(2))  # version
    body += _len_field(1, name.encode("utf-8"))
    for k in keys:
        body += _len_field(3, k.encode("utf-8"))
    for v in values:
        body += _len_field(4, _len_field(1, v.encode("utf-8")))
    body += _field(5, 0, _varint(extent))
    for f in features:
        body += _len_field(2, f)
    return _len_field(3, body)  # Tile.layers = field 3


def mvt_tile(layer_blobs):
    out = b""
    for blob in layer_blobs:
        out += blob
    return out


def write_pmtiles(path, tiles, metadata):
    """Same layout smoke_test.py writes: gzip directory + gzip tiles."""
    ids = sorted((streams.zxy_to_tileid(z, x, y), (z, x, y))
                 for (z, x, y) in tiles)
    tile_data = bytearray()
    entries = []
    for tile_id, (z, x, y) in ids:
        gz = gzip.compress(tiles[(z, x, y)])
        entries.append({"tile_id": tile_id, "run_length": 1,
                        "offset": len(tile_data), "length": len(gz)})
        tile_data += gz
    root = bytearray()
    root += _varint(len(entries))
    last = 0
    for e in entries:
        root += _varint(e["tile_id"] - last)
        last = e["tile_id"]
    for e in entries:
        root += _varint(e["run_length"])
    for e in entries:
        root += _varint(e["length"])
    for i, e in enumerate(entries):
        if i > 0 and e["offset"] == entries[i - 1]["offset"] + entries[i - 1]["length"]:
            root += _varint(0)
        else:
            root += _varint(e["offset"] + 1)
    root_gz = gzip.compress(bytes(root))
    meta_gz = gzip.compress(json.dumps(metadata).encode("utf-8"))
    h = bytearray()
    h += b"PMTiles" + bytes([3])
    h += (127).to_bytes(8, "little")
    h += len(root_gz).to_bytes(8, "little")
    h += (127 + len(root_gz)).to_bytes(8, "little")
    h += len(meta_gz).to_bytes(8, "little")
    h += (127 + len(root_gz) + len(meta_gz)).to_bytes(8, "little")
    h += (0).to_bytes(8, "little")
    h += (127 + len(root_gz) + len(meta_gz)).to_bytes(8, "little")
    h += len(tile_data).to_bytes(8, "little")
    h += len(entries).to_bytes(8, "little")
    h += len(entries).to_bytes(8, "little")
    h += len(entries).to_bytes(8, "little")
    h += bytes([1, 2, 2, 1, min(z for z, _, _ in tiles),
                max(z for z, _, _ in tiles)])
    for lon, lat in ((-0.02, 4.99), (0.02, 5.01)):
        h += (round(lon * 1e7)).to_bytes(4, "little", signed=True)
        h += (round(lat * 1e7)).to_bytes(4, "little", signed=True)
    h += bytes([max(z for z, _, _ in tiles)])
    h += (0).to_bytes(4, "little", signed=True)
    h += (round(5.0 * 1e7)).to_bytes(4, "little", signed=True)
    assert len(h) == 127, len(h)
    path.write_bytes(bytes(h) + root_gz + meta_gz + bytes(tile_data))


# ---------------------------------------------------------------------------
# The fixture pack: a 3x2 block of buildings, a park, a lake, a runway,
# two roads and three labels around (0.0, 5.0), tiled at z12/z13/z14.
# ---------------------------------------------------------------------------

BBOX = [-0.02, 4.99, 0.02, 5.01]
CENTER = [0.0, 5.0]


def slippy(z, lon, lat):
    n = 1 << z
    x = int((lon + 180.0) / 360.0 * n)
    lat_r = math.radians(lat)
    y = int((1 - math.log(math.tan(lat_r) + 1 / math.cos(lat_r)) / math.pi) / 2 * n)
    return x, y


def to_tile_units(z, x, y, lon, lat):
    n = 1 << z
    lon0 = x / n * 360.0 - 180.0
    lon1 = (x + 1) / n * 360.0 - 180.0
    lat1 = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    lat0 = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 1) / n))))
    tx = (lon - lon0) / (lon1 - lon0) * 4096
    ty = (lat1 - lat) / (lat1 - lat0) * 4096
    return int(tx), int(ty)


def build_fixture(tmp, include_water=True):
    pack = tmp / "TST"
    pack.mkdir(parents=True)
    tiles = {}
    # buildings per zoom: drop-smallest thinning curve z14 -> z12
    n_buildings = {14: 12, 13: 6, 12: 3}
    for z in (12, 13, 14):
        x, y = slippy(z, CENTER[0], CENTER[1])
        layers = []
        feats = []
        keys = ["kind", "name"]
        values = ["building", "park", "lake"]
        for i in range(n_buildings[z]):
            lon = -0.004 + 0.002 * (i % 4)
            lat = 4.997 + 0.001 * (i // 4)
            tx, ty = to_tile_units(z, x, y, lon, lat)
            ring = [(tx, ty), (tx + 30, ty), (tx + 30, ty + 30),
                    (tx, ty + 30)]
            feats.append(mvt_feature(3, _geometry_commands("polygon", ring),
                                      tags=(0, 0)))
        layers.append(mvt_layer("buildings", feats, keys, values))
        tx, ty = to_tile_units(z, x, y, -0.015, 4.993)
        layers.append(mvt_layer("landuse", [
            mvt_feature(3, _geometry_commands("polygon",
                [(tx, ty), (tx + 200, ty), (tx + 200, ty + 200),
                 (tx, ty + 200)]), tags=(0, 1))], keys, values))
        if include_water:
            tx, ty = to_tile_units(z, x, y, 0.012, 5.007)
            layers.append(mvt_layer("water", [
                mvt_feature(3, _geometry_commands("polygon",
                    [(tx, ty), (tx + 250, ty), (tx + 250, ty + 150),
                     (tx, ty + 150)]), tags=(0, 2))], keys, values))
        tx, ty = to_tile_units(z, x, y, *CENTER)
        layers.append(mvt_layer("city_labels", [
            mvt_feature(1, _geometry_commands("point", [(tx, ty)]),
                        tags=(1, 3))], keys,
            values + ["Testville"]))
        tx, ty = to_tile_units(z, x, y, 0.006, 4.995)
        layers.append(mvt_layer("suburb_labels", [
            mvt_feature(1, _geometry_commands("point", [(tx, ty)]),
                        tags=(1, 3))], keys, values + ["Suburbia"]))
        tx, ty = to_tile_units(z, x, y, -0.005, 5.004)
        layers.append(mvt_layer("neighborhood_labels", [
            mvt_feature(1, _geometry_commands("point", [(tx, ty)]),
                        tags=(1, 3))], keys, values + ["Midtown"]))
        tiles[(z, x, y)] = mvt_tile(layers)
    write_pmtiles(pack / "TST.pmtiles", tiles,
                  {"name": "TST", "vector_layers": [{"id": "buildings"}]})

    roads = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"roadClass": "highway",
         "structure": "normal", "name": "Main St"},
         "geometry": {"type": "LineString",
                      "coordinates": [[-0.018, 5.002], [0.018, 5.002]]}},
        {"type": "Feature", "properties": {"roadClass": "minor",
         "structure": "normal", "name": "Side St"},
         "geometry": {"type": "LineString",
                      "coordinates": [[0.0, 4.992], [0.0, 5.008]]}},
    ]}
    (pack / "roads.geojson").write_text(json.dumps(roads))
    runway = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"roadType": "runway",
         "z_order": 0, "osm_way_id": "1", "area": 0},
         "geometry": {"type": "Polygon",
                      "coordinates": [[[-0.012, 4.9985], [0.012, 4.9985],
                                       [0.012, 4.9992], [-0.012, 4.9992],
                                       [-0.012, 4.9985]]]}}]}
    (pack / "runways_taxiways.geojson").write_text(json.dumps(runway))
    config = {"code": "TST", "name": "Testville", "country": "CO",
              "description": "harness fixture", "population": 0,
              "bbox": BBOX,
              "initialViewState": {"zoom": 13, "latitude": 5.0,
                                   "longitude": 0.0, "bearing": 0},
              "creator": "fixture", "version": "0.1.0"}
    (pack / "config.json").write_text(json.dumps(config, indent=2))

    shots = """# fixture shot list (SUB-37 self-test)
pack_ref: none
shots:
  - id: tst-overview
    center: [0.0, 5.0]
    zooms: [12]
    verifies: fixture overview, labels, LOD
  - id: tst-core
    center: [-0.002, 5.0005]
    zooms: [14, 13]
    verifies: fixture building block
"""
    (tmp / "fixture_shots.yml").write_text(shots)
    return pack


def http_get(url, timeout=10):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_server(pack, tmp):
    print("serve_pack.py against the fixture")
    proc = subprocess.Popen(
        [sys.executable, str(REPO / "tools" / "render" / "serve_pack.py"),
         "--pack-dir", str(pack)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        port = None
        lines = []
        deadline = time.time() + 20
        while time.time() < deadline and len(lines) < 3:
            line = proc.stdout.readline()
            if not line:
                break
            lines.append(line.strip())
        text = "\n".join(lines)
        m = re.search(r"LISTENING (\d+)", text)
        if m:
            port = int(m.group(1))
        if port is None:
            check(False, "server reports LISTENING (got: " + text + ")")
            return
        check(True, f"server reports LISTENING on {port}")
        check("ROADS yes" in text, "server reports ROADS yes")
        check("RUNWAYS yes" in text, "server reports RUNWAYS yes")

        status, body = http_get(f"http://127.0.0.1:{port}/page")
        check(status == 200 and b"renderShot" in body,
              "page.html served with the harness script")

        x13, y13 = slippy(13, CENTER[0], CENTER[1])
        status, body = http_get(
            f"http://127.0.0.1:{port}/tiles/13/{x13}/{y13}.mvt")
        check(status == 200, "fixture tile served")
        layers = streams.count_mvt_layers(body)
        check(layers.get("buildings") == 6 and layers.get("city_labels") == 1,
              f"tile decodes with expected layers ({layers})")
        bad = http_get(f"http://127.0.0.1:{port}/tiles/13/{x13}/7700.mvt")
        check(bad[0] == 404, "missing tile is a clean 404")

        q = (f"zoom=13&west=-0.02&south=4.99&east=0.02&north=5.01")
        status, body = http_get(f"http://127.0.0.1:{port}/labels?{q}")
        fc = json.loads(body)
        names = sorted(f["properties"]["name"] for f in fc["features"])
        tiers = {f["properties"]["name"]: f["properties"]["tier"]
                 for f in fc["features"]}
        check(status == 200 and names == ["Midtown", "Suburbia", "Testville"],
              f"labels decoded with names ({names})")
        check(tiers.get("Testville") == "city"
              and tiers.get("Suburbia") == "suburb"
              and tiers.get("Midtown") == "neighborhood",
              "labels carry their tier")
        for f in fc["features"]:
            lon, lat = f["geometry"]["coordinates"]
            if f["properties"]["name"] == "Testville":
                check(abs(lon) < 0.001 and abs(lat - 5.0) < 0.001,
                      f"Testville label round-trips to lnglat ({lon:.6f}, {lat:.6f})")

        status, body = http_get(f"http://127.0.0.1:{port}/roads.geojson")
        check(status == 200 and b"Main St" in body, "roads.geojson served")
        status, body = http_get(f"http://127.0.0.1:{port}/runways_taxiways.geojson")
        check(status == 200 and b"runway" in body, "runways geojson served")
    finally:
        proc.terminate()


def test_render_stats(pack):
    print("render_stats.py against the fixture")
    proc = subprocess.run(
        [sys.executable, str(REPO / "tools" / "render" / ".." / "checks"
                             / "render_stats.py"), "--dir", str(pack)],
        capture_output=True, text=True)
    out = proc.stdout + proc.stderr
    check(proc.returncode == 0,
          "render_stats exits 0 on the fixture" +
          ("" if proc.returncode == 0 else "\n" + out))
    check("buildings LOD curve" in out and "z12:3 z13:6 z14:12" in out,
          "LOD curve reported (z12:3 z13:6 z14:12)")
    check("all three present" in out, "label tiers present")


def test_render_stats_anomaly(tmp):
    print("render_stats.py against a broken fixture (no water layer)")
    broken = build_fixture(tmp / "broken", include_water=False)
    proc = subprocess.run(
        [sys.executable, str(REPO / "tools" / "checks" / "render_stats.py"),
         "--dir", str(broken)],
        capture_output=True, text=True)
    out = proc.stdout + proc.stderr
    check(proc.returncode == 1, "render_stats exits 1 on the broken fixture")
    check("core layer water" in out, "missing water layer is reported")


def test_render_shots(pack, tmp, keep):
    print("render_shots.mjs against the fixture (needs npm install first)")
    node = shutil.which("node")
    nm = REPO / "tools" / "render" / "node_modules"
    if not node or not (nm / "puppeteer").exists():
        skip("render_shots.mjs (node + npm install required; "
             "runs on the build machine)")
        return
    out = tmp / "shots"
    proc = subprocess.run(
        [node, str(REPO / "tools" / "render" / "render_shots.mjs"),
         "--pack-dir", str(pack), "--shots", str(tmp / "fixture_shots.yml"),
         "--out", str(out)],
        capture_output=True, text=True, timeout=300)
    ok = proc.returncode == 0
    check(ok, "render_shots exits 0" +
          ("" if ok else "\n" + proc.stdout[-2000:] + proc.stderr[-2000:]))
    expected = ["tst-overview_z12.png", "tst-overview_z12_pack.png",
                "tst-core_z14.png", "tst-core_z14_pack.png",
                "tst-core_z13.png", "report.json"]
    for name in expected:
        p = out / name
        check(p.exists() and p.stat().st_size > 1000,
              f"{name} written" + ("" if p.exists() else ""))
    if keep and out.exists():
        print(f"    shots in {out}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true",
                    help="keep the tmp fixture dir and print its path")
    args = ap.parse_args()
    tmp = Path(tempfile.mkdtemp(prefix="sub37_"))
    try:
        pack = build_fixture(tmp)
        test_server(pack, tmp)
        test_render_stats(pack)
        test_render_stats_anomaly(tmp)
        test_render_shots(pack, tmp, args.keep)
    finally:
        if args.keep:
            print(f"\nfixture kept at {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{PASS} passed, {FAIL} failed, {SKIPPED} skipped")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
