# Brewfile — subway-builder-maps
# Toolchain for building Subway Builder map packs with depot (github.com/Subway-Builder-Modded/depot).
# Install everything with: brew bundle

# Core CLI tools
brew "jq"            # JSON wrangling (config.json, update.json, registry payloads)
brew "wget"          # fetching Geofabrik extracts and DANE datasets
brew "gh"            # GitHub CLI: releases, registry submissions

# Geo toolchain
brew "osmium-tool"   # OSM data filtering / extracts
brew "tippecanoe"    # vector tiles (ship as .pmtiles)
brew "pmtiles"       # pmtiles inspect/convert
brew "mapshaper"     # shapefile/GeoJSON cleaning and simplification
brew "sqlite"        # tile and demand-data storage

# Runtimes for depot + planetiler
brew "node"           # depot CLI
brew "openjdk@17"     # planetiler.jar runtime

# Container runtime for depot's Docker-based steps (OSRM, etc.)
cask "docker"

# Note: planetiler itself is a jar downloaded separately (depot fetches it);
# osmium-tool + tippecanoe cover the rest of the basemap path.
