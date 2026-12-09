# subway-builder-maps

Custom city maps for [Subway Builder](https://www.subwaybuilder.com), built from open census and mobility data.

Each city is one folder under `cities/`, built by the same pipeline. Residents and jobs come from official census data at block level. Home-to-work pairs come from measured commute surveys, not a gravity model. Driving times come from OSRM on OpenStreetMap. Everything is validated locally against the same rules the Railyard registry checks before anything ships.

The first map is Bogotá.

## Maps

| City | Code | Extent | Status |
| --- | --- | --- | --- |
| Bogotá | BOG | Bogotá D.C. + Soacha + El Dorado | in progress |

## How a map is built

1. **Residents and jobs** from official census sources (Colombia: DANE CNPV 2018, placed on city blocks).
2. **Home-to-work pairs** from measured origin-destination surveys (Bogotá: Encuesta de Movilidad 2019), scaled to census totals.
3. **Driving times** for every commuter pair, routed with OSRM.
4. **Basemap tiles, roads and building collision index** generated with [depot](https://github.com/Subway-Builder-Modded/depot).
5. **Validation** with our own linter and grid statistics before release, so a registry review is never a surprise.

Maps are published to the [Railyard registry](https://subwaybuildermodded.com/registry/maps/).

## Repository layout

```
cities/     one folder per city: config, build notes, release manifests
tools/      shared pipeline: country data adapters, pack linter, release tooling
docs/       methodology notes per city, written from primary sources
```

Work is tracked in Linear: one short-lived branch and PR per card.

## License

Code is MIT, see [LICENSE](LICENSE). Map data carries the licenses of its sources, credited in [ATTRIBUTION.md](ATTRIBUTION.md).
