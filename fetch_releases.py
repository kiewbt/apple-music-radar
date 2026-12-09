#!/usr/bin/env python3
"""
Release Radar – Apple Music/iTunes Store edition.

Rules:
- Include complete albums and EPs released in the last LOOKBACK_DAYS.
- Include singles in that window, unless the same recording is also on an
  included album/EP.
- Prefer explicit > notExplicit > cleaned when alternate versions are found.
- Do NOT use a local "seen" file to suppress output. The Apple Music playlist
  is the source of truth for whether a track has been imported.
"""

import json
import re
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

COUNTRY = "DE"
LOOKBACK_DAYS = 21
SLEEP_SEC = 3.2  # Apple's Search API guidance is approximately 20 calls/minute.
REQUEST_TIMEOUT = 30
ARTISTS_FILE = "artists.txt"
CACHE_FILE = "artist_ids.json"
OUTPUT_FILE = "releases.json"

EXPLICIT_SCORE = {"explicit": 3, "notExplicit": 2, "cleaned": 1}
ALBUM_TYPES = {"album", "ep"}
SINGLE_TYPES = {"single"}

EDITION_RE = re.compile(
    r"\s*[\(\[]\s*(?:explicit|clean|deluxe|expanded|remaster(?:ed)?|"
    r"anniversary|bonus|standard|edition|version)[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
TRAILING_EDITION_RE = re.compile(
    r"\s*[-–—]\s*(?:explicit(?:\s+version)?|clean(?:ed)?(?:\s+version|\s+edit)?|"
    r"deluxe(?:\s+edition)?|expanded(?:\s+edition)?|remaster(?:ed)?|"
    r"anniversary(?:\s+edition)?|bonus(?:\s+edition)?|standard(?:\s+edition)?|"
    r"edition|version)\s*$",
    re.IGNORECASE,
)


def normalized(value: str) -> str:
    value = unicodedata.normalize("NFKC", value or "").casefold().strip()
    value = EDITION_RE.sub("", value)
    value = TRAILING_EDITION_RE.sub("", value)
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def api_get(url: str, stats: dict):
    request = Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 ReleaseRadar/2.0"},
    )
    for attempt in range(3):
        try:
            with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            stats["api_errors"] += 1
            stats["last_error"] = f"HTTP {exc.code}: {url}"
            if exc.code not in (429, 500, 502, 503, 504):
                stats["api_failures"] += 1
                return None
            time.sleep(15 * (attempt + 1))
        except (URLError, TimeoutError, json.JSONDecodeError) as exc:
            stats["api_errors"] += 1
            stats["last_error"] = str(exc)
            time.sleep(10 * (attempt + 1))
    stats["api_failures"] += 1
    return None


def api_call(endpoint: str, params: dict, stats: dict):
    url = f"https://itunes.apple.com/{endpoint}?{urlencode(params)}"
    result = api_get(url, stats)
    time.sleep(SLEEP_SEC)
    return result


def load_artists():
    path = Path(ARTISTS_FILE)
    if not path.exists():
        raise FileNotFoundError(f"{ARTISTS_FILE} fehlt.")
    names = [
        line.strip().strip('"')
        for line in path.read_text(encoding="utf-8-sig").splitlines()
    ]
    ignored = {"artist name", "künstler", "künstlername", "artist", "name"}
    return list(dict.fromkeys(
        name for name in names if name and name.casefold() not in ignored
    ))


def load_cache():
    path = Path(CACHE_FILE)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_json(path: str, data):
    Path(path).write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def resolve_artist_id(name: str, cache: dict, stats: dict, debug: dict):
    cached_id = cache.get(name)
    if cached_id is not None:
        try:
            cached_id_int = int(cached_id)
            if cached_id_int > 0:
                # artist_ids.json is the user's curated mapping. Keep that ID
                # authoritative: Apple may return a different display name or
                # several exact-name search hits for the same artist.
                debug[name] = f"ID {cached_id_int} aus Konfiguration verwendet"
                return cached_id_int
        except (TypeError, ValueError):
            cached_id_int = None

        # Do not silently replace an existing manual mapping. A malformed
        # configured ID should stop the run and be corrected explicitly.
        debug[name] = f"FEHLER: Ungültige konfigurierte Künstler-ID {cached_id!r}"
        return None

    data = api_call(
        "search",
        {
            "term": name,
            "entity": "musicArtist",
            "country": COUNTRY,
            "limit": 50,
        },
        stats,
    )

    if not data:
        debug[name] = "FEHLER: Künstler-Suche fehlgeschlagen"
        return None

    exact = [
        item for item in data.get("results", [])
        if item.get("wrapperType") == "artist"
        and normalized(item.get("artistName", "")) == normalized(name)
    ]

    unique = {
        int(item["artistId"]): item
        for item in exact if item.get("artistId")
    }

    if len(unique) == 1:
        artist_id, chosen = next(iter(unique.items()))
        cache[name] = artist_id
        debug[name] = (
            f"{chosen.get('artistName')} (ID {artist_id}, neu zugeordnet)"
        )
        return artist_id

    if len(unique) > 1:
        debug[name] = (
            f"MEHRDEUTIG: {len(unique)} exakte Treffer; "
            "keine automatische Auswahl"
        )
        return None

    debug[name] = "NICHT ZUGEORDNET: kein exakter Künstlername"
    return None


def parse_release_date(value):
    if not value:
        return None
    try:
        # Apple may return either a full ISO timestamp or a date.
        return date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return None


def collection_type(item: dict) -> str:
    # Prefer an explicit type when the catalogue provides one. The legacy
    # iTunes Search API often reports only "Album", so track count remains a
    # documented fallback rather than the primary classification.
    raw = (item.get("collectionType") or "").casefold()
    if "compilation" in raw:
        return "compilation"
    for kind in ("single", "ep", "album"):
        if kind in raw:
            return kind
    count = int(item.get("trackCount") or 0)
    if count <= 0:
        return "unknown"
    if count <= 3:
        return "single"
    if count <= 6:
        return "ep"
    return "album"


def fetch_collection_tracks(collection_id: int, stats: dict):
    data = api_call(
        "lookup",
        {
            "id": collection_id,
            "entity": "song",
            "country": COUNTRY,
            "limit": 200,
        },
        stats,
    )
    if not data:
        return []
    return [
        item for item in data.get("results", [])
        if item.get("wrapperType") == "track"
        and item.get("kind") == "song"
        and item.get("trackId")
    ]


def recording_key(artist_id: int, track: dict):
    # Duration helps avoid collapsing unrelated songs with the same title.
    duration = int(round((track.get("trackTimeMillis") or 0) / 1000))
    return (
        artist_id,
        normalized(track.get("trackName", "")),
        duration,
    )


def main():
    stats = {"api_errors": 0, "api_failures": 0, "last_error": None}
    artists = load_artists()
    cache = load_cache()
    artist_debug = {}
    unknown_types = []
    failed_artists = []
    cutoff = date.today() - timedelta(days=LOOKBACK_DAYS)
    today = date.today()

    # Each entry is one candidate recording. We choose the best explicitness
    # variant after collecting all eligible releases.
    album_candidates = {}
    single_candidates = {}
    album_recording_keys = set()
    eligible_collections = 0

    for artist_name in artists:
        artist_id = resolve_artist_id(artist_name, cache, stats, artist_debug)
        if not artist_id:
            failed_artists.append(artist_name)
            continue

        collection_data = api_call(
            "lookup",
            {
                "id": artist_id,
                "entity": "album",
                "limit": 200,
                "country": COUNTRY,
            },
            stats,
        )
        if not collection_data:
            failed_artists.append(artist_name)
            continue

        collections = []
        for item in collection_data.get("results", []):
            if item.get("wrapperType") != "collection":
                continue
            if "compilation" in (item.get("collectionType") or "").casefold():
                continue
            if item.get("artistId") != artist_id:
                continue

            kind = collection_type(item)
            release_day = parse_release_date(item.get("releaseDate"))
            if kind == "unknown":
                unknown_types.append({
                    "artist": artist_name,
                    "album": item.get("collectionName", ""),
                    "collectionType": item.get("collectionType"),
                    "trackCount": item.get("trackCount"),
                })
                continue
            if kind not in ALBUM_TYPES | SINGLE_TYPES:
                continue
            if not release_day or release_day < cutoff or release_day > today:
                continue
            collections.append((item, kind, release_day))

        # Fetch albums/EPs before singles so album versions take precedence.
        collections.sort(key=lambda row: (row[1] == "single", row[2]), reverse=False)

        for collection, kind, release_day in collections:
            tracks = fetch_collection_tracks(collection["collectionId"], stats)
            if not tracks:
                continue
            eligible_collections += 1

            album_name = collection.get("collectionName", "")
            collection_id = collection["collectionId"]

            for track in tracks:
                title = (track.get("trackName") or "").strip()
                track_id = track.get("trackId")
                if not title or not track_id:
                    continue

                explicitness = track.get("trackExplicitness") or "notExplicit"
                score = EXPLICIT_SCORE.get(explicitness, 2)
                candidate = {
                    "trackId": int(track_id),
                    "artist": artist_name,
                    "title": title,
                    "album": album_name,
                    "collectionType": kind,
                    "collectionId": int(collection_id),
                    "explicitness": explicitness,
                    # Use the release's date, not the individual track's
                    # original date. This keeps complete new albums intact.
                    "releaseDate": release_day.isoformat(),
                    "trackReleaseDate": (track.get("releaseDate") or "")[:10],
                    "query": f"{artist_name} {title} {album_name}".strip(),
                    "_score": score,
                    "_recording_key": recording_key(artist_id, track),
                }

                if kind in ALBUM_TYPES:
                    album_recording_keys.add(candidate["_recording_key"])
                    key = (artist_id, normalized(album_name), normalized(title))
                    existing = album_candidates.get(key)
                    if existing is None or score > existing["_score"]:
                        album_candidates[key] = candidate
                else:
                    key = (artist_id, normalized(album_name), normalized(title))
                    existing = single_candidates.get(key)
                    if existing is None or score > existing["_score"]:
                        single_candidates[key] = candidate

    # Singles that are also present on an included album/EP are omitted.
    # Album/EP tracks always win, so complete albums are not reduced to
    # whatever happened to be released as a single first.
    final_by_track_id = {}
    for candidate in album_candidates.values():
        final_by_track_id[candidate["trackId"]] = candidate

    omitted_single_duplicates = 0
    for candidate in single_candidates.values():
        if candidate["_recording_key"] in album_recording_keys:
            omitted_single_duplicates += 1
            continue
        existing = final_by_track_id.get(candidate["trackId"])
        if existing is None or candidate["_score"] > existing["_score"]:
            final_by_track_id[candidate["trackId"]] = candidate

    # Never replace the committed feed with a partial result. Recovered API
    # errors are reported in diagnostics, but terminal request failures or
    # unresolved configured artists fail the run before either JSON is saved.
    if failed_artists or stats["api_failures"]:
        raise RuntimeError(
            "Release-Aktualisierung unvollständig: "
            f"{len(failed_artists)} Künstler fehlgeschlagen, "
            f"{stats['api_failures']} API-Anfragen endgültig fehlgeschlagen. "
            "Vorhandene Feed-Dateien bleiben unverändert."
        )

    tracks_out = []
    for candidate in final_by_track_id.values():
        candidate.pop("_score", None)
        candidate.pop("_recording_key", None)
        tracks_out.append(candidate)

    tracks_out.sort(
        key=lambda item: (item["releaseDate"], item["artist"].casefold(), item["album"].casefold()),
        reverse=True,
    )

    save_json(CACHE_FILE, cache)
    save_json(OUTPUT_FILE, {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "settings": {
            "country": COUNTRY,
            "lookback_days": LOOKBACK_DAYS,
            "albums_and_eps": "complete",
            "singles": "include_unless_on_included_album_or_ep",
            "version_preference": ["explicit", "notExplicit", "cleaned"],
            "playlist_mode": "append",
        },
        "debug": {
            "artists_loaded": len(artists),
            "artists_matched": len(artist_debug) - len(failed_artists),
            "artists_failed_or_unmatched": failed_artists,
            "matched_artists": artist_debug,
            "eligible_collections_fetched": eligible_collections,
            "tracks_output": len(tracks_out),
            "single_duplicates_omitted": omitted_single_duplicates,
            "unknown_collection_types": unknown_types,
            "api_errors": stats["api_errors"],
            "api_failures": stats["api_failures"],
            "last_error": stats["last_error"],
        },
        "tracks": tracks_out,
    })


if __name__ == "__main__":
    main()
