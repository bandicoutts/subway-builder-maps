# Pack quality checks (SUB-18): pack_lint.py mirrors the registry's
# inspectMapZip rules; grid_stats.py computes grid quality statistics over
# the M1/M2 build artifacts. streams.py holds the shared streaming readers
# (large GeoJSON, buildings index, PMTiles v3, MVT) so the tools and the
# smoke tests parse with exactly the code the real build is checked with.
