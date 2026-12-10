# Render harness (SUB-37)

Headless render QA for Subway Builder map packs: maplibre-gl in headless
Chromium (Puppeteer), screenshotting a pack at the fixed locations of a
golden shot list, side by side with a reference basemap, with build-to-build
pixel diffs so visual regressions fail loudly before any human looks.

Three moving parts:

| part | file | runs |
|---|---|---|
| loopback pack server | `serve_pack.py` | Python stdlib (reuses `tools/checks/streams.py`) |
| headless renderer | `render_shots.mjs` + `page.html` | Node 18+ (maplibre-gl, Puppeteer) |
| self-test | `test_fixture.py` | Python stdlib (+ Node when installed) |

The data-side numbers (per-zoom feature counts, tile sizes, LOD thinning,
label counts) live in `tools/checks/render_stats.py`.

## Install (build machine)

```
cd tools/render && npm install
```

On the two-node Mac, pin the npm you mean: `/opt/homebrew/bin/npm install`.
The depot env's node also works. `npm install` downloads Chromium for
Puppeteer (one-time, ~170 MB).

## Run

```
RENDER_PYTHON="conda run --no-capture-output -n depot python" \
  node tools/render/render_shots.mjs \
    --pack-dir cities/bogota/build/BOG \
    --shots cities/bogota/qa/shot_list.yml
```

Everything resolves from the file locations, so run from anywhere. Default
output is `<pack-dir>/qa/shots/` (inside the gitignored build dir).

What you get per shot and zoom: `<id>_z<z>.png` (composite with header bar),
`<id>_z<z>_pack.png` (pack only, the diff input), `<id>_z<z>_ref.png`
(reference only), plus `report.json` with per-shot timings and the anchors
from the shot list.

## Options

```
--ref satellite|osm|none   reference basemap (default: shot list pack_ref)
--only id1,id2              render a subset (anchor shots after a change)
--scale 2                   deviceScaleFactor for retina-sharp captures
--baseline <prev run dir>   pixel-diff each _pack.png against that run
--max-diff 0.001            failing diff ratio (fraction of pixels)
--out <dir>                 output directory
```

`--baseline` is the CI gate: exit 0 when every capture matches, exit 1 with
a `<id>_z<z>_diff.png` written for every shot that changed beyond
`--max-diff`. Known-answer anchors (peak-dense shots that must stay dense,
empty shots that must stay empty) travel in the shot list itself and are
judged by the QA pass, not by pixel counts.

## Shot lists

Yml, one per city (`cities/bogota/qa/shot_list.yml` is the golden list; the
same list feeds SUB-34's in-game checklist and SUB-36's autoqa captures):

```yaml
pack_ref: satellite
anchors:
  bog-core-dense: peak-dense
shots:
  - id: bog-core-dense
    center: [-74.1265, 4.7438]
    zooms: [15, 13]
    verifies: Densest grid cell, peak fabric fidelity
```

Benchmark packs (Seoul, Tokyo, Berlin, Amsterdam, Toronto) use their own
equivalent-location lists: same harness, `--pack-dir` at the installed pack
and `--shots` at the city's list.

## How the render relates to the game

The pack style in `page.html` approximates the in-game renderer, using the
layers depot writes into the game pmtiles (`buildings`, `water`, `landuse`,
`commercial`, `hospital`, `industrial`, `residential`, and the three label
tiers) plus `roads.geojson`/`runways_taxiways.geojson`, which the game also
draws from geojson rather than tiles. Colors are stable for diffing, not a
pixel replica of the game. Labels render as DOM markers from points decoded
out of the tiles by `serve_pack.py`, so there is no glyph server and no CDN
dependency for the pack side. True in-game behaviour (collision index, water
build rules) stays with SUB-36's autoqa mod and the human pass, by design.

The reference side is a raster basemap: Esri World Imagery (satellite,
default) or OSM standard tiles. These are QA references only, never shipped;
respect both providers' tile usage policies (this harness's 19-capture run
is far below any threshold).

## Self-test

```
python tools/render/test_fixture.py          # from the repo root
```

Builds a synthetic pack (real MVT geometry), asserts the server's tiles
and decoded labels against ground truth, runs `render_stats.py`, and, when
node_modules are installed, renders the fixture headlessly with `--ref none`
(no network needed for that part).

## Data-side checks

```
conda run --no-capture-output -n depot \
  python tools/checks/render_stats.py --dir cities/bogota/build/BOG
```

Per-zoom tile counts, per-layer feature counts, the buildings LOD curve,
largest tile vs the 450 KB budget / 500 KB ceiling, label counts per tier.
Stdlib only, so it also runs anywhere Python does.
