#!/usr/bin/env python3
"""Creates or updates data/courses/<id>/ from a scorecard spec (tools/course-specs/<id>.json).

Usage:
  tools/new_course.py tools/course-specs/silivri.json            create (refuses if the folder exists)
  tools/new_course.py tools/course-specs/silivri.json --force    rewrite course.json of an existing course
  tools/new_course.py tools/course-specs/silivri.json --meta-only  same, but only when the course exists

course.json is rewritten with its version bumped by one and the centre of the existing file kept (the spec's
centre is only used when the course is new or the file has none). holes.geojson is NEVER overwritten: it is only
created, empty, when it is missing.

Two spec shapes are read.

Extended (several tee sets):
  {"id", "name", "center", "defaultTee": "yellow",
   "teeSets": [{"id": "yellow", "name": "Sarı", "color": "yellow",
                "men": {"courseRating": 48.2, "slope": 98} | null, "women": {...} | null}],
   "holes": [{"number": 1, "par": 4, "strokeIndex": 10, "meters": {"yellow": 325, "blue": 303}}]}
  `meters` of a hole in course.json is the default tee's; `metersByTee` holds all of them.

Old (one tee):
  {"id", "name", "center", "teeName", "holes": [{"number", "par", "strokeIndex", "meters": 325}]}

Every scored hole is its own physical hole with one tee point (18 holes -> 18 physical holes); all tee sets
share that point. Layouts: "18", "front9" (holes 1-9) and "back9" (holes 10-18). Geometry stays empty: draw it in
the mapper (`?course=<id>`). Stdlib only.
"""
import json
import sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent


def load_spec(path):
    spec = json.loads(Path(path).read_text())
    holes = sorted(spec["holes"], key=lambda h: h["number"])
    numbers = [h["number"] for h in holes]
    assert numbers == list(range(1, len(holes) + 1)), "holes must be numbered 1..N"
    assert len(holes) in (9, 18), "9 or 18 holes"
    assert sorted(h["strokeIndex"] for h in holes) == list(range(1, len(holes) + 1)), "stroke index must be 1..N once each"
    tee_sets = spec.get("teeSets") or []
    if tee_sets:
        ids = [t["id"] for t in tee_sets]
        assert len(set(ids)) == len(ids), "tee set ids must be unique"
        default = spec.get("defaultTee") or ids[0]
        assert default in ids, "defaultTee must be one of the tee sets"
        for h in holes:
            assert isinstance(h["meters"], dict), f"hole {h['number']}: meters must be per tee set"
            missing = [i for i in ids if i not in h["meters"]]
            assert not missing, f"hole {h['number']}: no length for {missing}"
    else:
        for h in holes:
            assert isinstance(h["meters"], int), f"hole {h['number']}: meters must be a number"
        default = None
    return spec, holes, tee_sets, default


def build_course(spec, holes, tee_sets, default, version, center):
    tee_name = spec.get("teeName", "Tee")
    physical = int(spec.get("physicalHoleCount") or len(holes))
    if physical < len(holes):
        # Nine physical holes played twice (Ataşehir, Riva): hole n and n + 9 share a physical hole and use the
        # front and back tee point of it.
        assert len(holes) == 2 * physical, "a repeated course needs exactly two rounds of the physical holes"

        def phys(n):
            return (n - 1) % physical + 1

        def tee_id(n):
            return f"{phys(n)}-{'front' if n <= physical else 'back'}"

        tees = [{"id": f"{p}-{side}", "physicalHole": p, "name": "Ön 9" if side == "front" else "Arka 9"}
                for side in ("front", "back") for p in range(1, physical + 1)]
        tees.sort(key=lambda t: (t["id"].endswith("back"), t["physicalHole"]))
    else:
        def phys(n):
            return n

        def tee_id(n):
            return f"{n}-main"

        tees = [{"id": f"{h['number']}-main", "physicalHole": h["number"], "name": tee_name} for h in holes]

    def layout_hole(h):
        entry = {
            "number": h["number"], "physicalHole": phys(h["number"]), "teeId": tee_id(h["number"]),
            "par": h["par"], "strokeIndex": h["strokeIndex"],
            "meters": h["meters"][default] if tee_sets else h["meters"],
        }
        if tee_sets:
            entry["metersByTee"] = {t["id"]: h["meters"][t["id"]] for t in tee_sets}
        return entry

    layouts = [{"id": str(len(holes)), "name": f"{len(holes)} Delik", "holes": [layout_hole(h) for h in holes]}]
    if len(holes) == 18:
        layouts.append({"id": "front9", "name": "Ön 9", "holes": [layout_hole(h) for h in holes[:9]]})
        layouts.append({"id": "back9", "name": "Arka 9", "holes": [layout_hole(h) for h in holes[9:]]})
    course = {
        "id": spec["id"], "name": spec["name"], "version": version, "center": center,
        "physicalHoleCount": physical, "tees": tees, "layouts": layouts,
    }
    if tee_sets:
        course["teeSets"] = [
            {"id": t["id"], "name": t["name"], "color": t["color"], "men": t.get("men"), "women": t.get("women")}
            for t in tee_sets
        ]
        course["defaultTeeSet"] = default
    return course


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    force = "--force" in sys.argv
    meta_only = "--meta-only" in sys.argv
    if len(args) != 1:
        print(__doc__)
        return 2
    spec, holes, tee_sets, default = load_spec(args[0])

    out = root / "data" / "courses" / spec["id"]
    course_path = out / "course.json"
    geojson_path = out / "holes.geojson"
    version, center = 1, spec.get("center")
    if course_path.exists():
        if not (force or meta_only):
            print(f"{out} exists; pass --force (or --meta-only) to rewrite course.json")
            return 1
        existing = json.loads(course_path.read_text())
        version = int(existing.get("version", 0)) + 1
        center = existing.get("center") or center
    elif meta_only:
        print(f"{out} does not exist; --meta-only needs an existing course")
        return 1

    out.mkdir(parents=True, exist_ok=True)
    course = build_course(spec, holes, tee_sets, default, version, center)
    course_path.write_text(json.dumps(course, indent=2, ensure_ascii=False) + "\n")
    created_geojson = not geojson_path.exists()
    if created_geojson:
        geojson_path.write_text(json.dumps({"type": "FeatureCollection", "features": []}, indent=2) + "\n")
    sets = f", tee sets {[t['id'] for t in tee_sets]}" if tee_sets else ""
    print(
        f"wrote {course_path.relative_to(root)} v{version}: {len(holes)} holes, par {sum(h['par'] for h in holes)}"
        f"{sets}; holes.geojson {'created (empty)' if created_geojson else 'left untouched'}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
