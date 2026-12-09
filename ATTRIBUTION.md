# Attribution

Each city folder records its exact sources, vintages and licenses. The sources shared across maps:

- **OpenStreetMap** contributors: basemap geometry, roads and aeroways. [Open Database License (ODbL)](https://opendatacommons.org/licenses/odbl/).
- **DANE** (Colombia): Censo Nacional de Población y Vivienda 2018, business register, geoportal downloads.
- **Secretaría Distrital de Movilidad** (Bogotá): Encuesta de Movilidad 2019.
- **[depot](https://github.com/Subway-Builder-Modded/depot)**: GPL-3.0, used as an external tool, never vendored or redistributed here. Bogotá v1 is built with depot 1.2.7 (commit `ef4ab40`).
- **[planetiler](https://github.com/onthegomap/planetiler)**: basemap generation through depot. Bogotá v1 uses planetiler v0.11.2 on Java 25.

Demand data is derived from official statistics and is credited per city. Where a registry submission requires it, methodology notes in `docs/` state what was measured, what was modeled, and what was calibrated against observed ridership.
