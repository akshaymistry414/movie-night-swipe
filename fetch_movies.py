"""
Pull every film on Netflix, Prime Video and Disney+ in the UK from TMDB
and write movies.json for the swipe app.

Setup (once):
  1. Make a free account at https://www.themoviedb.org and request an API key
     (Settings > API). Either the "API Key" or the "API Read Access Token" works.
  2. Set it as an environment variable, never in this file:
       macOS/Linux:  export TMDB_API_KEY="your key"
       Windows:      setx TMDB_API_KEY "your key"   (then open a new terminal)

Run:
  python fetch_movies.py                        # all pages (a few minutes)
  python fetch_movies.py --pages 10             # quick test: 10 pages (200 films) per service
  python fetch_movies.py --details              # also add cast, director, runtime, UK age rating, trailer
  python fetch_movies.py --pages 2 --details    # quick test of the details step

Details are saved in details_cache.json, so later runs only look up films that are new.
Use --refresh-details to fetch them all again.

Only uses the Python standard library. Output: movies.json next to this script.
This product uses the TMDB API but is not endorsed or certified by TMDB.
Streaming availability data on TMDB is provided by JustWatch.
"""
import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://api.themoviedb.org/3"
REGION = "GB"

# Services we want, matched by name against TMDB's provider list for the region,
# so the IDs are looked up rather than hard-coded.
SERVICES = {
    "N": ["netflix"],
    "P": ["amazon prime video"],
    "D": ["disney plus", "disney+"],
}

# TMDB genre id -> app genre (one app genre per TMDB genre)
GENRE_MAP = {
    28: "action", 12: "adventure", 16: "animation", 35: "comedy",
    80: "crime", 99: "documentary", 18: "drama", 10751: "family",
    14: "fantasy", 36: "history", 27: "horror", 10402: "music",
    9648: "mystery", 10749: "romance", 878: "scifi", 10770: "tvmovie",
    53: "thriller", 10752: "war", 37: "western",
}
XMAS_WORDS = ("christmas", "santa", "xmas", "north pole", "grinch", "scrooge")


def get(path, key, **params):
    """GET a TMDB endpoint, retrying politely on rate limits."""
    headers = {"Accept": "application/json"}
    if key.startswith("eyJ"):          # v4 read access token
        headers["Authorization"] = f"Bearer {key}"
    else:                               # v3 API key
        params["api_key"] = key
    url = f"{API}{path}?{urllib.parse.urlencode(params)}"
    for attempt in range(5):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(2 + attempt * 2)
                continue
            if e.code == 401:
                sys.exit("TMDB rejected the key (401). Check TMDB_API_KEY.")
            raise
        except urllib.error.URLError:
            time.sleep(2 + attempt * 2)
    raise RuntimeError(f"Gave up on {path}")


def find_provider_ids(key):
    data = get("/watch/providers/movie", key, watch_region=REGION, language="en-GB")
    ids = {}
    for code, names in SERVICES.items():
        match = [p["provider_id"] for p in data["results"]
                 if p["provider_name"].lower() in names]
        if not match:
            sys.exit(f"Couldn't find {names[0]} in TMDB's {REGION} provider list.")
        ids[code] = match
        print(f"  {names[0].title()}: provider id {match}")
    return ids


def fetch_service(key, provider_ids, max_pages):
    """All films included with the subscription (flatrate) for one service."""
    films, page, total = [], 1, 1
    while page <= min(total, max_pages, 500):   # TMDB caps discover at 500 pages
        data = get("/discover/movie", key,
                   watch_region=REGION,
                   with_watch_providers="|".join(map(str, provider_ids)),
                   with_watch_monetization_types="flatrate",
                   sort_by="popularity.desc",
                   include_adult="false",
                   language="en-GB",
                   page=page)
        total = data.get("total_pages", 1)
        films.extend(data["results"])
        print(f"    page {page}/{min(total, max_pages, 500)}", end="\r")
        page += 1
        time.sleep(0.05)
    print()
    return films


def to_card(m):
    text = f"{m.get('title', '')} {m.get('overview', '')}".lower()
    genres = sorted({GENRE_MAP[g] for g in m.get("genre_ids", []) if g in GENRE_MAP})
    if any(w in text for w in XMAS_WORDS):
        genres.insert(0, "christmas")
    overview = (m.get("overview") or "").strip()
    if len(overview) > 180:
        overview = overview[:177].rsplit(" ", 1)[0] + "…"
    return {
        "id": m["id"],
        "t": m.get("title", ""),
        "y": (m.get("release_date") or "")[:4],
        "gs": genres,
        "d": overview,
        "rating": round(m.get("vote_average", 0), 1),
        "votes": m.get("vote_count", 0),
        "poster": f"https://image.tmdb.org/t/p/w500{m['poster_path']}" if m.get("poster_path") else None,
        "pop": m.get("popularity", 0),
        "s": [],
    }


def extract_details(d):
    """Keep only the fields the app uses from a /movie/{id} response."""
    credits = d.get("credits", {})
    cast = [c["name"] for c in sorted(credits.get("cast", []), key=lambda c: c.get("order", 99))[:5]]
    directors = [c["name"] for c in credits.get("crew", []) if c.get("job") == "Director"]

    cert = ""
    for country in d.get("release_dates", {}).get("results", []):
        if country.get("iso_3166_1") == REGION:
            dates = sorted(country.get("release_dates", []), key=lambda r: r.get("type") != 3)  # theatrical first
            cert = next((r["certification"] for r in dates if r.get("certification")), "")

    trailer = None
    vids = [v for v in d.get("videos", {}).get("results", [])
            if v.get("site") == "YouTube" and v.get("type") == "Trailer"]
    if vids:
        best = sorted(vids, key=lambda v: (not v.get("official"), v.get("iso_639_1") != "en"))[0]
        trailer = f"https://www.youtube.com/watch?v={best['key']}"

    return {
        "cast": cast,
        "dir": directors[:2],
        "rt": d.get("runtime") or 0,
        "cert": cert,
        "lang": d.get("original_language", ""),
        "trailer": trailer,
    }


def add_details(key, cards, refresh, workers=8):
    cache_path = Path(__file__).with_name("details_cache.json")
    try:
        cache = {} if refresh else json.loads(cache_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        cache = {}
    todo = [c["id"] for c in cards if str(c["id"]) not in cache]
    print(f"Details: {len(cards) - len(todo)} cached, {len(todo)} to fetch…")

    lock = threading.Lock()
    def one(mid):
        d = get(f"/movie/{mid}", key, language="en-GB", append_to_response="credits,release_dates,videos")
        return mid, extract_details(d)

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for fut in as_completed([pool.submit(one, m) for m in todo]):
            try:
                mid, det = fut.result()
            except Exception as e:          # one bad film shouldn't stop the run
                print(f"\n  skipped a film: {e}")
                continue
            with lock:
                cache[str(mid)] = det
                done += 1
                print(f"    {done}/{len(todo)}", end="\r")
                if done % 200 == 0:         # save progress so a crash can resume
                    cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    if todo:
        print()
    cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    for c in cards:
        c.update(cache.get(str(c["id"]), {}))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=500, help="max pages per service (20 films each)")
    ap.add_argument("--details", action="store_true", help="add cast, director, runtime, UK rating, trailer")
    ap.add_argument("--refresh-details", action="store_true", help="ignore the details cache and refetch")
    ap.add_argument("--min-votes", type=int, default=20, help="skip obscure films with fewer TMDB votes")
    args = ap.parse_args()

    key = os.environ.get("TMDB_API_KEY", "").strip()
    if not key:
        sys.exit("Set TMDB_API_KEY first (see the top of this file).")

    print(f"Looking up providers for {REGION}…")
    ids = find_provider_ids(key)

    cards = {}
    for code, pid in ids.items():
        print(f"Fetching {SERVICES[code][0].title()}…")
        for m in fetch_service(key, pid, args.pages):
            if m.get("vote_count", 0) < args.min_votes:
                continue
            card = cards.setdefault(m["id"], to_card(m))
            if code not in card["s"]:
                card["s"].append(code)

    out = sorted((c for c in cards.values() if c["gs"]), key=lambda c: -c["pop"])
    for c in out:
        c["s"].sort(key="NPD".index)
    if args.details or args.refresh_details:
        add_details(key, out, args.refresh_details)
    payload = {
        "region": REGION,
        "fetched": time.strftime("%Y-%m-%d"),
        "source": "TMDB (availability by JustWatch)",
        "count": len(out),
        "films": out,
    }
    path = Path(__file__).with_name("movies.json")
    path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    by = {k: sum(k in c["s"] for c in out) for k in "NPD"}
    print(f"Wrote {len(out)} films to {path}  (Netflix {by['N']}, Prime {by['P']}, Disney+ {by['D']})")


if __name__ == "__main__":
    main()