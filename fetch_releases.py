import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

COUNTRY = "DE"
DAYS_BACK = 8
SLEEP_SEC = 3.2  # Hält das Apple-Limit (~20 Anfragen/Min.) sicher ein
IGNORED_HEADERS = {"artist name", "künstler", "künstlername", "artist", "name"}

def api_get(url: str) -> dict | None:
    req = Request(url, headers={"User-Agent": "ReleaseRadar/1.0"})
    for attempt in range(2):
        try:
            with urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (HTTPError, URLError, TimeoutError):
            time.sleep(10 * (attempt + 1))
    return None

def load_artists(path: str) -> list[str]:
    p = Path(path)
    if not p.exists():
        return []
    lines = [line.strip().strip('"') for line in p.read_text(encoding="utf-8").splitlines()]
    return [line for line in lines if line and line.lower() not in IGNORED_HEADERS]

def load_json(path: str, default):
    p = Path(path)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default

def save_json(path: str, data):
    Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

def resolve_artist_id(name: str, cache: dict) -> int | None:
    if name in cache:
        return cache[name]
    url = f"https://itunes.apple.com/search?term={quote(name)}&entity=musicArtist&country={COUNTRY}&limit=5"
    data = api_get(url)
    time.sleep(SLEEP_SEC)
    if not data:
        return None
    artists = [r for r in data.get("results", []) if r.get("wrapperType") == "artist"]
    if not artists:
        return None
    exact = next((r for r in artists if r.get("artistName", "").lower() == name.lower()), artists[0])
    cache[name] = exact["artistId"]
    return exact["artistId"]

def main():
    artists = load_artists("artists.txt")
    artist_cache = load_json("artist_ids.json", {})
    seen_tracks = set(load_json("seen.json", []))
    cutoff = datetime.now(timezone.utc) - timedelta(days=DAYS_BACK)
    new_releases = []

    for name in artists:
        artist_id = resolve_artist_id(name, artist_cache)
        if not artist_id:
            continue

        url = f"https://itunes.apple.com/lookup?id={artist_id}&entity=song&sort=recent&limit=15&country={COUNTRY}"
        data = api_get(url)
        time.sleep(SLEEP_SEC)
        if not data:
            continue

        for item in data.get("results", []):
            if item.get("wrapperType") != "track" or item.get("kind") != "song":
                continue
            rel_str = item.get("releaseDate")
            if not rel_str:
                continue
            try:
                rel_dt = datetime.fromisoformat(rel_str.replace("Z", "+00:00"))
            except ValueError:
                continue
            if rel_dt < cutoff:
                continue

            track_title = item.get("trackName", "").strip()
            dedup_key = f"{artist_id}:{track_title.lower()}"
            if dedup_key in seen_tracks:
                continue

            seen_tracks.add(dedup_key)
            new_releases.append({
                "trackId": item["trackId"],
                "artist": item.get("artistName", name),
                "title": track_title,
                "releaseDate": rel_str[:10],
                "query": f"{item.get('artistName', name)} {track_title}"
            })

    new_releases.sort(key=lambda x: x["releaseDate"], reverse=True)
    save_json("artist_ids.json", artist_cache)
    save_json("seen.json", sorted(seen_tracks))
    save_json("releases.json", {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "tracks": new_releases
    })

if __name__ == "__main__":
    main()
