#!/usr/bin/env python3
"""
Self-tests for the SUB-18 pack checks (tools/checks/). Stdlib only: run
from the repo root on any machine with Python 3.10+.

    python tools/checks/smoke_test.py

Covers:
    1.  streaming JSON array scanner: compact/indented documents, escaped
        quotes, braces and brackets inside strings, unicode, array
        elements (objects AND arrays), chunked refills (forced with a tiny
        chunk size), 50k elements
    2.  buildings index header + cells streaming
    3.  Hilbert tile ids: the PMTiles spec worked examples, plus
        encode/decode round-trips
    4.  PMTiles v3: a tiny archive written by the test itself (gzip
        directories, gzip MVT tiles), read back through the production
        reader; header fields, directory self-validation, metadata,
        per-tile per-layer feature counts
    5.  MVT framing: hand-built protobuf, multi-byte varints
    6.  pack_lint: a clean staged pack passes; every seeded defect fails
        exactly the check that should catch it; zip mode rejects a
        wrapping folder and validates a good zip
    7.  grid_stats: shoelace area and equirectangular length against
        independently computed values; grid binning; an end-to-end run on
        a tiny synthetic city (cleaned buildings + index + pmtiles +
        roads) through the real main()
"""

import gzip
import io
import json
import math
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from tools.checks import grid_stats, pack_lint, streams

_real_load_city_cfg = grid_stats.load_city_cfg
GRID_STATS_CFG_STUB = None


def _stub_city_cfg(_path):
    """Stands in for grid_stats.load_city_cfg when PyYAML is unavailable
    (CI sandbox); the real loader runs wherever the depot env provides
    yaml, e.g. on the build machine."""
    return GRID_STATS_CFG_STUB

PASS = 0
FAIL = 0


def check(ok, label):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ok    {label}")
    else:
        FAIL += 1
        print(f"  FAIL  {label}")


def expect_raises(fn, label):
    global PASS, FAIL
    try:
        fn()
    except Exception:
        PASS += 1
        print(f"  ok    {label}")
        return
    FAIL += 1
    print(f"  FAIL  {label} (no exception raised)")


def write_json(path, obj, indent=None):
    path.write_text(json.dumps(obj, indent=indent), encoding="utf-8")


def test_json_stream(tmp):
    print("streaming JSON array scanner")
    doc = {
        "type": "FeatureCollection",
        "features": [
            {"id": 1, "name": "with \"escaped quote\" and {brace} and [bracket]",
             "geo": {"type": "Polygon", "coordinates": [[[1.0, 2.0], [1.5, 2.5], [1.0, 2.5], [1.0, 2.0]]]}},
            {"id": 2, "name": "unicode ñ árbol ünïcode"},
            {"id": 3, "empty_obj": {}, "nested": {"deeper": {"deepest": [{"a": 1}]}}},
        ],
    }
    for label, indent, chunk in (("compact", None, 1 << 20),
                                ("indented", 2, 1 << 20),
                                ("tiny chunks", 2, 7)):
        p = tmp / f"fc_{label.replace(' ', '_')}.json"
        write_json(p, doc, indent=indent)
        out = list(streams.iter_json_array(p, "features", chunk_size=chunk))
        check(len(out) == 3 and [f["id"] for f in out] == [1, 2, 3],
              f"features stream with {label}")
        check(out[0]["name"] == 'with "escaped quote" and {brace} and [bracket]',
              f"escaped quote/brace/bracket string intact with {label}")

    arrays = {"cells": [[0, 0, 1, 2], [0, 1, 3], [1, 2, 4, 5, 6, 7, 8]],
              "trailing": {"after": "the array comes more text"}}
    p = tmp / "cells.json"
    p.write_text(json.dumps(arrays), encoding="utf-8")
    out = list(streams.iter_json_array(p, "cells", chunk_size=11))
    check(out == arrays["cells"], "array elements (lists) stream correctly")

    big = {"features": [{"id": i, "p": {"v": i * 2}} for i in range(50000)]}
    p = tmp / "big.json"
    write_json(p, big)
    out = list(streams.iter_json_array(p, "features", chunk_size=4096))
    check(len(out) == 50000 and out[-1]["p"]["v"] == 99998,
          "50k elements with 4 KB chunks")

    p = tmp / "broken.json"
    p.write_text('{"features": [{"id": 1},', encoding="utf-8")
    expect_raises(lambda: list(streams.iter_json_array(p, "features")),
                  "unterminated array raises")
    p.write_text('{"other": 1}', encoding="utf-8")
    expect_raises(lambda: list(streams.iter_json_array(p, "features")),
                  "missing key raises")


def test_index_stream(tmp):
    print("buildings index streaming")
    index = {
        "cs": 0.0009,
        "bbox": [-74.2, 4.4, -74.0, 4.6],
        "grid": [11, 21],
        "cells": [[0, 0, 0, 1], [1, 2, 2, 3, 4], [9, 19, 5]],
        "buildings": [{"b": [0, 0, 1, 1], "f": 10, "p": [[[0, 0], [1, 1], [0, 1], [0, 0]]]}
                      for _ in range(6)],
        "stats": {"count": 6, "maxDepth": 10},
    }
    p = tmp / "buildings_index.json"
    p.write_text(json.dumps(index, separators=(",", ":")), encoding="utf-8")
    header = streams.read_index_header(p)
    check(header["cs"] == 0.0009 and header["bbox"] == [-74.2, 4.4, -74.0, 4.6],
          "index header cs/bbox")
    check(header["grid"] == [11, 21] and header["stats"]["count"] == 6,
          "index header grid/stats from the file tail")
    cells = list(streams.iter_index_cells(p))
    check(cells == [(0, 0, 2, 1), (1, 2, 3, 4), (9, 19, 1, 5)],
          "index cells stream as (gx, gy, n, max_idx)")


def test_hilbert():
    print("hilbert tile ids (spec worked examples)")
    for tile_id, z, x, y in ((0, 0, 0, 0), (1, 1, 0, 0), (2, 1, 0, 1),
                             (3, 1, 1, 1), (4, 1, 1, 0), (19078479, 12, 3423, 1763)):
        got = streams.tileid_to_zxy(tile_id)
        check(got == (z, x, y), f"tileid_to_zxy({tile_id}) == {(z, x, y)}")
    for z in (1, 2, 5, 12):
        for x in range(0, min(6, 1 << z), 3):
            for y in range(0, min(6, 1 << z), 2):
                tid = streams.zxy_to_tileid(z, x, y)
                check(streams.tileid_to_zxy(tid) == (z, x, y),
                      f"round-trip z{z} x{x} y{y} (id {tid})")


def _varint_bytes(value):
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
    return _varint_bytes((field << 3) | wire) + payload


def _len_field(field, payload):
    return _field(field, 2, _varint_bytes(len(payload)) + payload)


def mvt_bytes(layers):
    """layers: {name: n_features} -> valid MVT tile bytes."""
    out = b""
    for name, n in layers.items():
        body = _field(15, 0, _varint_bytes(2))
        body += _len_field(1, name.encode("utf-8"))
        body += _field(5, 0, _varint_bytes(4096))
        for i in range(n):
            body += _len_field(2, bytes([65, i % 251, 7, 8, 9]))
        out += _len_field(3, body)
    return out


def write_pmtiles(path, tiles, metadata, min_zoom=None, max_zoom=None, bbox=None):
    """tiles: {(z, x, y): mvt_bytes} -> a small but valid PMTiles v3
    archive with gzip internal + tile compression, the same layout depot's
    `pmtiles convert` writes."""
    ids = sorted((streams.zxy_to_tileid(z, x, y), (z, x, y)) for (z, x, y) in tiles)
    tile_data = bytearray()
    entries = []
    for tile_id, (z, x, y) in ids:
        blob = tiles[(z, x, y)]
        gz = gzip.compress(blob)
        entries.append({"tile_id": tile_id, "run_length": 1,
                        "offset": len(tile_data), "length": len(gz)})
        tile_data += gz
    root = bytearray()
    root += _varint_bytes(len(entries))
    last = 0
    for e in entries:
        root += _varint_bytes(e["tile_id"] - last)
        last = e["tile_id"]
    for e in entries:
        root += _varint_bytes(e["run_length"])
    for e in entries:
        root += _varint_bytes(e["length"])
    for i, e in enumerate(entries):
        if i > 0 and e["offset"] == entries[i - 1]["offset"] + entries[i - 1]["length"]:
            root += _varint_bytes(0)
        else:
            root += _varint_bytes(e["offset"] + 1)
    root_gz = gzip.compress(bytes(root))
    meta_gz = gzip.compress(json.dumps(metadata).encode("utf-8"))

    zs = [t[1][0] for t in ids] or [0]
    if min_zoom is None:
        min_zoom = min(zs)
    if max_zoom is None:
        max_zoom = max(zs)
    bb = bbox or (-74.2, 4.4, -74.0, 4.6)

    def pos_bytes(lon, lat):
        return (round(lon * 1e7).to_bytes(4, "little", signed=True)
                + round(lat * 1e7).to_bytes(4, "little", signed=True))

    h = bytearray()
    h += b"PMTiles"
    h += bytes([3])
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
    h += bytes([1, 2, 2, 1, min_zoom, max_zoom])
    h += pos_bytes(bb[0], bb[1])
    h += pos_bytes(bb[2], bb[3])
    h += bytes([max_zoom])
    h += pos_bytes((bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2)
    assert len(h) == 127, len(h)
    path.write_bytes(bytes(h) + root_gz + meta_gz + bytes(tile_data))


def test_pmtiles(tmp):
    print("pmtiles v3 reader")
    tiles = {
        (10, 380, 610): mvt_bytes({"buildings": 3, "roads": 2}),
        (10, 381, 610): mvt_bytes({"buildings": 5}),
        (12, 1523, 2441): mvt_bytes({"buildings": 1200}),
    }
    meta = {"name": "test", "vector_layers": [{"id": "buildings"}, {"id": "roads"}]}
    p = tmp / "TEST.pmtiles"
    write_pmtiles(p, tiles, meta)
    header = streams.pmtiles_header(p)
    check(header.min_zoom == 10 and header.max_zoom == 12,
          "min/max zoom from header")
    check(header.tile_type == 1 and header.internal_compression == 2
          and header.tile_compression == 2, "tile type + gzip compressions")
    check(header.bbox == (-74.2, 4.4, -74.0, 4.6), "header bbox positions")
    check(header.clustered == 1, "clustered flag")
    entries = streams.pmtiles_entries(p, header)
    check(len(entries) == 3, "directory entries count")
    check(sum(e["run_length"] for e in entries) == header.addressed_tiles,
          "directory self-validates against addressed tiles")
    check(streams.pmtiles_metadata(p, header)["vector_layers"][0]["id"] == "buildings",
          "metadata json (gzip) reads back")
    seen = {}
    for z, x, y, layers in streams.iter_tiles(p, header, entries):
        seen[(z, x, y)] = layers
    check(seen[(10, 380, 610)] == {"buildings": 3, "roads": 2},
          "per-layer feature counts tile 1")
    check(seen[(10, 381, 610)] == {"buildings": 5}, "per-layer feature counts tile 2")
    check(seen[(12, 1523, 2441)] == {"buildings": 1200},
          "multi-byte varints in feature payloads")

    check(count_ok(streams.count_mvt_layers(mvt_bytes({"a": 300, "b": 16384}))),
          "mvt counter with many features")


def count_ok(layers):
    return layers == {"a": 300, "b": 16384}


def slippy_tile(z, lon, lat):
    n = 1 << z
    x = int((lon + 180.0) / 360.0 * n)
    lat_r = math.radians(lat)
    y = int((1 - math.log(math.tan(lat_r) + 1 / math.cos(lat_r)) / math.pi) / 2 * n)
    return x, y


def tile_bounds_deg(z, x, y):
    n = 1 << z
    lon0 = x / n * 360.0 - 180.0
    lon1 = (x + 1) / n * 360.0 - 180.0
    lat1 = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    lat0 = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 1) / n))))
    return lon0, lat0, lon1, lat1


def build_fixture_city(tmp):
    """A tiny synthetic city: cleaned buildings, index, pmtiles, roads,
    runways, config, demand — enough for both pack_lint and grid_stats."""
    bbox = [-74.10, 4.60, -74.06, 4.64]
    city = tmp / "BOG"
    city.mkdir(parents=True)
    lon0, lat0 = -74.095, 4.610
    features = []
    areas = []
    for i in range(6):
        for j in range(6):
            ring = [[lon0 + i * 0.002, lat0 + j * 0.002],
                    [lon0 + i * 0.002 + 0.001, lat0 + j * 0.002],
                    [lon0 + i * 0.002 + 0.001, lat0 + j * 0.002 + 0.001],
                    [lon0 + i * 0.002, lat0 + j * 0.002 + 0.001],
                    [lon0 + i * 0.002, lat0 + j * 0.002]]
            features.append({"type": "Feature",
                             "properties": {"id": i * 6 + j, "height": 6.0},
                             "geometry": {"type": "Polygon", "coordinates": [ring]}})
    write_json(city / "buildings_cleaned.json",
               {"type": "FeatureCollection", "features": features})
    index = {
        "cs": 0.0009,
        "bbox": [lon0, lat0, lon0 + 0.013, lat0 + 0.013],
        "grid": [16, 16],
        "cells": [[gx, gy, gx * 6 + gy] for gx in range(6) for gy in range(6)],
        "buildings": [{"b": [0, 0, 1, 1], "f": 10, "p": []} for _ in range(36)],
        "stats": {"count": 36, "maxDepth": 10},
    }
    (city / "buildings_index.json").write_text(
        json.dumps(index, separators=(",", ":")), encoding="utf-8")
    (city / "buildings_index.bin").write_bytes(b"\x00" * 64)
    meta = {"vector_layers": [{"id": "buildings"}]}
    tx, ty = slippy_tile(15, (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2)
    tb = tile_bounds_deg(15, tx, ty)
    assert bbox[0] < tb[0] and tb[2] < bbox[2] and bbox[1] < tb[1] and tb[3] < bbox[3], \
        f"z15 tile {tx},{ty} {tb} is not strictly inside the fixture bbox"
    write_pmtiles(city / "BOG.pmtiles", {(15, tx, ty): mvt_bytes({"buildings": 36})},
                  meta, min_zoom=15, max_zoom=15, bbox=list(tb))
    road = {"type": "Feature",
            "properties": {},
            "geometry": {"type": "LineString",
                         "coordinates": [[-74.0990, 4.6185], [-74.0615, 4.6185]]}}
    write_json(city / "roads.geojson", {"type": "FeatureCollection", "features": [road]})
    write_json(city / "runways_taxiways.geojson",
               {"type": "FeatureCollection", "features": []})
    demand = {
        "points": [{"id": "dp_%d" % i, "location": [lon0 + 0.001 * i, lat0 + 0.01],
                    "residents": 10, "jobs": 5, "popIds": ["pop_%d" % i]}
                   for i in range(3)],
        "pops": [{"id": "pop_%d" % i, "size": 10 + i, "residenceId": "dp_%d" % i,
                  "jobId": "dp_%d" % ((i + 1) % 3), "drivingSeconds": 600,
                  "drivingDistance": 5000} for i in range(3)],
    }
    write_json(city / "demand_data.json", demand)
    config = {"code": "BOG", "name": "Bogotá", "country": "CO",
              "description": "fixture", "population": 33,
              "bbox": bbox,
              "initialViewState": {"zoom": 12, "latitude": 4.62, "longitude": -74.08},
              "creator": "fixture", "version": "0.1.0"}
    write_json(city / "config.json", config)
    return city


def test_pack_lint(tmp):
    print("pack_lint")
    city = build_fixture_city(tmp)

    class Args:
        pass

    args = Args()
    args.dir, args.zip, args.tag, args.deep = str(city), None, None, False
    lint = pack_lint.run_dir(args)
    check(lint.failures == 0, "clean staged pack passes with zero failures")

    args.deep = True
    lint = pack_lint.run_dir(args)
    check(lint.failures == 0, "clean staged pack passes --deep too")
    args.deep = False

    def broken(mutate):
        broken_city = build_fixture_city(tmp / ("broken_" + mutate.__name__))
        mutate(broken_city)
        a = Args()
        a.dir, a.zip, a.tag, a.deep = str(broken_city), None, "v0.1.0-BOG", False
        return pack_lint.run_dir(a)

    def rename_pmtiles(c):
        (c / "BOG.pmtiles").rename(c / "wrong.pmtiles")
    def bad_version(c):
        cfg = json.loads((c / "config.json").read_text())
        cfg["version"] = "9.9.9"
        write_json(c / "config.json", cfg)
    def bad_population(c):
        cfg = json.loads((c / "config.json").read_text())
        cfg["population"] = 999
        write_json(c / "config.json", cfg)
    def phantom_pop(c):
        d = json.loads((c / "demand_data.json").read_text())
        d["points"][0]["popIds"].append("pop_missing")
        write_json(c / "demand_data.json", d)
    def orphan_pop(c):
        d = json.loads((c / "demand_data.json").read_text())
        d["points"] = [p for p in d["points"] if p["id"] != "dp_0"]
        write_json(c / "demand_data.json", d)
    def drop_index_json(c):
        (c / "buildings_index.json").unlink()
    def bad_index_ref(c):
        text = (c / "buildings_index.json").read_text()
        text = text.replace('"cells":[[0,0,0]', '"cells":[[0,0,999999]')
        (c / "buildings_index.json").write_text(text, encoding="utf-8")
    def bad_pmtiles_magic(c):
        data = bytearray((c / "BOG.pmtiles").read_bytes())
        data[0] = 0x58
        (c / "BOG.pmtiles").write_bytes(bytes(data))

    for mutate in (rename_pmtiles, bad_version, bad_population, phantom_pop,
                   orphan_pop, drop_index_json, bad_index_ref, bad_pmtiles_magic):
        lint = broken(mutate)
        check(lint.failures > 0, f"seeded defect caught: {mutate.__name__}")

    args.tag = "v0.1.0-BOG"
    lint = pack_lint.run_dir(args)
    check(lint.failures == 0, "version equal to tag passes")

    good_zip = tmp / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        for p in city.iterdir():
            if p.is_file():
                zf.write(p, p.name)
    za = Args()
    za.dir, za.zip, za.tag, za.deep = None, str(good_zip), None, False
    lint = pack_lint.run_zip(za)
    check(lint.failures == 0, "clean release zip passes")

    wrapped_zip = tmp / "wrapped.zip"
    with zipfile.ZipFile(wrapped_zip, "w") as zf:
        for p in city.iterdir():
            if p.is_file():
                zf.write(p, "BOG/" + p.name)
    za.zip = str(wrapped_zip)
    lint = pack_lint.run_zip(za)
    check(lint.failures > 0, "zip with a wrapping folder fails")


def test_grid_stats_math():
    print("grid_stats math")
    lat = 4.625
    ring = [[-74.085, lat], [-74.084, lat], [-74.084, lat + 0.001],
            [-74.085, lat + 0.001], [-74.085, lat]]
    area = grid_stats.ring_area_m2(ring)
    expected = 0.001 * 111320 * math.cos(math.radians(lat)) * 0.001 * 111320
    check(abs(area - expected) < 0.01, f"shoelace area ~{expected:.1f} m2")
    length = grid_stats.line_length_m([[-74.09, lat], [-74.08, lat]])
    expected = 0.01 * 111320 * math.cos(math.radians(lat))
    check(abs(length - expected) < 0.01, f"equirectangular length ~{expected:.1f} m")
    grid = grid_stats.Grid([-74.1, 4.6, -74.06, 4.64], 0.002)
    check(grid.cell_of(-74.095, 4.605) == (2, 2), "cell binning")
    check(grid.cell_of(-180, -90) is None, "out-of-bbox bin rejected")


def test_grid_stats_end_to_end(tmp):
    print("grid_stats end-to-end")
    city = build_fixture_city(tmp / "e2e")
    yml = tmp / "city.yml"
    yml.write_text(
        "city: bogota\nname: 'Bogotá'\ncountry: CO\ncode: BOG\n"
        "extent:\n  bbox: [-74.10, 4.60, -74.06, 4.64]\n"
        f"demand:\n  out_dir: {city}\n", encoding="utf-8")
    cfg_direct = {"code": "BOG", "name": "Bogotá",
                  "extent": {"bbox": [-74.10, 4.60, -74.06, 4.64]},
                  "demand": {"out_dir": str(city)},
                  "qa": {"checks": {}}}
    try:
        import yaml  # noqa: F401
    except ImportError:
        global GRID_STATS_CFG_STUB
        GRID_STATS_CFG_STUB = cfg_direct
        grid_stats.load_city_cfg = _stub_city_cfg
    argv = sys.argv
    sys.argv = ["grid_stats.py", "--city-yml", str(yml), "--cell-deg", "0.002"]
    try:
        grid_stats.main()
        exited = None
    except SystemExit as exc:
        exited = exc.code
    finally:
        sys.argv = argv
        grid_stats.load_city_cfg = _real_load_city_cfg
    check(exited is None, f"grid_stats.main() ran to completion (exit {exited})")
    if exited is not None:
        return

    report = (city / "grid_stats_report.txt").read_text(encoding="utf-8")
    rows = (city / "grid_stats_cells.csv").read_text(encoding="utf-8").splitlines()
    header_cols = rows[0].split(",")
    check("cleaned buildings" in report and "36" in report,
          "report totals include the 36 cleaned buildings")
    check("index buildings" in report, "report has the index line")
    check("z12" in report, "report has the per-zoom render section")
    check("Coverage gaps" in report, "report has the coverage-gap section")
    check("polycentrism" in report, "report has the shape metrics")
    check(header_cols[:3] == ["cell_id", "lon", "lat"], "csv header")
    body = rows[1:]
    check(len(body) == 20 * 20, f"csv has one row per cell ({len(body)})")
    total_cleaned = sum(int(r.split(",")[3]) for r in body)
    check(total_cleaned == 36, f"csv cleaned counts sum to 36 ({total_cleaned})")
    total_index = sum(int(r.split(",")[6]) for r in body)
    check(total_index == 36, f"csv index counts sum to 36 ({total_index})")
    road_cells = [(float(r.split(",")[1]), float(r.split(",")[12])) for r in body
                  if float(r.split(",")[12]) > 0]
    check(len(road_cells) == 1, "road length lands in exactly one cell")
    lon, road_m = road_cells[0]
    expected = 0.0375 * 111320 * math.cos(math.radians(4.6185))
    check(abs(road_m - expected) < 1.0, f"road length in csv ~{expected:.0f} m ({road_m:.0f})")
    total_z12_14 = sum(float(r.split(",")[c]) for r in body for c in (8, 9, 10))
    check(total_z12_14 == 0, f"no z12-z14 tiles exist, so those columns are 0 ({total_z12_14})")
    total_rendered = sum(float(r.split(",")[11]) for r in body)
    check(abs(total_rendered - 36.0) < 0.05,
          f"z15 tile fully inside the grid allocates all 36 features ({total_rendered})")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="sub18_"))
    try:
        test_json_stream(tmp)
        test_index_stream(tmp)
        test_hilbert()
        test_pmtiles(tmp)
        test_pack_lint(tmp)
        test_grid_stats_math()
        test_grid_stats_end_to_end(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
