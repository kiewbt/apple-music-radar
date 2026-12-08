import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

COUNTRY = "DE"
DAYS_BACK = 10
SLEEP_SEC = 3.2
IGNORED_HEADERS = {"artist name", "künstler", "künstlername", "artist", "name"}
EXPLICIT_SCORE = {"explicit": 2, "notExplicit": 1, "cleaned": 0}

TAG_PATTERN = re.compile(
    r"\s*[\(\[](?:feat\.?|ft\.?|with|explicit|clean|deluxe|remaster(?:ed)?|single|ep)[^\)\]]*[\)\]]"
    r"|\s+-\s+(?:single|ep|explicit|clean)$",
    re.IGNORECASE,
)

def normalize_title(title: str) -> str:
    cleaned = title.strip()
    while True:
        updated = TAG_PATTERN.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned or title.strip()

def api_get(url: str, stats: dict) -> dict | None:
    req = Request(url, headers={"User-Agent": "Mozilla/5.0 ReleaseRadar/1.3"})
    for attempt in range(2):
        try:
            with urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as e:
            stats["api_errors"] += 1
            stats["last_error"] = f"HTTP {e.code}"
            time.sleep(10 * (attempt + 1))
        except (URLError, TimeoutError) as e:
            stats["api_errors"] += 1
            stats["last_error"] = str(e)
            time.sleep(10 * (attempt + 1))
    return None

def load_artists(path: str) -> list[str]:
    p = Path(path)
    if not p.exists():
        return []
    lines = [line.strip().strip('"') for line in p.read_text(encoding="utf-8-sig").splitlines()]
    return list(dict.fromkeys([line for line in lines if line and line.lower() not in IGNORED_HEADERS]))

def load_json(path: str, default):
    p = Path(path)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default

def save_json(path: str, data):
    Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

def resolve_artist_id(name: str, cache: dict, matched_log: dict, stats: dict) -> int | None:
    if name in cache:
        return cache[name]
    url = f"https://itunes.apple.com/search?term={quote(name)}&entity=musicArtist&country={COUNTRY}&limit=10"
    data = api_get(url, stats)
    time.sleep(SLEEP_SEC)
    if not data:
        return None
    artists = [r for r in data.get("results", []) if r.get("wrapperType") == "artist"]
    if not artists:
        return None

    exact_matches = [r for r in artists if r.get("artistName", "").lower() == name.lower()]
    pool = exact_matches or artists
    with_genre = [r for r in pool if r.get("primaryGenreName")]
    chosen = (with_genre or pool)[0]

    cache[name] = chosen["artistId"]
    matched_log[name] = f"{chosen.get('artistName')} ({chosen.get('primaryGenreName', 'Unbekannt')}, ID {chosen['artistId']})"
    return chosen["artistId"]

def main():
    stats = {"api_errors": 0, "last_error": None}
    artists = load_artists("artists.txt")
    broken_names = [a for a in artists if "?" in a]
    artist_cache = load_json("artist_ids.json", {})
    seen_tracks = set(load_json("seen.json", []))
    cutoff = datetime.now(timezone.utc) - timedelta(days=DAYS_BACK)
    matched_log = {}
    new_releases = []

    for name in artists:
        if "?" in name:
            continue
        artist_id = resolve_artist_id(name, artist_cache, matched_log, stats)
        if not artist_id:
            continue

        col_url = f"https://itunes.apple.com/lookup?id={artist_id}&entity=album&limit=200&country={COUNTRY}"
        col_data = api_get(col_url, stats)
        time.sleep(SLEEP_SEC)
        if not col_data:
            continue

        recent_collections = []
        for item in col_data.get("results", []):
            if item.get("wrapperType") != "collection":
                continue
            if item.get("collectionType") == "Compilation":
                continue
            if item.get("artistId") != artist_id:
                continue

            rel_str = item.get("releaseDate")
            if not rel_str:
                continue
            try:
                rel_dt = datetime.fromisoformat(rel_str.replace("Z", "+00:00"))
            except ValueError:
                continue

            if rel_dt >= cutoff:
                recent_collections.append((item["collectionId"], item.get("collectionName", "")))

        best_by_key = {}
        for col_id, col_name in recent_collections:
            trk_url = f"https://itunes.apple.com/lookup?id={col_id}&entity=song&country={COUNTRY}"
            trk_data = api_get(trk_url, stats)
            time.sleep(SLEEP_SEC)
            if not trk_data:
                continue

            clean_album = normalize_title(col_name)
            for track in trk_data.get("results", []):
                if track.get("wrapperType") != "track" or track.get("kind") != "song":
                    continue

                raw_title = track.get("trackName", "").strip()
                base_title = normalize_title(raw_title)
                dedup_key = f"{artist_id}:{base_title.lower()}"
                if dedup_key in seen_tracks:
                    continue

                score = EXPLICIT_SCORE.get(track.get("trackExplicitness", "notExplicit"), 1)
                if clean_album and clean_album.lower() != base_title.lower():
                    search_query = f"{name} {base_title} {clean_album}"
                else:
                    search_query = f"{name} {base_title}"

                candidate = {
                    "score": score,
                    "dedup_key": dedup_key,
                    "trackId": track["trackId"],
                    "artist": name,
                    "title": base_title,
                    "album": clean_album,
                    "explicitness": track.get("trackExplicitness", "notExplicit"),
                    "releaseDate": track.get("releaseDate", "")[:10],
                    "query": search_query
                }

                existing = best_by_key.get(dedup_key)
                if not existing or candidate["score"] > existing["score"]:
                    best_by_key[dedup_key] = candidate

        for dedup_key, entry in best_by_key.items():
            seen_tracks.add(dedup_key)
            entry.pop("score", None)
            entry.pop("dedup_key", None)
            new_releases.append(entry)

    new_releases.sort(key=lambda x: x["releaseDate"], reverse=True)
    save_json("artist_ids.json", artist_cache)
    save_json("seen.json", sorted(seen_tracks))
    save_json("releases.json", {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "debug": {
            "artists_loaded": len(artists),
            "broken_names_with_question_mark": broken_names,
            "api_errors": stats["api_errors"],
            "last_error": stats["last_error"],
            "matched_artists": matched_log
        },
        "tracks": new_releases
    })

if __name__ == "__main__":
    main()
