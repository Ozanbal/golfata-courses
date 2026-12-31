#!/usr/bin/env python3
"""Regular look in OpenStreetMap for the courses of the store that have no map yet.

Data: (c) OpenStreetMap contributors, ODbL. No Overpass: the job downloads Geofabrik's daily extracts, a few per run,
the regions whose unmapped courses were checked longest ago first. It never pushes and never changes the store
unless `apply` is run.

  scan.py run <store-dir> <state-dir> [--budget-mb 1500] [--max-regions N] [--region ID ...] [--pbf FILE]
      Reads the store (index.json, courses/), checks one batch (best known courses first, see popularity.py) and writes
        <state-dir>/state.json          last check date per course and per region
        <state-dir>/pending/            finds to be published (index entries in entries.json, files in courses/)
        <state-dir>/held/               finds a quality check holds back (same layout, plus the reason)
        <state-dir>/summary.md          what this run did
        <state-dir>/status.json         the same in numbers, for the owner's dashboard
      Running it again continues with the next batch; finished regions are saved one by one.

  scan.py apply <store-dir> <state-dir> [--repo-mb N]
      Copies the pending finds into a golfata-courses checkout, best known first, up to the size limit; what does not
      fit stays pending. Commit and push are the caller's (the workflow).

Setup: pip install osmium==4.4.0
"""
import argparse
import datetime
import json
import math
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent.parent))

import popularity  # noqa: E402
import quality  # noqa: E402

USER_AGENT = "golf-course-coverage-check/1.0"  # generic on purpose: no personal details
REGIONS_URL = "https://download.geofabrik.de/index-v1.json"
SIZE_LIMIT = 900_000_000  # GitHub Pages allows about 1 GB per site; stop well before it
REPO_LIMIT_MB = 900  # GitHub recommends a repository below 1 GB, history included
FULL_PASS_DAYS = 9  # 52.5 GB of extracts at four runs of 1.5 GB a day (31 Dec 2026)


def read_json(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(quality.dumps(data))
    tmp.replace(path)


def published_bytes(store):
    return sum(f.stat().st_size for f in store.rglob("*") if f.is_file() and ".git" not in f.relative_to(store).parts)


def curl(url, *args):
    """curl with retries; the file is only trusted when the server said 200."""
    for attempt in range(3):
        r = subprocess.run(["curl", "-sSfL", "-A", USER_AGENT, "-m", "1800", *args, url], capture_output=True, text=True)
        if r.returncode == 0:
            return r.stdout
        print(f"  download failed ({r.stderr.strip()[:100]}), attempt {attempt + 1}", flush=True)
        time.sleep(60 * (attempt + 1))
    raise RuntimeError(f"cannot download {url}")


# ---------- Geofabrik regions ----------
def regions(cache):
    """[(area, id, rings, url)], smallest first, so the first hit is the most local extract."""
    if not cache.exists() or time.time() - cache.stat().st_mtime > 7 * 86400:
        cache.parent.mkdir(parents=True, exist_ok=True)
        curl(REGIONS_URL, "-o", str(cache))
    out = []
    for f in json.loads(cache.read_text())["features"]:
        g, urls = f.get("geometry"), f["properties"]["urls"]
        if not g or "pbf" not in urls:
            continue
        rings = [p[0] for p in (g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]])]
        area = sum(abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(r, r[1:] + r[:1]))) / 2 for r in rings)
        out.append((area, f["properties"]["id"], rings, urls["pbf"]))
    return sorted(out)


def region_of(entry, table):
    point = (entry["longitude"], entry["latitude"])
    for _, rid, rings, url in table:
        if any(quality.ia.inside(point, r) for r in rings):
            return rid, url
    return None, None


def order(by_region, checked, scores):
    """Regions, the one with the longest unchecked course first; among those, the best known courses first."""
    def key(r):
        ids = by_region[r]
        known = sum(v for v in (scores.get(i, 0) for i in ids) if v >= 30)  # 30: has several wiki pages
        return (min(checked.get(i, "") for i in ids), -known, -sum(scores.get(i, 0) for i in ids), -len(ids), r)

    return sorted(by_region, key=key)


DAY_TOTALS = ("checked", "found", "held", "new", "published")


def add_to_day(status, today, **counts):
    """The counts of status.json are totals of the day: several runs add up, a new day starts from zero."""
    if status.get("day") != today:
        status.update({k: 0 for k in DAY_TOTALS}, popular=[], day=today)
    for k, v in counts.items():
        status[k] = status.get(k, 0) + v
    return status


def write_status(state_dir, store, counts, **changes):
    """status.json: a few numbers about the last run and the day so far (under 4 KB)."""
    index = json.loads((store / "index.json").read_text())["courses"]
    status = read_json(state_dir / "status.json", {})
    add_to_day(status, datetime.date.today().isoformat(), **counts)
    status.update(changes)
    status.update(mapped=sum(quality.kind(c) == "map" for c in index), total=len(index),
                  storeMB=round(published_bytes(store) / 1e6), limitMB=round(SIZE_LIMIT / 1e6),
                  lastRun=datetime.datetime.now().replace(microsecond=0).isoformat())
    write_json(state_dir / "status.json", status)


def size_mb(url, cache):
    if url not in cache:
        head = curl(url, "-I")
        lengths = [int(line.split(":")[1]) for line in head.splitlines() if line.lower().startswith("content-length:")]
        cache[url] = round(lengths[-1] / 1e6)
    return cache[url]


# ---------- one region ----------
def mapped_greens(store, index, box):
    grid = quality.Grid()
    for c in index:
        if quality.kind(c) != "map" or not (box[0] <= c["longitude"] <= box[2] and box[1] <= c["latitude"] <= box[3]):
            continue
        for g in quality.green_points(json.loads((store / "courses" / f"{c['id']}.json").read_text())):
            grid.add(g, c["id"])
    return grid


def check_region(store, index, ids, pbf):
    """({id: (entry, file)} finds, {id: (entry, file, reason)} held, {id: reason} nothing usable)."""
    import extract

    region = quality.Region(*extract.read(pbf))
    byid = {c["id"]: c for c in index}
    lons = [byid[i]["longitude"] for i in ids]
    lats = [byid[i]["latitude"] for i in ids]
    box = (min(lons) - .5, min(lats) - .5, max(lons) + .5, max(lats) + .5)
    near = [c for c in index if box[0] <= c["longitude"] <= box[2] and box[1] <= c["latitude"] <= box[3]]
    greens = mapped_greens(store, near, box)

    def card_file(k):
        return json.loads((store / "courses" / f"{k}.json").read_text())

    cands, moved = region.candidates(near, greens)
    cands = {k: v for k, v in cands.items() if k in ids}
    pick, reasons = region.select(byid, cands, moved, card_file)
    finds, held = {}, {}
    for k, v in sorted(pick.items()):
        card = card_file(k) if byid[k].get("scorecardOnly") else None
        try:
            entry, body = region.build(byid[k], v, card)
        except quality.Skip as x:
            reasons[k] = str(x)
            continue
        why = region.doubt(entry["name"], body, greens)
        if why:
            held[k] = (entry, body, why)
        else:
            finds[k] = (entry, body)
            for g in quality.green_points(body):
                greens.add(g, k)  # two finds must not share a course either
    for k in ids:
        if k not in finds and k not in held:
            reasons.setdefault(k, "no hole lines near")
    return finds, held, reasons


def save_finds(folder, found):
    entries = read_json(folder / "entries.json", {})
    for k, item in found.items():
        (folder / "courses").mkdir(parents=True, exist_ok=True)
        (folder / "courses" / f"{k}.json").write_bytes(quality.dumps(item[1]))
        entries[k] = item[0] if len(item) == 2 else {**item[0], "heldBecause": item[2]}
    write_json(folder / "entries.json", entries)


# ---------- commands ----------
def run(args):
    store, state_dir = Path(args.store), Path(args.state)
    today = args.today or datetime.date.today().isoformat()
    index = json.loads((store / "index.json").read_text())["courses"]
    state = read_json(state_dir / "state.json", {"checked": {}, "regions": {}, "sizes": {}})
    waiting = set(read_json(state_dir / "pending" / "entries.json", {}))
    table = regions(state_dir / "cache" / "geofabrik-index.json")
    by_region, urls, outside = {}, {}, 0
    for c in index:
        if quality.kind(c) == "map" or c["id"] in waiting:
            continue
        rid, url = region_of(c, table)
        if rid is None:
            outside += 1
            continue
        by_region.setdefault(rid, []).append(c["id"])
        urls[rid] = url
    unmapped = sum(map(len, by_region.values()))
    pages = popularity.load()
    scores = {c["id"]: popularity.score(c, pages) for c in index}
    queue = args.region or order(by_region, state["checked"], scores)
    if args.pbf and len(args.region or []) != 1:
        raise SystemExit("--pbf needs exactly one --region")

    done, finds_n, held_n, checked_n, used, failed = [], 0, 0, 0, 0, []
    size = published_bytes(store)
    for rid in queue:
        if rid not in by_region or (args.max_regions and len(done) >= args.max_regions):
            continue
        try:
            mb = 0 if args.pbf else size_mb(urls[rid], state["sizes"])
            if done and used + mb > args.budget_mb:
                break
            ids = set(by_region[rid])
            print(f"{rid}: {len(ids)} courses without a map, {mb} MB", flush=True)
            with tempfile.TemporaryDirectory() as tmp:
                pbf = args.pbf or str(Path(tmp) / "region.osm.pbf")
                if not args.pbf:
                    curl(urls[rid], "-o", pbf)
                finds, held, reasons = check_region(store, index, ids, pbf)
        except Exception as error:  # one broken region must not stop the others; it stays unchecked
            print(f"  failed: {error}", flush=True)
            failed.append(rid)
            if len(failed) >= 3:
                break
            continue
        save_finds(state_dir / "pending", finds)
        save_finds(state_dir / "held", held)
        for i in ids:
            state["checked"][i] = today
        state["regions"][rid] = {"date": today, "checked": len(ids), "found": len(finds), "held": len(held),
                                 "reasons": {}}
        for r in reasons.values():
            counts = state["regions"][rid]["reasons"]
            counts[r] = counts.get(r, 0) + 1
        write_json(state_dir / "state.json", state)
        done.append(rid)
        used += mb
        checked_n += len(ids)
        finds_n += len(finds)
        held_n += len(held)
        print(f"  found {len(finds)}, held {len(held)}", flush=True)

    pending = read_json(state_dir / "pending" / "entries.json", {})
    pending_bytes = sum(e["bytes"] for e in pending.values())
    never = sum(1 for ids in by_region.values() for i in ids if i not in state["checked"])
    lines = [
        f"# OSM scan {today}",
        f"- Checked: {checked_n} courses in {len(done)} regions ({', '.join(done) or 'none'}), {used} MB downloaded",
        f"- Found: {finds_n} new maps, {held_n} held back for a look",
        f"- Waiting to be published: {len(pending)} maps ({pending_bytes / 1e6:.1f} MB)",
        f"- Store: {size / 1e6:.0f} MB of {SIZE_LIMIT / 1e6:.0f} MB limit"
        + (" - nearly full, not everything waiting fits" if size + pending_bytes > SIZE_LIMIT else ""),
        f"- Without a map: {unmapped}, never checked: {never}" + (f", outside every extract: {outside}" if outside else ""),
    ]
    if failed:
        lines.append(f"- Failed, will be retried: {', '.join(failed)}")
    (state_dir / "summary.md").write_text("\n".join(lines) + "\n")
    write_status(state_dir, store, {"checked": checked_n, "found": finds_n, "held": held_n},
                 daysLeft=math.ceil(FULL_PASS_DAYS * never / max(unmapped, 1)),
                 error=f"{len(failed)} regions failed" if failed else "")
    print("\n".join(lines))
    if failed and not done:
        raise SystemExit(1)


def apply_finds(store, state_dir, limit=SIZE_LIMIT):
    """(applied ids, left ids), best known first. A course that got a map in the meantime is dropped; what would take
    the store over the limit stays pending."""
    pending = read_json(state_dir / "pending" / "entries.json", {})
    index = {e["id"]: e for e in json.loads((store / "index.json").read_text())["courses"]}
    size = published_bytes(store)
    applied, left = [], {}
    pages = popularity.load()
    for k, entry in sorted(pending.items(), key=lambda t: (-popularity.score(t[1], pages), t[0])):
        source = state_dir / "pending" / "courses" / f"{k}.json"
        old = index.get(k)
        if old is None or quality.kind(old) == "map":
            source.unlink(missing_ok=True)
            continue
        target = store / "courses" / f"{k}.json"
        body = source.read_bytes()
        grown = len(body) - (target.stat().st_size if target.exists() else 0) + 60  # 60: the index entry grows a little
        if size + grown > limit:
            left[k] = entry
            continue
        target.write_bytes(body)
        size += grown
        index[k] = entry
        applied.append(k)
        source.unlink()
    if applied:
        (store / "index.json").write_bytes(
            quality.dumps({"courses": sorted(index.values(), key=lambda e: e["id"])}) + b"\n")
    write_json(state_dir / "pending" / "entries.json", left)
    return applied, sorted(left)


def publish(args):
    """apply_finds, and say what happened in summary.md and status.json."""
    store, state_dir = Path(args.store), Path(args.state)
    full_repo = args.repo_mb > REPO_LIMIT_MB
    applied, left = apply_finds(store, state_dir, 0 if full_repo else SIZE_LIMIT)
    index = {c["id"]: c for c in json.loads((store / "index.json").read_text())["courses"]}
    pages = popularity.load()
    popular = sorted(applied, key=lambda k: (-popularity.score(index[k], pages), k))[:5]
    line = f"- Published: {len(applied)} maps, store {published_bytes(store) / 1e6:.0f} MB"
    if args.repo_mb:
        line += f", repository {args.repo_mb} MB of {REPO_LIMIT_MB} MB limit"
    error = ""
    if left:
        line += f"\n- PUBLISHING STOPPED ({'repository' if full_repo else 'store'} full): {len(left)} maps kept staged"
        error = f"Store full, {len(left)} maps waiting"
    print(line)
    with (state_dir / "summary.md").open("a") as f:
        f.write(line + "\n")
    before = read_json(state_dir / "status.json", {})
    today = datetime.date.today().isoformat()
    names = before.get("popular", []) if before.get("day") == today else []
    write_status(state_dir, store, {"new": len(applied), "published": len(applied)},
                 popular=([index[k]["name"][:60] for k in popular] + names)[:5],
                 error="; ".join(x for x in (before.get("error"), error) if x))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("run")
    p.add_argument("store")
    p.add_argument("state")
    p.add_argument("--budget-mb", type=int, default=1500)
    p.add_argument("--max-regions", type=int)
    p.add_argument("--region", action="append")
    p.add_argument("--pbf", help="use this file instead of downloading (tests)")
    p.add_argument("--today")
    p = sub.add_parser("apply")
    p.add_argument("store")
    p.add_argument("state")
    p.add_argument("--repo-mb", type=int, default=0, help="size of the store repository with its history")
    args = parser.parse_args()
    if args.command == "run":
        run(args)
    else:
        publish(args)


if __name__ == "__main__":
    main()
