# MullyGo course store

Course data (c) OpenStreetMap contributors, ODbL: https://www.openstreetmap.org/copyright
Built by `tools/osm/build_store.py` from `tools/osm/import_auto.py` output. `index.json` lists the courses; `courses/<id>.json` holds one course (`meta` = course.json, `geometry` = holes.geojson).
Hole lengths are measured tee to green centre, not card yardages; a stroke index may be estimated (`meta.dataSource`).

Scorecard-only courses (`scorecardOnly` in the index) have par, stroke index and tee ratings but no map and no hole lengths. Contains data from OpenGolfAPI (opengolfapi.org), ODbL 1.0.
Some scorecard data contains data from OpenGC (https://www.opengc.net/license), ODbL 1.0; each file carries its own credits in `meta`.
