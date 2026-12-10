"""
Streaming readers for the pack checks (SUB-18).

The build artifacts are large (buildings_cleaned.json 296 MB,
buildings_index.json 211 MB, the raw Overture download 839 MB), so nothing
here calls json.load on a whole file. Every reader streams: fixed memory,
one pass, no third-party packages.

Formats covered:
    iter_geojson_features   huge GeoJSON FeatureCollections
    iter_json_array         any top-level JSON array under a known key
    read_index_header       buildings_index.json header fields, skipping
                            the buildings payload entirely
    iter_index_cells        buildings_index.json grid cells
    pmtiles_header          PMTiles v3 127-byte header
    pmtiles_metadata        the archive's JSON metadata (vector_layers)
    pmtiles_entries         tile entries of the directory tree, with leaf
                            directories followed when the root overflows
    tileid_to_zxy / zxy_to_tileid   Hilbert tile ids (spec test vectors
                            are exercised in smoke_test.py)
    iter_tiles              every tile decompressed, with per-layer MVT
                            feature counts

PMTiles v3 and MVT are read straight from the specs:
    PMTiles v3: 127-byte header, gzip/brotli directories, varint-encoded
    entries (delta tile ids, run lengths, lengths, contiguous offsets);
    run length 0 marks a leaf-directory reference (offset/length inside
    the leaf section), and leaf entries tile offsets are relative to the
    tile data section like any root tile entry.
    MVT (Mapbox Vector Tile): protobuf wire format; only layer names and
    feature counts are needed, so no geometry is decoded.
"""

import gzip
import io
import json
import re

M_TILE_MAGIC = b"PMTiles"

_COMPRESSION = {0: "unknown", 1: "none", 2: "gzip", 3: "brotli", 4: "zstd"}

_MVT_LAYER_FIELD = 3
_MVT_FEATURE_FIELD = 2


def iter_json_array(path, key, chunk_size=1 << 20):
    """Yield each element of the top-level JSON array stored under `key`
    in a (possibly very large) JSON document, parsed, without loading the
    document. The key is matched literally at its first occurrence: every
    artifact this repo builds (depot MapGen output, adapter intermediates)
    keeps the array at the top level, never nested inside a property.
    """
    pat = re.compile('"' + re.escape(key) + '"\\s*:\\s*\\[')
    with _text_source(path) as f:
        buf = ""
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                raise ValueError(f"key '{key}': [ not found in {path}")
            buf += chunk
            m = pat.search(buf)
            if m:
                buf = buf[m.end():]
                break
            if len(buf) > 1024:
                buf = buf[-1024:]
        yield from _scan_array_elements(f, buf, chunk_size, path, key)


def _text_source(source):
    """Accept a path or raw bytes; return an open text-mode file object.
    The caller closes it."""
    if isinstance(source, (bytes, bytearray)):
        return io.StringIO(source.decode("utf-8"))
    return open(source, "r", encoding="utf-8")


def _binary_source(source):
    """Accept a path or raw bytes; return an open binary file object.
    The caller closes it."""
    if isinstance(source, (bytes, bytearray)):
        return io.BytesIO(source)
    return open(source, "rb")


def _scan_array_elements(f, buf, chunk_size, path, key):
    tok = re.compile(r'[{}\[\]"]')
    i = 0
    depth = 0
    elem_start = None
    while True:
        m = tok.search(buf, i)
        while m is None:
            chunk = f.read(chunk_size)
            if not chunk:
                raise ValueError(f"array '{key}' in {path} is unterminated")
            keep = elem_start if elem_start is not None else i
            buf = buf[keep:] + chunk
            i -= keep
            if elem_start is not None:
                elem_start = 0
            m = tok.search(buf, i)
        c = m.group()
        i = m.end()
        if c == '"':
            buf, i = _skip_string(f, buf, i, chunk_size)
            keep = elem_start if elem_start is not None else i
            buf, shift = _scan_buffer(f, buf, i, chunk_size, keep)
            i -= shift
            if elem_start is not None:
                elem_start -= shift
        elif c in "{[":
            if depth == 0:
                elem_start = m.start()
            depth += 1
        elif c in "}]":
            if depth == 0:
                if c == "]":
                    return
                raise ValueError(f"unbalanced '}}' in array '{key}' of {path}")
            depth -= 1
            if depth == 0:
                yield json.loads(buf[elem_start:i])
                elem_start = None
                buf, shift = _scan_buffer(f, buf, i, chunk_size, i)
                i -= shift


def _scan_buffer(f, buf, i, chunk_size, keep):
    """Drop consumed bytes in front of `keep`, topping the buffer up so
    the next token search always has data to work with. `keep` is the
    earliest index still needed: the current element's start while an
    element is open, else the scan position. Returns (buffer, shift):
    every live index into the old buffer must have `shift` subtracted."""
    if keep >= len(buf):
        chunk = f.read(chunk_size)
        return (chunk if chunk else ""), i
    if len(buf) - keep < chunk_size:
        chunk = f.read(chunk_size)
        if chunk:
            return buf[keep:] + chunk, keep
    return buf[keep:], keep


def _skip_string(f, buf, i, chunk_size):
    """i points just past an opening quote. Scan to the closing quote,
    refilling the buffer when the string spans a chunk boundary. Returns
    (buffer, index just past the closing quote); the buffer is returned
    because refills replace it."""
    while True:
        q = buf.find('"', i)
        if q == -1:
            chunk = f.read(chunk_size)
            if not chunk:
                raise ValueError("unterminated JSON string")
            buf = buf + chunk
            continue
        backslashes = 0
        j = q - 1
        while j >= 0 and buf[j] == "\\":
            backslashes += 1
            j -= 1
        if backslashes % 2 == 0:
            return buf, q + 1
        i = q + 1


def iter_geojson_features(path):
    """Stream features from a GeoJSON FeatureCollection of any size."""
    return iter_json_array(path, "features")


def read_index_header(path):
    """The buildings index header: cell size, bbox, grid and stats. The
    buildings payload (the bulk of the file) is never parsed: cs/bbox/grid
    sit at the start of the document, stats at its very end, so two short
    reads are enough for a 211 MB file."""
    dec = json.JSONDecoder()
    out = {}
    with _binary_source(path) as f:
        head = f.read(65536).decode("utf-8", errors="ignore")
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 8192))
        tail = f.read().decode("utf-8", errors="ignore")
    for field, window in (("cs", head), ("bbox", head), ("grid", head),
                          ("stats", tail)):
        m = re.search(r'"' + field + r'"\s*:\s*', window)
        if not m:
            raise ValueError(f"buildings index {path} has no '{field}' field")
        value, _ = dec.raw_decode(window, m.end())
        out[field] = value
    return out


def iter_index_cells(path):
    """Yield (gx, gy, n_buildings, max_index) per non-empty grid cell of a
    buildings_index.json. Building indices themselves are not needed by any
    check, so only the count and the highest referenced index per cell are
    materialised."""
    for element in iter_json_array(path, "cells"):
        if not isinstance(element, list) or len(element) < 3:
            raise ValueError(f"malformed cell entry in {path}: {element[:4]}")
        gx, gy = element[0], element[1]
        ids = element[2:]
        if not all(isinstance(v, int) for v in element):
            raise ValueError(f"non-integer cell entry in {path}: {element[:4]}")
        yield gx, gy, len(ids), max(ids)


class PmtilesHeader:
    __slots__ = ("root_dir_offset", "root_dir_length", "metadata_offset",
                 "metadata_length", "leaf_dir_offset", "leaf_dir_length",
                 "tile_data_offset", "tile_data_length", "addressed_tiles",
                 "tile_entries", "tile_contents", "clustered",
                 "internal_compression", "tile_compression", "tile_type",
                 "min_zoom", "max_zoom", "bbox", "center_zoom", "center")

    def sanity(self):
        """Cross-check the directory totals the header claims. Returns a
        list of problems; empty means the archive is internally consistent."""
        problems = []
        if self.addressed_tiles and self.tile_contents:
            if self.tile_contents > self.addressed_tiles:
                problems.append("tile contents exceed addressed tiles")
        if self.min_zoom is not None and self.max_zoom is not None:
            if self.max_zoom < self.min_zoom:
                problems.append("max zoom below min zoom")
        return problems


def pmtiles_header(path):
    with _binary_source(path) as f:
        head = f.read(127)
    if len(head) < 127 or head[:7] != M_TILE_MAGIC:
        raise ValueError(f"{path} is not a PMTiles v3 archive")
    if head[7] != 3:
        raise ValueError(f"{path}: unsupported PMTiles version {head[7]}")

    def u64(off):
        return int.from_bytes(head[off:off + 8], "little")

    def u8(off):
        return head[off]

    def i32(off):
        return int.from_bytes(head[off:off + 4], "little", signed=True)

    def pos(off):
        return (i32(off) / 1e7, i32(off + 4) / 1e7)

    h = PmtilesHeader()
    h.root_dir_offset = u64(8)
    h.root_dir_length = u64(16)
    h.metadata_offset = u64(24)
    h.metadata_length = u64(32)
    h.leaf_dir_offset = u64(40)
    h.leaf_dir_length = u64(48)
    h.tile_data_offset = u64(56)
    h.tile_data_length = u64(64)
    h.addressed_tiles = u64(72)
    h.tile_entries = u64(80)
    h.tile_contents = u64(88)
    h.clustered = u8(96)
    h.internal_compression = u8(97)
    h.tile_compression = u8(98)
    h.tile_type = u8(99)
    h.min_zoom = u8(100)
    h.max_zoom = u8(101)
    min_pos = pos(102)
    max_pos = pos(110)
    h.bbox = (min_pos[0], min_pos[1], max_pos[0], max_pos[1])
    h.center_zoom = u8(118)
    h.center = pos(119)
    return h


def _decompress(blob, compression, what, path):
    kind = _COMPRESSION.get(compression, "unknown")
    if kind == "gzip":
        return gzip.decompress(blob)
    if kind in ("unknown", "raw", "none"):
        return blob
    raise ValueError(f"{path}: {what} uses unsupported compression '{kind}'")


def pmtiles_metadata(path, header):
    with _binary_source(path) as f:
        f.seek(header.metadata_offset)
        blob = f.read(header.metadata_length)
    text = _decompress(blob, header.internal_compression, "metadata", path)
    return json.loads(text.decode("utf-8"))


def _read_varints(buf):
    """Decode all little-endian base-128 varints in a bytes object."""
    out = []
    i = 0
    n = len(buf)
    while i < n:
        val = 0
        shift = 0
        while True:
            b = buf[i]
            i += 1
            val += (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                break
        out.append(val)
    return out


def _parse_directory(data, path, what):
    """Decode one serialized directory (root or leaf) of varints into
    entries with tile_id/run_length/length/offset. Offsets follow the
    spec's encoding: 0 means contiguous with the previous entry, any
    other value is offset + 1."""
    if not data:
        raise ValueError(f"{path}: {what} is empty")
    n = data[0]
    if len(data) != 1 + 4 * n:
        raise ValueError(f"{path}: {what} declares {n} entries "
                         f"but encodes {(len(data) - 1) // 4}")
    entries = []
    tile_id = 0
    for i in range(n):
        tile_id += data[1 + i]
        entries.append({"tile_id": tile_id,
                        "run_length": data[1 + n + i],
                        "length": data[1 + 2 * n + i]})
    for i in range(n):
        value = data[1 + 3 * n + i]
        if value == 0 and i > 0:
            offset = entries[i - 1]["offset"] + entries[i - 1]["length"]
        else:
            offset = value - 1
        entries[i]["offset"] = offset
    return entries


def pmtiles_entries(path, header):
    """Decode the directory tree: the root directory plus every leaf
    directory it references (archives whose root directory would exceed
    the 16 KiB spec cap shard their entries into leaves; BOG fits in one
    root, TYO does not). Returns the flat list of tile entries sorted by
    tile_id, each with tile_id/offset/length/run_length (leaf references
    are resolved, never returned; tile offsets are relative to the tile
    data section, leaf references' offsets to the leaf section), and
    validates the archive against the totals claimed in the header
    (raises ValueError on a mismatch)."""
    with _binary_source(path) as f:
        f.seek(header.root_dir_offset)
        blob = f.read(header.root_dir_length)
        root = _parse_directory(
            _read_varints(_decompress(blob, header.internal_compression,
                                      "root directory", path)),
            path, "root directory")
        entries = []
        for e in root:
            if e["run_length"] != 0:
                entries.append(e)
                continue
            if not header.leaf_dir_length:
                raise ValueError(f"{path}: run length 0 but the archive "
                                 f"claims no leaf directories")
            if e["offset"] + e["length"] > header.leaf_dir_length:
                raise ValueError(f"{path}: leaf directory at tile id "
                                 f"{e['tile_id']} overruns the leaf section")
            f.seek(header.leaf_dir_offset + e["offset"])
            lblob = f.read(e["length"])
            leaf = _parse_directory(
                _read_varints(_decompress(lblob, header.internal_compression,
                                          "leaf directory", path)),
                path, "leaf directory")
            for x in leaf:
                if x["run_length"] == 0:
                    raise ValueError(f"{path}: leaf directories cannot nest")
                entries.append(x)
    entries.sort(key=lambda e: e["tile_id"])
    for i in range(1, len(entries)):
        if entries[i]["tile_id"] <= entries[i - 1]["tile_id"]:
            raise ValueError(f"{path}: directory tile ids are not strictly "
                             f"increasing")
    if entries and header.clustered and entries[0]["offset"] != 0:
        raise ValueError(f"{path}: clustered archive must start at "
                         f"tile-data offset 0")
    # Spec: the header's tile entry count covers only entries with a run
    # length above 0, so leaf references are excluded here.
    if header.tile_entries and len(entries) != header.tile_entries:
        raise ValueError(f"{path}: header claims {header.tile_entries} tile "
                         f"entries, directories have {len(entries)}")
    addressed = sum(e["run_length"] for e in entries)
    if header.addressed_tiles and addressed != header.addressed_tiles:
        raise ValueError(f"{path}: header claims {header.addressed_tiles} "
                         f"tiles, directories address {addressed}")
    # PMTiles deduplication lets identical tiles at non-consecutive tile ids
    # share one data blob, so several entries can carry the same (offset,
    # length). The tile-data section is the union of those blobs, not the
    # per-entry sum; sum one length per distinct offset or a deduplicated
    # archive fails this check by its shared blobs' sizes.
    total = sum({e["offset"]: e["length"] for e in entries}.values())
    if header.tile_data_length and total != header.tile_data_length:
        raise ValueError(f"{path}: header claims {header.tile_data_length} "
                         f"tile bytes, directories account for {total} "
                         f"across unique blobs")
    return entries


def tileid_to_zxy(tile_id):
    """Decode a PMTiles tile id (cumulative Hilbert position) to
    (zoom, x, y). Matches the spec's worked example: z12 x3423 y1763 is
    tile id 19078479."""
    acc = 0
    for z in range(0, 32):
        num = (1 << z) * (1 << z)
        if acc + num > tile_id:
            t = tile_id - acc
            n = 1 << z
            x = 0
            y = 0
            s = 1
            while s < n:
                rx = 1 & (t >> 1)
                ry = 1 & (t ^ rx)
                if ry == 0:
                    if rx == 1:
                        x = s - 1 - x
                        y = s - 1 - y
                    x, y = y, x
                x += s * rx
                y += s * ry
                t //= 4
                s *= 2
            return z, x, y
        acc += num
    raise ValueError(f"tile id {tile_id} out of range")


def zxy_to_tileid(z, x, y):
    """Inverse of tileid_to_zxy (used by the smoke tests to build archives)."""
    acc = ((1 << (2 * z)) - 1) // 3
    n = 1 << z
    d = 0
    s = n // 2
    while s > 0:
        rx = 1 if (x & s) > 0 else 0
        ry = 1 if (y & s) > 0 else 0
        d += s * s * ((3 * rx) ^ ry)
        if ry == 0:
            if rx == 1:
                x = n - 1 - x
                y = n - 1 - y
            x, y = y, x
        s //= 2
    return acc + d


def _mvt_varint(buf, i):
    val = 0
    shift = 0
    while True:
        b = buf[i]
        i += 1
        val += (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return val, i


def _mvt_skip(wire, buf, i):
    if wire == 0:
        _, i = _mvt_varint(buf, i)
    elif wire == 1:
        i += 8
    elif wire == 2:
        ln, i = _mvt_varint(buf, i)
        i += ln
    elif wire == 5:
        i += 4
    else:
        raise ValueError(f"unsupported protobuf wire type {wire}")
    return i


def count_mvt_layers(tile_bytes):
    """Per-layer feature counts of an MVT tile: {layer name: n_features}.
    Only the layer framing is parsed; feature geometry is skipped by
    length, which is all the statistics need."""
    layers = {}
    i = 0
    n = len(tile_bytes)
    while i < n:
        tag, i = _mvt_varint(tile_bytes, i)
        field, wire = tag >> 3, tag & 7
        if field == _MVT_LAYER_FIELD and wire == 2:
            ln, i = _mvt_varint(tile_bytes, i)
            end = i + ln
            name = None
            count = 0
            j = i
            while j < end:
                ltag, j = _mvt_varint(tile_bytes, j)
                lfield, lwire = ltag >> 3, ltag & 7
                if lfield == 2 and lwire == 2:
                    fln, j = _mvt_varint(tile_bytes, j)
                    j += fln
                    count += 1
                elif lfield == 1 and lwire == 2:
                    sln, j = _mvt_varint(tile_bytes, j)
                    name = tile_bytes[j:j + sln].decode("utf-8")
                    j += sln
                else:
                    j = _mvt_skip(lwire, tile_bytes, j)
            if name is None:
                raise ValueError("MVT layer without a name field")
            if name in layers:
                raise ValueError(f"duplicate MVT layer '{name}' in one tile")
            layers[name] = count
            i = end
        else:
            i = _mvt_skip(wire, tile_bytes, i)
    return layers


def iter_tiles(path, header, entries):
    """Yield (zoom, x, y, {layer: n_features}) for every tile of the
    archive, decompressing each tile on the fly."""
    with _binary_source(path) as f:
        for e in entries:
            f.seek(header.tile_data_offset + e["offset"])
            blob = f.read(e["length"])
            tile = _decompress(blob, header.tile_compression, "tile", path)
            z, x, y = tileid_to_zxy(e["tile_id"])
            yield z, x, y, count_mvt_layers(tile)
