"""
Common demand schema for country adapters (introduced with SUB-13).

depot's DemandData and the game speak one schema:

    points: [{"id": str, "location": [lon, lat], "residents": int,
              "jobs": int, "popIds": [str]}]
    pops:   [{"id": str, "size": int, "residenceId": str, "jobId": str,
              "drivingSeconds": int, "drivingDistance": int,
              "drivingPath": [[lon, lat], ...]   (optional)}]

depot's sanitiser recomputes every point's residents and jobs from the pops
list, so adapters never write demand_data.json directly. Adapters write
intermediate files instead (residents points with a census sidecar, jobs
points, pair candidates) that the pairs stage (SUB-15) and OSRM stage
(SUB-16) assemble into the final file, which then goes through depot's
sanitiser and our lint before it leaves the machine.

Every intermediate an adapter writes has this shape:

    {"schema": "<name>-v<int>", "generated": "<utc iso>", "adapter": ...,
     "card": "SUB-xxx", "source": {...}, "bbox": [...],
     "points": [...], "pops": [], ...adapter-specific sidecars...}

The helpers below keep every adapter's intermediates shaped the same way.
"""

import json
import os


def point(pid, lon, lat, residents=0, jobs=0):
    """One demand point in the common schema."""
    return {
        "id": pid,
        "location": [round(float(lon), 6), round(float(lat), 6)],
        "residents": int(residents),
        "jobs": int(jobs),
        "popIds": [],
    }


def validate_points(points):
    """Fail loudly on anything that would poison a later stage: duplicate
    ids, missing keys, or coordinates outside lon/lat ranges."""
    seen = set()
    for p in points:
        for key in ("id", "location", "residents", "jobs", "popIds"):
            if key not in p:
                raise ValueError(f"point {p.get('id', '?')} is missing key '{key}'")
        if p["id"] in seen:
            raise ValueError("duplicate point id: " + p["id"])
        seen.add(p["id"])
        lon, lat = p["location"]
        if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
            raise ValueError(f"point {p['id']} has invalid location {p['location']}")
        if p["residents"] < 0 or p["jobs"] < 0:
            raise ValueError(f"point {p['id']} has negative residents/jobs")
    return points


def save_intermediate(path, payload):
    """Atomic compact JSON write. The .tmp + rename keeps a crashed build
    from leaving a half-written intermediate behind."""
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, separators=(",", ":"), ensure_ascii=False)
    os.replace(tmp, path)
