#!/usr/bin/env python3
"""Automatic OpenStreetMap -> course folder importer for courses whose OSM data is complete (tier A of coverage.py).

Data: (c) OpenStreetMap contributors, ODbL. Every coordinate written is a vertex or centroid of an OSM shape; the
scorecard numbers are NOT invented, they come from OSM tags or are measured and labelled as such (see below).

Setup:  python3 -m venv venv && venv/bin/pip install osmium
Usage:  venv/bin/python tools/osm/import_auto.py <extract.osm.pbf> <out-dir> [--limit N]

For every leisure=golf_course polygon it takes the golf=hole lines whose centre lies inside it and accepts the course
only when ALL of this holds (otherwise the course is skipped and the reason counted in <out-dir>/report.json):
  * the hole lines carry numeric `ref` 1..N (N = 9 or 18), each ref exactly once, each with a `par` of 3..6
  * every hole has a golf=green polygon within 40 m of one end of its line (the line is turned so it ends there)
  * the course name is present
Course id: the slug of the name; when two courses of the extract share a name, the slug plus the OSM id on both.

Per hole:
  tee      centroid of a golf=tee polygon within 45 m of the other end of the line (several: the median-length one,
           that is the tee people play most); none: that end of the line itself (`teeFromLine` in the sidecar)
  meters   tee -> green centroid, measured (OSM has no card yardage); rounded
  par      the OSM `par` tag
  strokeIndex  the OSM `handicap` tag when all holes have it and it is a permutation of 1..N; otherwise ESTIMATED from the
           measured length (longest = 1, a hole-number tie goes to the lower number) and listed in the sidecar as
           "strokeIndexSource": "estimated-from-length". Net and Stableford scores of such a course are only approximate.
  fairway, bunker and water polygons go to the nearest hole line within 60 m.

Output per course: <out-dir>/<id>/course.json, holes.geojson (same format as data/courses/*), README.md and
osm-import.json (sidecar: OSM id, tag sources, warnings). Nothing is written under data/courses/ by this script.
<out-dir>/names.json lists EVERY named course of the extract (also the skipped ones, with the reason), so the app can
show all names and say "no map data yet" for the ones without a course folder.
"""
import json
import math
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

import osmium

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import new_course  # noqa: E402  (build_course keeps the layout format in one place)

AREA_KINDS = {"green", "tee", "fairway", "bunker", "water_hazard", "lateral_water_hazard"}
GRID = 0.05  # degrees, spatial hash for course lookup
ESTIMATE_PAR = "--estimate-par" in sys.argv  # holes without a par tag get one from the measured length (flagged)


def estimate_par(meters):
    """Par from the measured tee-to-green length: up to 225 m par 3, up to 420 m par 4, longer par 5. An estimate, never a card value."""
    return 3 if meters <= 225 else 4 if meters <= 420 else 5


# ---------- geometry helpers (local metres) ----------
def to_xy(lon, lat, lon0, lat0):
    return ((lon - lon0) * 111320 * math.cos(math.radians(lat0)), (lat - lat0) * 110574)


def centroid(pts):
    """Area centroid of a ring of (x, y); falls back to the vertex mean for degenerate rings."""
    a = list(pts)
    if a[0] != a[-1]:
        a.append(a[0])
    s = cx = cy = 0.0
    for (x0, y0), (x1, y1) in zip(a, a[1:]):
        f = x0 * y1 - x1 * y0
        s += f
        cx += (x0 + x1) * f
        cy += (y0 + y1) * f
    if abs(s) < 1e-9:
        return (sum(x for x, _ in a) / len(a), sum(y for _, y in a) / len(a))
    return (cx / (3 * s), cy / (3 * s))


def inside(p, poly):
    c = False
    for (x0, y0), (x1, y1) in zip(poly, poly[1:] + poly[:1]):
        if (y0 > p[1]) != (y1 > p[1]) and p[0] < (x1 - x0) * (p[1] - y0) / (y1 - y0) + x0:
            c = not c
    return c


def seg_dist(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = max(0, min(1, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy or 1)))
    return math.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy))


def line_dist(p, line):
    return min(seg_dist(p, a, b) for a, b in zip(line, line[1:]))


def dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def slug(name):
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-") or "course"


# ---------- reading the extract ----------
class Collector(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.courses = []  # {id, name, ring[(lon,lat)], tags}
        self.shapes = []  # {kind, ring|line [(lon,lat)], tags}

    @staticmethod
    def _ring(a):
        best = None
        for ring in a.outer_rings():
            pts = [(n.lon, n.lat) for n in ring]
            if best is None or len(pts) > len(best):
                best = pts
        return best

    def area(self, a):
        t = a.tags
        if t.get("leisure") == "golf_course":
            ring = self._ring(a)
            if ring and len(ring) >= 4:
                self.courses.append({"id": ("w" if a.from_way() else "r") + str(a.orig_id()),
                                     "name": t.get("name", ""), "ring": ring, "tags": {k: v for k, v in t}})
        elif t.get("golf") in AREA_KINDS:
            ring = self._ring(a)
            if ring and len(ring) >= 4:
                kind = "water" if t["golf"].endswith("water_hazard") else t["golf"]
                self.shapes.append({"kind": kind, "ring": ring, "tags": {}})

    def way(self, w):
        if w.tags.get("golf") == "hole":
            pts = [(n.lon, n.lat) for n in w.nodes if n.location.valid()]
            if len(pts) >= 2:
                self.shapes.append({"kind": "hole", "line": pts,
                                    "tags": {k: w.tags.get(k) for k in ("ref", "par", "handicap", "name") if w.tags.get(k)}})


# ---------- per course ----------
class Skip(Exception):
    pass


def build(course, shapes):
    lon0 = sum(p[0] for p in course["ring"]) / len(course["ring"])
    lat0 = sum(p[1] for p in course["ring"]) / len(course["ring"])

    def P(pt):
        return to_xy(pt[0], pt[1], lon0, lat0)

    holes_in = [s for s in shapes if s["kind"] == "hole"]
    if not holes_in:
        raise Skip("no hole lines")
    refs = []
    for h in holes_in:
        r = h["tags"].get("ref", "")
        if not r.isdigit():
            raise Skip("hole line without numeric ref")
        refs.append(int(r))
    n = len(refs)
    if n not in (9, 18) or sorted(refs) != list(range(1, n + 1)):
        raise Skip(f"refs are not 1..9 or 1..18 once each: {len(refs)} lines, {len(set(refs))} distinct, max {max(refs)}")
    for h in holes_in:
        par = h["tags"].get("par", "")
        if (not par.isdigit() or not 3 <= int(par) <= 6) and not ESTIMATE_PAR:
            raise Skip("hole line without par 3..6")

    greens, tees = [], []
    for s in shapes:
        if s["kind"] in ("green", "tee"):
            ring_xy = [P(p) for p in s["ring"]]
            (greens if s["kind"] == "green" else tees).append((centroid(ring_xy), ring_xy, s))

    out_holes = []
    for h in sorted(holes_in, key=lambda x: int(x["tags"]["ref"])):
        line = [P(p) for p in h["line"]]
        num = int(h["tags"]["ref"])
        # which end has a green
        best = None
        for end, other in ((line[-1], line[0]), (line[0], line[-1])):
            for gc, gring, _ in greens:
                d = dist(end, gc)
                if d <= 40 and (best is None or d < best[0]):
                    best = (d, gc, gring, other, end is line[0])
        if best is None:
            raise Skip(f"hole {num}: no green within 40 m of the line ends")
        _, gc, gring, start, reversed_line = best
        if reversed_line:
            line = line[::-1]
        cands = sorted(((dist(tc, gc), tc, tring) for tc, tring, _ in tees if dist(tc, start) <= 45), key=lambda x: x[0])
        tee_from_line = not cands
        if cands:
            _, tc, tring = cands[len(cands) // 2]
        else:
            tc, tring = start, None
        meters = round(dist(tc, gc))
        if not 25 <= meters <= 700:
            raise Skip(f"hole {num}: measured length {meters} m is implausible")
        par_tag = h["tags"].get("par", "")
        par_ok = par_tag.isdigit() and 3 <= int(par_tag) <= 6
        out_holes.append({"number": num, "par": int(par_tag) if par_ok else estimate_par(meters), "parEstimated": not par_ok,
                          "meters": meters, "tee": tc, "green": gring,
                          "greenCentre": gc, "line": line, "handicap": h["tags"].get("handicap"),
                          "teeFromLine": tee_from_line, "teeCount": len(cands)})

    par_est = [h["number"] for h in out_holes if h["parEstimated"]]
    # stroke index
    hcp = [h["handicap"] for h in out_holes]
    source = "osm-handicap-tag"
    if all(v and v.isdigit() for v in hcp) and sorted(int(v) for v in hcp) == list(range(1, n + 1)):
        for h in out_holes:
            h["strokeIndex"] = int(h["handicap"])
    else:
        source = "estimated-from-length"
        order = sorted(out_holes, key=lambda h: (-h["meters"], h["number"]))
        for i, h in enumerate(order, 1):
            h["strokeIndex"] = i

    # hazards to nearest hole line
    extra = defaultdict(list)
    for s in shapes:
        if s["kind"] in ("fairway", "bunker", "water"):
            ring_xy = [P(p) for p in s["ring"]]
            c = centroid(ring_xy)
            near = min(out_holes, key=lambda h: line_dist(c, h["line"]))
            if line_dist(c, near["line"]) <= 60:
                extra[near["number"]].append((s["kind"], ring_xy))

    return lon0, lat0, out_holes, extra, source


def lonlat(p, lon0, lat0):
    return [round(lon0 + p[0] / (111320 * math.cos(math.radians(lat0))), 7), round(lat0 + p[1] / 110574, 7)]


def poly(ring_xy, lon0, lat0):
    pts = [lonlat(p, lon0, lat0) for p in ring_xy]
    if pts[0] != pts[-1]:
        pts.append(pts[0])
    return {"type": "Polygon", "coordinates": [pts]}


def write_course(out_dir, cid, course, lon0, lat0, holes, extra, source):
    n = len(holes)
    spec = {"id": cid, "name": course["name"], "teeName": "Tee",
            "holes": [{"number": h["number"], "par": h["par"], "strokeIndex": h["strokeIndex"], "meters": h["meters"]} for h in holes]}
    ring_xy = [to_xy(p[0], p[1], lon0, lat0) for p in course["ring"]]
    cx, cy = centroid(ring_xy)
    center = dict(zip(("longitude", "latitude"), lonlat((cx, cy), lon0, lat0)))
    cj = new_course.build_course(spec, spec["holes"], [], None, 1, center)
    par_est = [h["number"] for h in holes if h.get("parEstimated")]
    # par estimated => the app's existing "approximate net and Stableford" note must show too
    cj["dataSource"] = {"name": "OpenStreetMap", "strokeIndexEstimated": source == "estimated-from-length" or bool(par_est)}
    if par_est:
        cj["dataSource"]["parEstimated"] = par_est
    feats = [{"type": "Feature", "properties": {"kind": "boundary"}, "geometry": poly(ring_xy, lon0, lat0)}]
    for h in holes:
        no = h["number"]
        feats.append({"type": "Feature", "properties": {"kind": "tee", "hole": no, "teeId": f"{no}-main"},
                      "geometry": {"type": "Point", "coordinates": lonlat(h["tee"], lon0, lat0)}})
        feats.append({"type": "Feature", "properties": {"kind": "green", "hole": no}, "geometry": poly(h["green"], lon0, lat0)})
        for kind, r in extra.get(no, []):
            feats.append({"type": "Feature", "properties": {"kind": kind, "hole": no}, "geometry": poly(r, lon0, lat0)})
    d = out_dir / cid
    d.mkdir(parents=True, exist_ok=True)
    (d / "course.json").write_text(json.dumps(cj, indent=2, ensure_ascii=False) + "\n")
    (d / "holes.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": feats}, ensure_ascii=False) + "\n")
    (d / "README.md").write_text(
        f"# {course['name']}\n\nGeometry and par: (c) OpenStreetMap contributors, ODbL (https://www.openstreetmap.org/copyright), "
        f"OSM id `{course['id']}`.\nImported automatically by `tools/osm/import_auto.py`. Hole lengths are measured tee to green centre, "
        f"not card yardages. Stroke index: {source}.\n")
    (d / "osm-import.json").write_text(json.dumps({
        "osmId": course["id"], "strokeIndexSource": source, "metersSource": "measured-tee-to-green-centre",
        "parEstimatedHoles": [h["number"] for h in holes if h.get("parEstimated")],
        "holesWithoutTeePolygon": [h["number"] for h in holes if h["teeFromLine"]],
        "holesWithSeveralTees": {h["number"]: h["teeCount"] for h in holes if h["teeCount"] > 1},
        "holes": n}, indent=1) + "\n")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) != 2:
        raise SystemExit(__doc__)
    limit = int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else None
    src, out_dir = args[0], Path(args[1])
    out_dir.mkdir(parents=True, exist_ok=True)

    h = Collector()
    h.apply_file(src, locations=True, idx="flex_mem")

    # courses -> grid; smallest polygon wins
    courses = [c for c in h.courses if c["name"]]
    for c in courses:
        lons, lats = [p[0] for p in c["ring"]], [p[1] for p in c["ring"]]
        c["bb"] = (min(lats), min(lons), max(lats), max(lons))
        c["area"] = (c["bb"][2] - c["bb"][0]) * (c["bb"][3] - c["bb"][1])
    grid = defaultdict(list)
    for i, c in enumerate(courses):
        b = c["bb"]
        for gy in range(int(b[0] // GRID), int(b[2] // GRID) + 1):
            for gx in range(int(b[1] // GRID), int(b[3] // GRID) + 1):
                grid[(gy, gx)].append(i)
    members = defaultdict(list)
    for s in h.shapes:
        pts = s["line"] if "line" in s else s["ring"]
        lon, lat = sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)
        for i in sorted(grid.get((int(lat // GRID), int(lon // GRID)), []), key=lambda i: courses[i]["area"]):
            c = courses[i]
            if c["bb"][0] <= lat <= c["bb"][2] and c["bb"][1] <= lon <= c["bb"][3] and inside((lon, lat), c["ring"]):
                members[i].append(s)
                break

    reasons, ok, names = Counter(), 0, []
    # The id does not depend on the order of the courses: a name that two courses share gets the OSM id on both.
    slug_count = Counter(slug(c["name"]) for c in courses)

    def course_id(c):
        base = slug(c["name"])
        return base if slug_count[base] == 1 else f"{base}-{c['id']}"

    def name_entry(c, cid, reason):
        lon = sum(p[0] for p in c["ring"]) / len(c["ring"])
        lat = sum(p[1] for p in c["ring"]) / len(c["ring"])
        tagged = c["tags"].get("holes", "")
        return {"id": cid, "name": c["name"], "latitude": round(lat, 6), "longitude": round(lon, 6),
                "holes": int(tagged) if tagged.isdigit() else 0, "osmId": c["id"], "reason": reason}

    for i, c in enumerate(courses):
        shapes = members.get(i)
        if not shapes:
            reasons["no golf shapes inside"] += 1
            names.append(name_entry(c, course_id(c), "no golf shapes inside"))
            continue
        try:
            lon0, lat0, holes, extra, source = build(c, shapes)
        except Skip as e:
            reasons[re.sub(r"hole \d+", "hole N", re.sub(r"\d+ m", "X", str(e)))] += 1
            names.append(name_entry(c, course_id(c), str(e)))
            continue
        cid = course_id(c)
        names.append(name_entry(c, cid, ""))
        write_course(out_dir, cid, c, lon0, lat0, holes, extra, source)
        ok += 1
        reasons["OK, stroke index from " + source] += 1
        if limit and ok >= limit:
            break

    (out_dir / "names.json").write_text(json.dumps(names, ensure_ascii=False, indent=0) + "\n")
    (out_dir / "report.json").write_text(json.dumps({"source": src, "courses": len(courses), "imported": ok,
                                                      "reasons": reasons.most_common()}, indent=1) + "\n")
    print(f"{src}: {len(courses)} named courses, {ok} imported -> {out_dir}")
    for r, n in reasons.most_common():
        print(f"  {n:5d}  {r}")


if __name__ == "__main__":
    main()
