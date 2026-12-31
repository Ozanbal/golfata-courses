"""Which hole lines belong to which unmapped course, and whether the result is good enough to publish.

The rules are those of the publish rounds of 28 Dec 2026 (rounds 3 and 4): card courses must agree with the card's
pars, lengths must be plausible, the holes must sit where the course is listed, an outline with another name or greens
already used by a mapped course hold the find back. Data: (c) OpenStreetMap contributors, ODbL.
"""
import collections
import copy
import difflib
import json
import math
import re
import unicodedata

import import_auto as ia

TAGS = ("golf:course:name", "course:name", "golf:course", "course")
STOP = {"golf", "club", "course", "country", "the", "gc", "cc", "links", "and", "resort", "at", "of", "golfclub",
        "golfbaan", "golfpark", "golfklubb", "golfklubben", "golfklubi", "g", "c", "park"}
LABEL_STOP = {"course", "golf", "the", "club", "nine", "コース", "코스"}
TOLERANCE = {"bunker": .5, "fairway": .5, "water": .5, "boundary": .5}  # metres, outline simplification


def kind(entry):
    if not entry.get("available", True):
        return "name"
    return "card" if entry.get("scorecardOnly") else "map"


def metres(a, b):
    """Distance between two (lon, lat) points."""
    return math.hypot((a[0] - b[0]) * 111320 * math.cos(math.radians(a[1])), (a[1] - b[1]) * 110574)


class Grid:
    """Points or boxes bucketed in cells of `size` degrees."""

    def __init__(self, size=0.02):
        self.size, self.cells = size, collections.defaultdict(list)

    def cell(self, lon, lat):
        return (int(lat // self.size), int(lon // self.size))

    def add(self, point, item):
        self.cells[self.cell(*point)].append((point, item))

    def add_box(self, box, item):
        lo0, la0, lo1, la1 = box
        for y in range(int(la0 // self.size), int(la1 // self.size) + 1):
            for x in range(int(lo0 // self.size), int(lo1 // self.size) + 1):
                self.cells[(y, x)].append((None, item))

    def near(self, point, radius):
        """(distance, item) of the points within `radius` metres."""
        y, x = self.cell(*point)
        ry = int(radius / (self.size * 110574)) + 1
        rx = int(radius / (self.size * 111320 * max(math.cos(math.radians(point[1])), .2))) + 1
        for i in range(y - ry, y + ry + 1):
            for j in range(x - rx, x + rx + 1):
                for p, item in self.cells.get((i, j), ()):
                    d = metres(point, p)
                    if d <= radius:
                        yield d, item

    def at(self, point):
        return [item for _, item in self.cells.get(self.cell(*point), ())]


def green_points(course_file):
    """(lon, lat) of every green of a store course file."""
    out = []
    for f in course_file["geometry"]["features"]:
        k, g = f["properties"]["kind"], f.get("geometry")
        if k not in ("green", "greenCenter") or not g:
            continue
        if g["type"] == "Point":
            out.append(tuple(g["coordinates"]))
        elif g["type"] == "Polygon":
            r = g["coordinates"][0]
            out.append((sum(p[0] for p in r) / len(r), sum(p[1] for p in r) / len(r)))
    return out


def words(s):
    s = unicodedata.normalize("NFKC", s).lower()
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    for j in ("カントリークラブ", "カントリー倶楽部", "ゴルフクラブ", "ゴルフ倶楽部", "ゴルフ場", "ゴルフコース",
              "골프클럽", "컨트리클럽", "골프장"):
        s = s.replace(j, " ")
    return [w for w in re.split(r"[\W_]+", s) if w and w not in STOP]


def similar(a, b):
    x, y = words(a), words(b)
    if not x or not y:
        return a.lower() == b.lower()
    j, k = "".join(x), "".join(y)
    return bool(set(x) & set(y)) or j in k or k in j or difflib.SequenceMatcher(None, j, k).ratio() > .6


def label_words(s):
    return {w for w in re.split(r"[\W_]+", s.lower().replace("コース", " ").replace("코스", " "))
            if w and w not in LABEL_STOP}


def par(h):
    p = h["tags"].get("par")
    return p if p in ("3", "4", "5", "6") else None


def parse(h):
    """(course label or None, hole number or None) from the tags of a golf=hole way."""
    t = h["tags"]
    label = next((t[x].strip() for x in TAGS if t.get(x, "").strip()), None)
    ref, num = t.get("ref", "").strip(), None
    m = re.fullmatch(r"(?:(?:hole|no\.?)\s*#?\s*)?0*(\d{1,2})(?:\s*[;/,&+]\s*\d{1,2})*", ref, re.I)
    if m:
        num = int(m.group(1))
    else:
        m = re.fullmatch(r"([^\W\d_][^\d]{0,20}?)\s*[-_ .#]*\s*0*(\d{1,2})", ref)
        if m:
            num = int(m.group(2))
            prefix = m.group(1).strip(" -_.#")
            if prefix.lower() not in ("hole", "no", "h"):
                label = label or prefix
        elif not ref:
            m = re.fullmatch(r"(?:hole\s*#?\s*)0*(\d{1,2})", t.get("name", "").strip(), re.I)
            if m:
                num = int(m.group(1))
    if num is not None and not 1 <= num <= 54:
        num = None
    return label, num


def length(h):
    return sum(metres(a, b) for a, b in zip(h["geometry"], h["geometry"][1:]))


class Region:
    """The golf objects of one extract, indexed."""

    def __init__(self, holes, greens, shapes, polygons):
        self.H = holes
        self.green_grid = Grid()
        for g in greens:
            self.green_grid.add(g, g)
        self.shape_grid = Grid()
        for s in shapes:
            r = s["ring"]
            s["c"] = (sum(p[0] for p in r) / len(r), sum(p[1] for p in r) / len(r))
            self.shape_grid.add(s["c"], s)
        self.poly_grid = Grid()
        for p in polygons:
            lons, lats = [q[0] for r in p["rings"] for q in r], [q[1] for r in p["rings"] for q in r]
            p["bb"] = (min(lons), min(lats), max(lons), max(lats))
            p["area"] = (p["bb"][2] - p["bb"][0]) * (p["bb"][3] - p["bb"][1])
            self.poly_grid.add_box(p["bb"], p)
        self.polygons = {p["id"]: p for p in polygons}

    def outlines(self, point):
        return [p for p in self.poly_grid.at(point) if any(ia.inside(point, r) for r in p["rings"])]

    def green_at(self, point):
        return next(self.green_grid.near(point, 40), None) is not None

    def oriented(self, h):
        g = h["geometry"]
        a, b = self.green_at(g[0]), self.green_at(g[-1])
        return (g[::-1], True) if a and not b else (g, b)

    # ---------- matching (round 4, match4.py) ----------
    def candidates(self, index, mapped_greens):
        """({course id: [[hole way id]]}, {course id: moved (lon, lat)}) for the courses without a map."""
        byid = {c["id"]: c for c in index}
        entries = Grid()
        for c in index:
            entries.add((c["longitude"], c["latitude"]), c)

        def on_mapped(g, radius):
            return any(next(mapped_greens.near(e, radius), None) for e in (g[0], g[-1]))

        free, bypoly = collections.defaultdict(list), collections.defaultdict(list)
        for h in self.H.values():
            g = h["geometry"]
            mid = ((g[0][0] + g[-1][0]) / 2, (g[0][1] + g[-1][1]) / 2)
            if not on_mapped(g, 40):
                ents = sorted((t for t in entries.near(mid, 1800) if kind(t[1]) != "map"), key=lambda t: t[0])
                if ents:
                    free[ents[0][1]["id"]].append(h["id"])
            if not on_mapped(g, 25):
                hits = self.outlines(mid)
                if hits:
                    bypoly[min(hits, key=lambda p: p["area"])["id"]].append(h["id"])
        polyent = collections.defaultdict(list)
        for c in index:
            hits = self.outlines((c["longitude"], c["latitude"]))
            if hits:
                polyent[min(hits, key=lambda p: p["area"])["id"]].append(c["id"])

        cands, moved = collections.defaultdict(list), {}
        for k, v in free.items():
            cands[k].append(v)
        for pid, ids in bypoly.items():
            ents = polyent.get(pid, [])
            if len(ents) != 1:
                named = [x for x in ents if kind(byid[x]) != "map"
                         and any(similar(byid[x]["name"], n) for n in self.polygons[pid]["names"])]
                ents = named[:1] if named and not any(kind(byid[x]) == "map" for x in ents) else []
            if len(ents) != 1 or kind(byid[ents[0]]) == "map":
                continue
            cands[ents[0]].insert(0, ids)

        # a listed position a few kilometres off: the same name on exactly one course outline nearby
        def key(s):
            return "".join(sorted(words(s)))

        named = collections.defaultdict(list)
        for pid in bypoly:
            if polyent.get(pid):
                continue
            for n in self.polygons[pid]["names"]:
                if len(key(n)) >= 4:
                    named[key(n)].append(pid)
        for c in index:
            if kind(c) == "map" or c["id"] in cands:
                continue
            hits = set()
            for pid in named.get(key(c["name"]), ()):
                b = self.polygons[pid]["bb"]
                if metres((c["longitude"], c["latitude"]), ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)) <= 12000:
                    hits.add(pid)
            if len(hits) == 1:
                pid = hits.pop()
                b = self.polygons[pid]["bb"]
                cands[c["id"]].append(bypoly[pid])
                moved[c["id"]] = [round((b[1] + b[3]) / 2, 6), round((b[0] + b[2]) / 2, 6)]  # lat, lon
        return cands, moved

    # ---------- selection (round 4, select4.py) ----------
    def direction_ok(self, chain):
        lines = [self.oriented(h) for h in chain]
        if all(sure for _, sure in lines):
            return True
        f = sum(metres(a[0][-1], b[0][0]) for a, b in zip(lines, lines[1:]))
        r = sum(metres(a[0][0], b[0][-1]) for a, b in zip(lines, lines[1:]))
        return f < 0.7 * r and f / max(1, len(lines) - 1) < 250

    def one_per_green(self, items):
        """Alternative tee lines of one hole (same label and number, same green end): keep the longest."""
        out = []
        for h, lab, n in sorted(items, key=lambda x: -length(x[0])):
            e = self.oriented(h)[0][-1]
            if any(m == n and l == lab and metres(e, self.oriented(o)[0][-1]) < 30 for o, l, m in out):
                continue
            g = h["geometry"]
            if any(min(metres(g[0], o["geometry"][0]) + metres(g[-1], o["geometry"][-1]),
                       metres(g[0], o["geometry"][-1]) + metres(g[-1], o["geometry"][0])) < 25 for o, _, _ in out):
                continue
            out.append((h, lab, n))
        return out

    def chains(self, items):
        """Several courses without labels: from every hole 1 walk to the nearest next number; give up when unclear."""
        by = collections.defaultdict(list)
        for h, _, n in items:
            by[n].append(h)
        if 1 not in by or len(by[1]) < 2:
            return None
        used, out = set(), []
        for first in by[1]:
            chain = [(first, 1)]
            used.add(first["id"])
            for k in range(2, 19):
                end = self.oriented(chain[-1][0])[0][-1]
                opts = sorted(((metres(end, self.oriented(h)[0][0]), h["id"], h) for h in by.get(k, ())
                               if h["id"] not in used), key=lambda t: t[:2])
                if not opts or opts[0][0] > 300:
                    break
                if len(opts) > 1 and opts[1][0] < max(opts[0][0] * 1.6, opts[0][0] + 60):
                    return None
                chain.append((opts[0][2], k))
                used.add(opts[0][1])
            if len(chain) not in (9, 18):
                return None
            out.append(chain)
        if len(used) < len(items) * 0.95 or len(out) < 2:
            return None
        return out

    def layouts_of(self, items, why):
        """[(label or None, [(way, number)])]: every course on the site that is complete on its own."""
        groups = collections.defaultdict(list)
        for x in items:
            groups[x[1]].append(x)
        out = []
        for lab, g in groups.items():
            nums = collections.Counter(n for _, _, n in g)
            n = len(nums)
            if max(nums.values()) == 1:
                order = sorted(((h, k) for h, _, k in g), key=lambda x: x[1])
                lo = min(nums)
                if sorted(nums) != list(range(lo, lo + n)):
                    continue
                if lo == 1 and n in (9, 18):
                    out.append((lab, order))
                elif lo in (10, 19, 28) and n == 9 and lab is not None:
                    out.append((lab, order))
                elif lo == 1 and n in (27, 36):
                    out += [(None, order[i:i + 9]) for i in range(0, n, 9)]
            elif n >= 9:
                chained = self.chains(g)
                if chained:
                    out += [(lab, c) for c in chained]
                else:
                    why.add("cannot split")
        return out

    def partial(self, entry, alts, pars, taken):
        """A card course with most of its holes drawn and every par agreeing."""
        total = len(pars)
        if total not in (9, 18) or entry["holes"] != total:
            return None
        for alt in alts:
            items = [(self.H[i], *parse(self.H[i])) for i in alt if i in self.H and i not in taken]
            items = self.one_per_green([x for x in items if x[2] is not None])
            nums = [n for _, _, n in items]
            if len({l for _, l, _ in items}) != 1 or len(set(nums)) != len(nums) \
                    or len(nums) < (14 if total == 18 else 7) or max(nums) > total:
                continue
            if all(par(h) and int(par(h)) == pars[n] for h, _, n in items):
                return sorted(((h, n) for h, _, n in items), key=lambda x: x[1])
        return None

    def select(self, byid, cands, moved, card_file):
        """({course id: pick}, {course id: reason}). `card_file(id)` returns the store file of a card course."""
        pick, reasons, taken = {}, {}, set()
        for k in sorted(cands, key=lambda k: (-max(map(len, cands[k])), k)):
            e = byid[k]
            card = bool(e.get("scorecardOnly"))
            pars = {h["number"]: h["par"] for h in card_file(k)["meta"]["layouts"][0]["holes"]} if card else None
            reason = "incomplete or unnumbered hole lines"
            for alt in cands[k]:
                items = []
                for i in alt:
                    if i in taken or i not in self.H:
                        continue
                    lab, n = parse(self.H[i])
                    if n is not None:
                        items.append((self.H[i], lab, n))
                if not items:
                    continue
                why = set()
                lays = self.layouts_of(self.one_per_green(items), why)
                if not lays:
                    if why:
                        reason = "several courses, cannot split safely"
                    continue
                good = [(l, c) for l, c in lays if self.direction_ok([h for h, _ in c])]
                if not good:
                    reason = "direction unclear"
                    continue
                named = [(l, c) for l, c in good if l and label_words(l) and label_words(l) <= label_words(e["name"])]
                if named:
                    good = named
                if card:
                    fit = [(l, c) for l, c in good if len(c) == len(pars) == e["holes"]
                           and sum(par(h) is not None and int(par(h)) != pars.get(i)
                                   for i, (h, _) in enumerate(c, 1)) <= 1
                           and (len(good) == 1 or all(par(h) for h, _ in c))]
                    if len(fit) != 1:
                        reason = "card matches no single course"
                        continue
                    good = fit
                total = sum(len(c) for _, c in good)
                if not named and e["holes"] > total:
                    reason = "fewer holes than listed"
                    continue
                if len(good) > 4:
                    reason = "more than four courses"
                    continue
                pick[k] = {"chains": [[(h["id"], n) for h, n in c] for _, c in good], "labels": [l for l, _ in good],
                           "card": card, "move": moved.get(k)}
                taken |= {h["id"] for _, c in good for h, _ in c}
                break
            else:
                part = self.partial(e, cands[k], pars, taken) if card else None
                if part:
                    pick[k] = {"chains": [[(h["id"], n) for h, n in part]], "labels": [None], "card": True,
                               "move": moved.get(k), "partial": True}
                    taken |= {h["id"] for h, _ in part}
                else:
                    reasons[k] = reason
        return pick, reasons

    # ---------- building (round 4, build4.py) ----------
    def build(self, entry, v, card):
        """(index entry, course file) from a pick, or raises Skip. `card` is the store file of a card course."""
        k, e = entry["id"], entry
        chains_ = [[self.H[i] for i, _ in c] for c in v["chains"]]
        number = {i: n for c in v["chains"] for i, n in c}
        if v.get("move"):
            e = {**e, "latitude": v["move"][0], "longitude": v["move"][1]}
        pts = [p for c in chains_ for h in c for p in h["geometry"]]
        lo0, la0 = min(p[0] for p in pts) - .0015, min(p[1] for p in pts) - .001
        lo1, la1 = max(p[0] for p in pts) + .0015, max(p[1] for p in pts) + .001
        y0, x0 = self.shape_grid.cell(lo0, la0)
        y1, x1 = self.shape_grid.cell(lo1, la1)
        local = [s for y in range(y0, y1 + 1) for x in range(x0, x1 + 1) for _, s in self.shape_grid.cells.get((y, x), ())
                 if la0 <= s["c"][1] <= la1 and lo0 <= s["c"][0] <= lo1]
        lon0, lat0 = sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)

        def xy(pt):
            return ia.to_xy(pt[0], pt[1], lon0, lat0)

        greens = [(ia.centroid([xy(p) for p in s["ring"]]), [xy(p) for p in s["ring"]]) for s in local if s["kind"] == "green"]
        tees = [ia.centroid([xy(p) for p in s["ring"]]) for s in local if s["kind"] == "tee"]
        holes, layouts, phys = [], [], 0
        for c in chains_:
            lay = []
            ordered = sorted(c, key=lambda h: number[h["id"]])
            for order, h in ((number[h["id"]] if v.get("partial") else i, h) for i, h in enumerate(ordered, 1)):
                line = [xy(p) for p in self.oriented(h)[0]]
                near = min(greens, key=lambda gr: ia.dist(line[-1], gr[0]), default=None)
                green = near[1] if near and ia.dist(line[-1], near[0]) <= 40 else None
                gc = near[0] if green else line[-1]
                cs = sorted((t for t in tees if ia.dist(t, line[0]) <= 45 and ia.dist(t, gc) > 25),
                            key=lambda t: ia.dist(t, gc))
                tc = cs[len(cs) // 2] if cs else line[0]
                meters = round(ia.dist(tc, gc))
                if not 40 <= meters <= 700:
                    raise Skip("implausible hole length")
                known = par(h) is not None
                phys += 1
                holes.append({"phys": phys, "tee": tc, "green": green, "gc": gc, "line": line, "meters": meters,
                              "par": int(par(h)) if known else ia.estimate_par(meters), "est": not known,
                              "hcp": h["tags"].get("handicap"), "ref": order})
                lay.append(holes[-1])
            layouts.append(lay)
        if sum(h["meters"] for h in holes) < len(holes) * 80:
            raise Skip("too short to be a full course")
        mids = [(sum(p[0] for p in h["line"]) / len(h["line"]), sum(p[1] for p in h["line"]) / len(h["line"]))
                for h in holes]
        cen = (sum(m[0] for m in mids) / len(mids), sum(m[1] for m in mids) / len(mids))
        if max(ia.dist(m, cen) for m in mids) > 2500:
            raise Skip("holes too far apart")
        if any(ia.dist(a["gc"], b["gc"]) < 8 and a["green"] is None
               for i, a in enumerate(holes) for b in holes[i + 1:]):
            raise Skip("two holes end at the same point")
        hit = {}  # per ring: the parts of a multi-part outline are separate pieces of land
        for h in holes:
            m = tuple(ia.lonlat(h["line"][len(h["line"]) // 2], lon0, lat0))
            for p in self.outlines(m):
                for i, r in enumerate(p["rings"]):
                    if ia.inside(m, r):
                        hit.setdefault((p["id"], i), [r, 0])
                        hit[(p["id"], i)][1] += 1
        best = max(hit.values(), key=lambda x: x[1], default=None)
        listed = (e["longitude"], e["latitude"])
        if best and best[1] >= len(holes) * 0.6:
            outline = best[0]
            lons, lats = [q[0] for q in outline], [q[1] for q in outline]
            if not (min(lats) - .003 <= listed[1] <= max(lats) + .003 and min(lons) - .004 <= listed[0] <= max(lons) + .004):
                raise Skip("listed position is away from the holes")
        else:
            if metres(listed, (lon0, lat0)) > 800:
                raise Skip("listed position is away from the holes")
            outline = [(lo0, la0), (lo1, la0), (lo1, la1), (lo0, la1), (lo0, la0)]
        extra = collections.defaultdict(list)
        for s in local:
            if s["kind"] in ("fairway", "bunker", "water"):
                rx = [xy(p) for p in s["ring"]]
                c = ia.centroid(rx)
                near = min(holes, key=lambda h: ia.line_dist(c, h["line"]))
                if ia.line_dist(c, near["line"]) <= 60:
                    extra[near["phys"]].append((s["kind"], rx))
        ring_xy = [xy(p) for p in outline]
        center = dict(zip(("longitude", "latitude"), ia.lonlat(ia.centroid(ring_xy), lon0, lat0)))
        if card:
            meta = copy.deepcopy(card["meta"])
            meta["center"] = center
            measured = {h["ref"]: h["meters"] for h in holes}
            for l in meta["layouts"]:
                for x in l["holes"]:
                    x["meters"] = measured.get(x["number"], x["meters"])
            ids = {x["number"]: (x["physicalHole"], x["teeId"]) for x in meta["layouts"][0]["holes"]}
            num_of = {h["phys"]: ids[h["ref"]] for h in holes}
            si_est = (card["meta"].get("dataSource") or {}).get("strokeIndexEstimated", False)
            meta["dataSource"] = {"name": "OpenStreetMap + OpenGolfAPI (ODbL)", "strokeIndexEstimated": si_est}
        else:
            mlay, si_est, par_est = [], False, []
            for li, lay in enumerate(layouts, 1):
                n = len(lay)
                hc = [h["hcp"] for h in lay]
                if all(x and x.isdigit() for x in hc) and sorted(map(int, hc)) == list(range(1, n + 1)):
                    si = {h["phys"]: int(h["hcp"]) for h in lay}
                else:
                    si = {h["phys"]: i for i, h in enumerate(sorted(lay, key=lambda h: (-h["meters"], h["ref"])), 1)}
                    si_est = True
                par_est += [h["phys"] for h in lay if h["est"]]
                mlay.append({"id": str(n) if len(layouts) == 1 else f"{n}-{li}",
                             "name": f"{n} Delik" if len(layouts) == 1 else layout_name(v["labels"], li, n),
                             "holes": [{"number": h["ref"], "physicalHole": h["phys"], "teeId": f"{h['phys']}-main",
                                        "par": h["par"], "strokeIndex": si[h["phys"]], "meters": h["meters"]}
                                       for h in lay]})
            num_of = {h["phys"]: (h["phys"], f"{h['phys']}-main") for h in holes}
            si_est = si_est or bool(par_est)
            source = {"name": "OpenStreetMap", "strokeIndexEstimated": si_est}
            if par_est:
                source["parEstimated"] = sorted(par_est)
            meta = {"id": k, "name": e["name"], "version": 1, "center": center, "physicalHoleCount": len(holes),
                    "tees": [{"id": f"{i}-main", "physicalHole": i, "name": "Tee"} for i in range(1, len(holes) + 1)],
                    "layouts": mlay, "dataSource": source}
        feats = [{"type": "Feature", "properties": {"kind": "boundary"}, "geometry": ia.poly(ring_xy, lon0, lat0)}]

        def feature(props, geometry):
            feats.append({"type": "Feature", "properties": props, "geometry": geometry})

        for h in holes:
            no, tid = num_of[h["phys"]]
            feature({"kind": "tee", "hole": no, "teeId": tid},
                    {"type": "Point", "coordinates": ia.lonlat(h["tee"], lon0, lat0)})
            if h["green"]:
                feature({"kind": "green", "hole": no}, ia.poly(h["green"], lon0, lat0))
            else:
                feature({"kind": "greenCenter", "hole": no}, {"type": "Point", "coordinates": ia.lonlat(h["gc"], lon0, lat0)})
            for k_, r in extra.get(h["phys"], []):
                feature({"kind": k_, "hole": no}, ia.poly(r, lon0, lat0))
        meta["version"] = entry.get("version", 0) + 1
        body = shrink({"meta": meta, "geometry": {"type": "FeatureCollection", "features": feats}})
        new = {"id": k, "name": e["name"], "region": e["region"], "latitude": e["latitude"], "longitude": e["longitude"],
               "holes": e["holes"] if v.get("partial") else len(holes), "version": meta["version"],
               "bytes": len(dumps(body)), "strokeIndexEstimated": bool(si_est)}
        return new, body

    # ---------- checks that hold a find back (round 4, apply4.py, audit4.py, dup.py) ----------
    def doubt(self, name, course_file, mapped_greens):
        """Why a built course should not be published without a look, or None."""
        layouts = course_file["meta"]["layouts"]
        holes = [h for l in layouts for h in l["holes"]]
        odd = sum((h["par"] == 3 and h["meters"] > 260) or (h["par"] == 4 and not 160 <= h["meters"] <= 500)
                  or (h["par"] == 5 and h["meters"] < 350) for h in holes) / len(holes)
        if odd >= .15:
            return "many lengths do not fit their par"
        if len(layouts) > 4:
            return "more than four layouts"
        greens = green_points(course_file)
        hit, seen = collections.Counter(), {}
        for g in greens:
            for p in self.outlines(g):
                hit[p["id"]] += 1
                seen[p["id"]] = p
        names = [n for i, m in hit.items() if m >= len(greens) * .3 for n in seen[i]["names"]]
        if names and not any(similar(name, n) for n in names):
            return f"the outline is named \"{names[0]}\""
        shared = collections.Counter(o for g in greens for o in {item for _, item in mapped_greens.near(g, 15)})
        for other, n in shared.most_common(1):
            if n >= max(5, .5 * len(greens)):
                return f"same greens as {other}"
        return None


class Skip(Exception):
    pass


def layout_name(labels, li, n):
    """The course's own name in OpenStreetMap when every layout has a short distinct one."""
    clean = [re.sub(r"\s*(golf course|course|コース)\s*$", "", l, flags=re.I).strip() if l else "" for l in labels]
    if all(1 <= len(x) <= 14 and not re.search(r"[a-z]+-[a-z]+-[a-z]+", x) for x in clean) and len(set(clean)) == len(clean):
        return clean[li - 1]
    return f"{n} Delik ({li})"


def dumps(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


def _simplify(pts, kx, ky, tol):
    if len(pts) < 3:
        return pts
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        ax, ay = pts[a][0] * kx, pts[a][1] * ky
        dx, dy = pts[b][0] * kx - ax, pts[b][1] * ky - ay
        sq = dx * dx + dy * dy
        best, at = 0, None
        for i in range(a + 1, b):
            px, py = pts[i][0] * kx - ax, pts[i][1] * ky - ay
            t = max(0, min(1, (px * dx + py * dy) / sq)) if sq else 0
            d = math.hypot(px - t * dx, py - t * dy)
            if d > best:
                best, at = d, i
        if best > tol:
            keep[at] = True
            stack += [(a, at), (at, b)]
    return [p for p, k in zip(pts, keep) if k]


def shrink(data):
    """Simplifies bunker, fairway, water and boundary outlines and rounds coordinates to 6 decimals (in place)."""
    for f in data["geometry"]["features"]:
        g, k = f.get("geometry"), f["properties"]["kind"]
        if not g:
            continue
        if g["type"] == "Point":
            g["coordinates"] = [round(c, 6) for c in g["coordinates"]]
        elif g["type"] == "Polygon":
            lat = g["coordinates"][0][0][1]
            kx, ky = 111320 * math.cos(math.radians(lat)), 110574
            rings = []
            for r in g["coordinates"]:
                tol = TOLERANCE.get(k, 0)
                if tol and len(r) > 4:
                    far = max(range(len(r)), key=lambda i: ((r[i][0] - r[0][0]) * kx) ** 2 + ((r[i][1] - r[0][1]) * ky) ** 2)
                    s = _simplify(r[:far + 1], kx, ky, tol) + _simplify(r[far:], kx, ky, tol)[1:]
                    if len(s) >= 4:
                        r = s
                rings.append([[round(p[0], 6), round(p[1], 6)] for p in r])
            g["coordinates"] = rings
    return data
