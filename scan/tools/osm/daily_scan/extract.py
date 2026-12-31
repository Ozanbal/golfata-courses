"""Reads the golf objects of one Geofabrik extract. Data: (c) OpenStreetMap contributors, ODbL.

Two passes keep memory low: the extract is first cut down to golf objects (with the nodes and ways they refer to),
then that small file is read with areas assembled.
"""
import tempfile
from pathlib import Path

import osmium

import import_auto as ia

NAME_KEYS = ("name", "official_name", "alt_name", "old_name", "short_name")


def _cut(pbf, out):
    with osmium.BackReferenceWriter(str(out), ref_src=str(pbf), overwrite=True) as writer:
        for obj in osmium.FileProcessor(str(pbf)).with_filter(osmium.filter.KeyFilter("golf", "leisure")):
            if "golf" in obj.tags or obj.tags.get("leisure") == "golf_course":
                writer.add(obj)


def read(pbf):
    """(holes, greens, shapes, polygons).

    holes: {way id: {"id", "tags", "geometry": [(lon, lat)]}}; greens: [(lon, lat)] green centres;
    shapes: [{"kind", "ring"}] greens, tees, fairways, bunkers, water; polygons: [{"id", "names", "rings"}] courses.
    """
    holes, greens, shapes, polygons = {}, [], [], []
    with tempfile.TemporaryDirectory() as tmp:
        small = Path(tmp) / "golf.osm.pbf"
        _cut(pbf, small)
        for obj in osmium.FileProcessor(str(small)).with_locations().with_areas():
            tags = obj.tags
            golf = tags.get("golf")
            if obj.is_way() and golf == "hole":
                line = [(n.lon, n.lat) for n in obj.nodes if n.location.valid()]
                if len(line) >= 2:
                    holes[obj.id] = {"id": obj.id, "tags": {t.k: t.v for t in tags}, "geometry": line}
            elif obj.is_area():
                course = tags.get("leisure") == "golf_course"
                if not course and golf not in ia.AREA_KINDS:
                    continue
                rings = [[(n.lon, n.lat) for n in ring] for ring in obj.outer_rings()]
                rings = [r for r in rings if len(r) >= 4]
                if not rings:
                    continue
                if course:
                    names = [t.v for t in tags if t.k.split(":")[0] in NAME_KEYS]
                    osm_id = ("w" if obj.from_way() else "r") + str(obj.orig_id())
                    polygons.append({"id": osm_id, "names": names, "rings": rings})
                    continue
                kind = "water" if golf.endswith("water_hazard") else golf
                for ring in rings:
                    shapes.append({"kind": kind, "ring": ring})
                    if kind == "green":
                        lons, lats = [p[0] for p in ring], [p[1] for p in ring]
                        greens.append(((min(lons) + max(lons)) / 2, (min(lats) + max(lats)) / 2))
    return holes, greens, shapes, polygons
