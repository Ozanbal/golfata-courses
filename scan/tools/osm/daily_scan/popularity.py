#!/usr/bin/env python3
"""How well known each course of the store is, as far as free data can tell. There is no usage data.

The main signal is Wikidata (CC0): the number of Wikipedia language editions and other wiki pages about the golf course
or club. A small weight goes to golf-travel destinations (and Turkey), to 18 or more holes and to golf-heavy countries.

    popularity.py <store-dir>      rewrites popularity.json ({course id: wiki pages}) next to this file
"""
import json
import math
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent), str(HERE.parent.parent)]

import quality  # noqa: E402

SNAPSHOT = HERE / "popularity.json"
# Golf courses (Q1048525) and golf clubs (Q2022036) with a position and at least one wiki page.
QUERY = """SELECT ?item ?at ?pages (GROUP_CONCAT(DISTINCT ?name; separator="|") AS ?names) WHERE {
  VALUES ?type { wd:Q1048525 wd:Q2022036 }
  ?item wdt:P31 ?type; wdt:P625 ?at; wikibase:sitelinks ?pages. FILTER(?pages > 0)
  ?item rdfs:label|skos:altLabel ?name. FILTER(LANG(?name) IN ("en","mul","de","fr","es","pt","it","nl","sv","da","tr"))
} GROUP BY ?item ?at ?pages"""
TRAVEL = ("turkey", "spain", "portugal", "scotland", "ireland", "morocco", "thailand", "mauritius", "dubai",
          "united-arab-emirates", "cyprus", "greece", "vietnam", "dominican", "south-africa", "hawaii", "florida",
          "arizona")
HEAVY = ("us ", "great britain", "japan", "canada", "australia", "south-korea", "sweden", "germany", "france")


def score(entry, pages):
    """Higher comes first, in the scan and when the store has room."""
    region = entry.get("region", "").lower()
    value = 10 * min(pages.get(entry["id"], 0), 30)
    value += 5 if any(t in region for t in TRAVEL) else 0
    value += 3 if entry.get("holes", 0) >= 18 else 0
    value += 2 if any(region.startswith(h) or h in region for h in HEAVY) else 0
    value += 1 if entry.get("scorecardOnly") else 0
    return value


def load():
    return json.loads(SNAPSHOT.read_text()) if SNAPSHOT.exists() else {}


def match(index, rows):
    """{course id: wiki pages} for the items near a listed course with a similar name."""
    grid = quality.Grid(0.05)
    for c in index:
        grid.add((c["longitude"], c["latitude"]), c)
    pages = {}
    for names, point, n in rows:
        near = sorted(((d, c) for d, c in grid.near(point, 3000)
                       if any(quality.similar(c["name"], name) for name in names)), key=lambda t: t[0])
        if near:
            cid = near[0][1]["id"]
            pages[cid] = max(pages.get(cid, 0), n)
    return pages


def fetch():
    r = subprocess.run(
        ["curl", "-sSfG", "-A", "golf-course-coverage-check/1.0", "-m", "300", "-H", "Accept: application/sparql-results+json",
         "--data-urlencode", f"query={QUERY}", "https://query.wikidata.org/sparql"], capture_output=True, text=True, check=True)
    rows = []
    for b in json.loads(r.stdout)["results"]["bindings"]:
        m = re.fullmatch(r"Point\((\S+) (\S+)\)", b["at"]["value"])
        if m:
            rows.append((b["names"]["value"].split("|"), (float(m[1]), float(m[2])), int(b["pages"]["value"])))
    return rows


def main():
    index = json.loads((Path(sys.argv[1]) / "index.json").read_text())["courses"]
    rows = fetch()
    pages = match(index, rows)
    SNAPSHOT.write_text(json.dumps(pages, sort_keys=True, separators=(",", ":")) + "\n")
    print(f"{len(rows)} Wikidata items, {len(pages)} listed courses matched")


if __name__ == "__main__":
    main()
