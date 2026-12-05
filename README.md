# golfata-courses

Golf course data for the MullyGo app: one `index.json` and one file per course in `courses/<id>.json`.

**Data © OpenStreetMap contributors, available under the Open Database License (ODbL 1.0):**
https://www.openstreetmap.org/copyright and https://opendatacommons.org/licenses/odbl/1-0/

These files are a derived database of OpenStreetMap golf data (greens, tees, fairways, bunkers, water, hole lines and par/handicap tags). Using them requires attribution to OpenStreetMap contributors and, if you adapt and publicly use them, sharing the adapted database under the same licence.

- Hole lengths are measured tee to green centre, not scorecard yardages.
- A stroke index marked `strokeIndexEstimated` was ranked by measured length, not published by a club.
- Built with `tools/osm/import_auto.py` and `tools/osm/build_store.py` from Geofabrik extracts. Not official club data.
