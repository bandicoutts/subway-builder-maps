#!/usr/bin/env python3
"""
Bogotá basemap build (M1): SUB-9, SUB-10, SUB-11.

Produces, in cities/bogota/build/BOG/ (gitignored):
    BOG.pmtiles                  basemap tiles                (SUB-9)
    roads.geojson                road network                 (SUB-10)
    runways_taxiways.geojson     aeroways (El Dorado)         (SUB-10)
    buildings_index.json         collisions index, game 1.3   (SUB-11)
    buildings_index.bin (+ .gz)  collisions index, game 1.4+  (SUB-11)

Every parameter comes from cities/bogota/city.yml, the single source of
truth: tuning means editing city.yml and re-running the affected stage.

Run from the repo root, inside the depot conda env, with .tools on PATH so
depot's validator can find planetiler.jar:

    PATH="$PWD/.tools:$PATH" conda run --no-capture-output -n depot \
        python cities/bogota/build_basemap.py probe

Stages:
    probe       osmium extract + place-tag census (depot check_labels).
                Run this first: its output decides labels_tiers in city.yml.
    build       full run: extract -> buildings -> roads/aeroways -> pmtiles
                -> labels. Requires labels_tiers to be set.
    rebuild     buildings -> pmtiles -> labels, after tuning building knobs
                or label tiers (skips extract and roads).
    buildings   process_buildings only.
    pmtiles     generate_pmtiles only (needs a previous buildings run).
    labels      add_labels only (needs BOG-nolabels.pmtiles on disk).
"""

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CITY_YML = REPO / "cities" / "bogota" / "city.yml"
BUILD_DIR = REPO / "cities" / "bogota" / "build"

ARTIFACTS = [
    "BOG.pmtiles",
    "roads.geojson",
    "runways_taxiways.geojson",
    "buildings_index.json",
    "buildings_index.bin",
    "buildings_index.bin.gz",
]

NEEDS_LABELS = {"build", "rebuild", "labels"}


def die(msg):
    print("\n!!! " + msg + "\n", file=sys.stderr)
    sys.exit(1)


def load_city_cfg():
    try:
        import yaml
    except ImportError:
        die("PyYAML is not installed in this Python environment.\n"
            "    conda run -n depot pip install pyyaml")
    with open(CITY_YML, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    for key in ("code", "extent", "build", "sources"):
        if not isinstance(cfg, dict) or key not in cfg:
            die("city.yml is missing required key '" + key + "':\n    " + str(CITY_YML))
    return cfg


def label_tiers(cfg, stage):
    """sources.basemap.labels_tiers; null is a DRAFT value and only the
    probe stage may run with it unset."""
    tiers = (cfg["sources"].get("basemap") or {}).get("labels_tiers")
    if tiers is None:
        if stage in NEEDS_LABELS:
            die("labels_tiers is still null (DRAFT) in city.yml.\n"
                "    Run the 'probe' stage first, choose three tiers from its\n"
                "    place-tag counts, then set sources.basemap.labels_tiers:\n"
                "      labels_tiers:\n"
                "        cities:         [city, borough, town]\n"
                "        suburbs:        [suburb, village]\n"
                "        neighborhoods: [neighbourhood, quarter, locality]\n"
                "    (slurry-style example; use what probe actually reports)")
        return None, None, None
    missing = [k for k in ("cities", "suburbs", "neighborhoods")
               if not isinstance(tiers.get(k), list)]
    if missing:
        die("labels_tiers in city.yml needs list values for: " + ", ".join(missing))
    return tiers["cities"], tiers["suburbs"], tiers["neighborhoods"]


def make_mapgen(cfg, stage):
    try:
        from depot.maps import MapGen
    except ImportError:
        die("depot is not importable; run inside the depot conda env:\n"
            "    conda run --no-capture-output -n depot python "
            "cities/bogota/build_basemap.py <stage>")
    bbox = cfg["extent"]["bbox"]
    if not (isinstance(bbox, list) and len(bbox) == 4):
        die("extent.bbox in city.yml must be [min_lon, min_lat, max_lon, max_lat]")
    osmpbf = REPO / cfg["sources"]["basemap"]["osm_extract"]
    if not osmpbf.exists():
        die("OSM extract not found: " + str(osmpbf) + "\n"
            "    Re-fetch per sources.basemap.osm_extract (curl -L; Geofabrik 301s now)")
    build = cfg["build"]
    cities, suburbs, neighborhoods = label_tiers(cfg, stage)
    print("city=" + cfg["code"] + " bbox=" + str(bbox) +
          " maxzoom=" + str(build["maxzoom"]) + " ncores=" + str(build["ncores"]) +
          " ram=" + str(build.get("ram", 8)) +
          " index_filter=" + str(build["building_index_filter_size"]) + "m2")
    # depot 1.2.7 requires the outputdir to exist; it only creates the
    # city subfolder inside it.
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    return MapGen(
        city=cfg["code"],
        bbox=bbox,
        osmpbf=str(osmpbf),
        outputdir=str(BUILD_DIR),
        maxzoom=build["maxzoom"],
        ncores=build["ncores"],
        RAM=build.get("ram", 8),
        building_index_filter_size=build["building_index_filter_size"],
        building_tile_filter_size=build.get("building_tile_filter_size"),
        building_index_simplification=build.get("building_index_simplification", 1),
        building_tile_simplification=build.get("building_tile_simplification", 1),
        max_building_tile_size=build.get("max_building_tile_size"),
        cities=cities,
        suburbs=suburbs,
        neighborhoods=neighborhoods,
    )


def print_artifacts(cfg):
    city_dir = BUILD_DIR / cfg["code"]
    print("\n=== M1 artifacts: cities/bogota/build/" + cfg["code"] + " ===")
    missing = False
    for name in ARTIFACTS:
        p = city_dir / name
        if p.exists():
            print("  " + name.ljust(28) +
                  f" {p.stat().st_size / 1_048_576:9.1f} MB")
        else:
            missing = True
            print("  " + name.ljust(28) + " MISSING")
    if not missing:
        print("All six artifacts present. Next: in-game load test (SUB-12).")


def run_stage(stage):
    cfg = load_city_cfg()
    m = make_mapgen(cfg, stage)
    if stage == "probe":
        m.extract_base_data()
        m.check_labels()
        print("\nNext: pick the three label tiers from the counts above, set\n"
              "sources.basemap.labels_tiers in city.yml, then run 'build'.")
        return
    if stage == "build":
        m.extract_base_data()
        m.process_buildings()
        m.process_roads_and_aeroways()
        m.generate_pmtiles()
        m.add_labels()
    elif stage == "rebuild":
        m.process_buildings()
        m.generate_pmtiles()
        m.add_labels()
    elif stage == "buildings":
        m.process_buildings()
    elif stage == "pmtiles":
        m.generate_pmtiles()
    elif stage == "labels":
        m.add_labels()
    print_artifacts(cfg)


def main():
    ap = argparse.ArgumentParser(
        description="Bogotá M1 basemap build (depot MapGen; city.yml-driven).",
        epilog=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=["probe", "build", "rebuild",
                                      "buildings", "pmtiles", "labels"])
    args = ap.parse_args()
    run_stage(args.stage)


if __name__ == "__main__":
    main()
