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
# mapshaper: NOT a brew formula (brew's "mapserver" suggestion is unrelated — do not install it)
# Install with: npm install -g mapshaper
brew "sqlite"        # tile and demand-data storage

# Runtimes for depot + planetiler
brew "node"           # depot CLI
brew "openjdk@25"     # planetiler.jar runtime (v0.11.x requires Java 25+)

# Python env manager for depot (environment.yml pins Python 3.13.9, geopandas etc.)
cask "miniforge"

# Container runtime for depot's Docker-based steps (OSRM, etc.)
cask "docker-desktop"

# Not brewable: planetiler.jar — download the release jar into .tools/ (gitignored);
# osmium-tool + tippecanoe cover the rest of the basemap path.
