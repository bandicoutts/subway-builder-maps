#!/usr/bin/env python3
"""
Loopback server for the SUB-37 render harness (render_shots.mjs).

Serves, from one 127.0.0.1 port, everything the headless maplibre page
needs:

    /tiles/{z}/{x}/{y}.mvt   vector tiles read straight out of the pack's
                             <CODE>.pmtiles (directory parsed by
                             tools/checks/streams.py, tiles decompressed
                             on the fly; no pmtiles JS protocol needed)
    /labels                  label points decoded out of the label layers
                             (city_labels/suburb_labels/neighborhood_labels)
                             for the harness's DOM markers, so no glyph
                             server is needed
    /roads.geojson           pack roads (the game draws these from the
    /runways_taxiways.geojson geojson, not from the tiles; so do we)
    /node_modules/...        maplibre-gl dist assets for the page
    /page                    tools/render/page.html

Stdlib only; reuse of the SUB-18 reader keeps the tile serving honest.
Run from the repo root (the node driver spawns it):

    python tools/render/serve_pack.py --pack-dir cities/bogota/build/BOG

On the build machine, inside the depot env:

    conda run --no-capture-output -n depot python tools/render/serve_pack.py ...

Binds 127.0.0.1 only; it is a QA loopback service and must never be
exposed. Prints protocol lines on stdout when ready:

    LISTENING <port>
    ROADS yes|no
    RUNWAYS yes|no
"""

import argparse
import json
import math
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from tools.checks import streams  # noqa: E402

LABEL_LAYERS = {"city_labels": "city",
                "suburb_labels": "suburb",
                "neighborhood_labels": "neighborhood"}
LABEL_TILES_MAX = 400  # a QA viewport is small; refuse absurd requests
MVT_TYPE = "application/vnd.mapbox-vector-tile"
EXTENT_DEFAULT = 4096
_MVT_LAYER_FIELD = 3


def zigzag(n):
    """Protobuf zigzag decode."""
    return (n >> 1) ^ -(n & 1)


class PackServer:
    """Everything the handler needs, preloaded once."""

    def __init__(self, pack_dir):
        self.pack_dir = Path(pack_dir)
        cfg = json.loads((self.pack_dir / "config.json").read_text())
        self.code = cfg["code"]
        pmtiles = self.pack_dir / (self.code + ".pmtiles")
        if not pmtiles.exists():
            raise SystemExit(f"no {pmtiles.name} in {self.pack_dir}")
        self.pmtiles_path = str(pmtiles)
        self.header = streams.pmtiles_header(self.pmtiles_path)
        self.entries = streams.pmtiles_entries(self.pmtiles_path, self.header)
        # tile id run -> (z, x, y) -> (offset, length). Run-length entries
        # share one blob; every addressed tile keeps its (offset, length).
        self.tiles = {}
        for e in self.entries:
            for tid in range(e["tile_id"], e["tile_id"] + e["run_length"]):
                self.tiles[streams.tileid_to_zxy(tid)] = (e["offset"], e["length"])
        self.roads = (self.pack_dir / "roads.geojson").exists()
        self.runways = (self.pack_dir / "runways_taxiways.geojson").exists()
        self.node_modules = Path(__file__).resolve().parent / "node_modules"

    def tile_bytes(self, z, x, y):
        hit = self.tiles.get((z, x, y))
        if hit is None:
            return None
        off, length = hit
        with open(self.pmtiles_path, "rb") as f:
            f.seek(self.header.tile_data_offset + off)
            blob = f.read(length)
        return streams._decompress(blob, self.header.tile_compression,
                                   "tile", self.pmtiles_path)


def decode_layer_points(tile_bytes):
    """Point features of the label layers in one MVT tile:
    {layer name: [{"name": str, "x": tile_x, "y": tile_y}, ...]}.
    Only point geometry is decoded: MoveTo command words plus zigzag
    deltas; every other command is skipped by parameter count.
    """
    out = {}
    i, n = 0, len(tile_bytes)
    while i < n:
        tag, i = streams._mvt_varint(tile_bytes, i)
        field, wire = tag >> 3, tag & 7
        if field != _MVT_LAYER_FIELD or wire != 2:
            i = streams._mvt_skip(wire, tile_bytes, i)
            continue
        ln, i = streams._mvt_varint(tile_bytes, i)
        end = i + ln
        name = None
        keys, values = [], []
        feature_slices = []
        j = i
        while j < end:
            ltag, j = streams._mvt_varint(tile_bytes, j)
            lfield, lwire = ltag >> 3, ltag & 7
            if lfield == 1 and lwire == 2:
                sln, j = streams._mvt_varint(tile_bytes, j)
                name = tile_bytes[j:j + sln].decode("utf-8")
                j += sln
            elif lfield == 2 and lwire == 2:
                fln, j = streams._mvt_varint(tile_bytes, j)
                feature_slices.append((j, j + fln))
                j += fln
            elif lfield == 3 and lwire == 2:
                sln, j = streams._mvt_varint(tile_bytes, j)
                keys.append(tile_bytes[j:j + sln].decode("utf-8"))
                j += sln
            elif lfield == 4 and lwire == 2:
                sln, j = streams._mvt_varint(tile_bytes, j)
                values.append(tile_bytes[j:j + sln])
                j += sln
            elif lfield in (5, 15) and lwire == 0:
                _, j = streams._mvt_varint(tile_bytes, j)
            else:
                j = streams._mvt_skip(lwire, tile_bytes, j)
        if name in LABEL_LAYERS:
            out[name] = _decode_point_features(
                tile_bytes, feature_slices, keys, values)
        i = end
    return out


def _decode_point_features(tile_bytes, feature_slices, keys, values):
    name_key = None
    try:
        name_key = keys.index("name")
    except ValueError:
        pass
    feats = []
    for start, end in feature_slices:
        ftype, geom, tags = None, None, []
        j = start
        while j < end:
            ftag, j = streams._mvt_varint(tile_bytes, j)
            ffield, fwire = ftag >> 3, ftag & 7
            if ffield == 2 and fwire == 2:  # tags (packed varints)
                tln, j = streams._mvt_varint(tile_bytes, j)
                k = j
                while k < j + tln:
                    v, k = streams._mvt_varint(tile_bytes, k)
                    tags.append(v)
                j += tln
            elif ffield == 3 and fwire == 0:  # geometry type
                ftype, j = streams._mvt_varint(tile_bytes, j)
            elif ffield == 4 and fwire == 2:  # geometry
                gln, j = streams._mvt_varint(tile_bytes, j)
                geom = tile_bytes[j:j + gln]
                j += gln
            elif ffield == 1 and fwire in (0, 1):  # id
                j = streams._mvt_skip(fwire, tile_bytes, j)
            else:
                j = streams._mvt_skip(fwire, tile_bytes, j)
        if ftype != 1 or not geom:
            continue  # labels are points; anything else is not ours
        name = None
        if name_key is not None:
            for k in range(0, len(tags) - 1, 2):
                if tags[k] == name_key and tags[k + 1] < len(values):
                    name = _mvt_value_string(values[tags[k + 1]])
        pts = _decode_points(geom)
        if name is not None and pts:
            feats.append({"name": name, "x": pts[0][0], "y": pts[0][1]})
    return feats


def _mvt_value_string(value_bytes):
    """MVT Value message: the string field (1) if present."""
    i, n = 0, len(value_bytes)
    while i < n:
        tag, i = streams._mvt_varint(value_bytes, i)
        field, wire = tag >> 3, tag & 7
        if field == 1 and wire == 2:
            sln, i = streams._mvt_varint(value_bytes, i)
            return value_bytes[i:i + sln].decode("utf-8")
        i = streams._mvt_skip(wire, value_bytes, i)
    return None


def _decode_points(geom):
    pts = []
    i, n = 0, len(geom)
    cx = cy = 0
    while i < n:
        cmd, i = streams._mvt_varint(geom, i)
        op, count = cmd & 7, cmd >> 3
        if op == 1:  # MoveTo: count * (dx, dy)
            for _ in range(count):
                dx, i = streams._mvt_varint(geom, i)
                dy, i = streams._mvt_varint(geom, i)
                cx += zigzag(dx)
                cy += zigzag(dy)
                pts.append((cx, cy))
        elif op == 2:  # LineTo: count * (dx, dy)
            for _ in range(count):
                _, i = streams._mvt_varint(geom, i)
                _, i = streams._mvt_varint(geom, i)
        elif op == 3:  # ClosePath, no parameters
            pass
        else:
            raise ValueError(f"unknown MVT geometry command {op}")
    return pts


def tile_xy_to_lnglat(z, x, y, tx, ty, extent):
    n = 1 << z
    fx = (x + tx / extent) / n
    fy = (y + ty / extent) / n
    lon = fx * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * fy))))
    return lon, lat


def lnglat_to_tilexy(z, lon, lat):
    n = 1 << z
    x = (lon + 180.0) / 360.0 * n
    lat_r = math.radians(max(-85.05, min(85.05, lat)))
    y = (1.0 - math.log(math.tan(lat_r) + 1.0 / math.cos(lat_r)) / math.pi) / 2.0 * n
    return x, y


class Handler(BaseHTTPRequestHandler):
    pack: PackServer = None
    page: Path = None

    def log_message(self, *_args):
        pass  # keep stdout clean for the driver's protocol lines

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        try:
            if route in ("/", "/page"):
                self._send_file(self.page, "text/html; charset=utf-8")
            elif route == "/roads.geojson":
                self._send_file(self.pack.pack_dir / "roads.geojson",
                                "application/geo+json")
            elif route == "/runways_taxiways.geojson":
                self._send_file(self.pack.pack_dir / "runways_taxiways.geojson",
                                "application/geo+json")
            elif route == "/labels":
                self._labels(urllib.parse.parse_qs(parsed.query))
            elif route.startswith("/tiles/"):
                self._tile(route)
            elif route.startswith("/node_modules/"):
                self._node_module(route)
            else:
                self._not_found()
        except BrokenPipeError:
            pass

    def _not_found(self):
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _bytes(self, body, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, ctype):
        try:
            body = path.read_bytes()
        except OSError:
            self._not_found()
            return
        self._bytes(body, ctype)

    def _tile(self, route):
        parts = route.split("/")
        # /tiles/{z}/{x}/{y}.mvt
        if len(parts) != 5:
            self._not_found()
            return
        try:
            z, x, y = (int(p.split(".")[0]) for p in parts[2:])
        except ValueError:
            self._not_found()
            return
        body = self.pack.tile_bytes(z, x, y)
        if body is None:
            self._not_found()
            return
        self._bytes(body, MVT_TYPE)

    def _node_module(self, route):
        rel = route[len("/node_modules/"):]
        base = (self.pack.node_modules / rel).resolve()
        if not str(base).startswith(str(self.pack.node_modules.resolve())):
            self._not_found()  # path traversal guard
            return
        if not base.is_file():
            self._not_found()
            return
        ctype = "application/octet-stream"
        if base.suffix == ".js":
            ctype = "text/javascript; charset=utf-8"
        elif base.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        self._send_file(base, ctype)

    def _labels(self, params):
        try:
            zoom = float(params["zoom"][0])
            west = float(params["west"][0])
            south = float(params["south"][0])
            east = float(params["east"][0])
            north = float(params["north"][0])
        except (KeyError, ValueError, IndexError):
            self._bytes(b'{"error": "bad /labels query"}',
                        "application/json", code=400)
            return
        h = self.pack.header
        z = int(round(zoom))
        z = max(h.min_zoom or 0, min(h.max_zoom or z, z))
        n = 1 << z
        x0 = int(math.floor(lnglat_to_tilexy(z, west, 0.0)[0]))
        x1 = int(math.floor(lnglat_to_tilexy(z, east, 0.0)[0]))
        y0 = int(math.floor(lnglat_to_tilexy(z, 0.0, north)[1]))
        y1 = int(math.floor(lnglat_to_tilexy(z, 0.0, south)[1]))
        if (x1 - x0 + 1) * (y1 - y0 + 1) > LABEL_TILES_MAX:
            self._bytes(b'{"type": "FeatureCollection", "features": []}',
                        "application/json")
            return
        seen = set()
        features = []
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                if not (0 <= x < n and 0 <= y < n):
                    continue
                tile = self.pack.tile_bytes(z, x, y)
                if tile is None:
                    continue
                for layer, points in decode_layer_points(tile).items():
                    tier = LABEL_LAYERS[layer]
                    for p in points:
                        key = (tier, p["name"])
                        if key in seen:
                            continue
                        seen.add(key)
                        lon, lat = tile_xy_to_lnglat(
                            z, x, y, p["x"], p["y"], EXTENT_DEFAULT)
                        features.append({
                            "type": "Feature",
                            "properties": {"tier": tier, "name": p["name"]},
                            "geometry": {"type": "Point",
                                         "coordinates": [lon, lat]},
                        })
        self._bytes(json.dumps({"type": "FeatureCollection",
                                "features": features}).encode(),
                    "application/json")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pack-dir", required=True,
                    help="directory holding config.json and <CODE>.pmtiles")
    ap.add_argument("--port", type=int, default=0,
                    help="port to bind on 127.0.0.1 (0 = random)")
    args = ap.parse_args()

    pack = PackServer(args.pack_dir)
    Handler.pack = pack
    Handler.page = Path(__file__).resolve().with_name("page.html")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.daemon_threads = True
    port = server.server_address[1]
    print(f"LISTENING {port}", flush=True)
    print(f"ROADS {'yes' if pack.roads else 'no'}", flush=True)
    print(f"RUNWAYS {'yes' if pack.runways else 'no'}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
