"""
Pipeline: Expand cross-artist pool.
Finds 3-5 new artists related to ones already in our corpus,
fetches their lyrics from LRCLIB, with an optional Genius fallback, appends to cross_artist_lyrics.json.

Run: cd backend && python -m ml.pipeline_expand_artists
LRCLIB needs no key. Spotify/Genius credentials are optional.
"""
import json
import os
import random
import time
import logging
from tempfile import TemporaryDirectory

import requests

from app.editorial import EDITORIAL_BRIDGES, ERA_ARTISTS
from app.lyrics_sources import normalize

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

ML_DATA = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'ml_data')
LYRICS_PATH = os.path.join(ML_DATA, 'cross_artist_lyrics.json')
MAX_NEW_ARTISTS = 5
SONGS_PER_ARTIST = 10


def get_related_artists_spotify(seed_artists: list, existing_artists: set) -> list:
    """Use Spotify API to find artists related to our existing pool."""
    client_id = os.getenv("SPOTIFY_CLIENT_ID")
    client_secret = os.getenv("SPOTIFY_CLIENT_SECRET")
    if not client_id or not client_secret:
        logger.warning("No Spotify credentials — using fallback artist discovery")
        return []

    import spotipy
    from spotipy.oauth2 import SpotifyClientCredentials

    try:
        sp = spotipy.Spotify(auth_manager=SpotifyClientCredentials(
            client_id=client_id, client_secret=client_secret
        ))

        candidates = set()
        # Sample a few existing artists and find their related artists
        sample = random.sample(seed_artists, min(5, len(seed_artists)))

        for artist_name in sample:
            try:
                results = sp.search(q=f"artist:{artist_name}", type="artist", limit=1)
                artists = results.get("artists", {}).get("items", [])
                if not artists:
                    continue
                artist_id = artists[0]["id"]
                related = sp.artist_related_artists(artist_id)
                for ra in related.get("artists", []):
                    name = ra["name"]
                    if name.lower() not in existing_artists and ra.get("popularity", 0) > 30:
                        candidates.add(name)
            except Exception as e:
                if getattr(e, "http_status", None) in (401, 403, 429):
                    logger.warning("Spotify discovery unavailable (HTTP %s); using curated candidates", e.http_status)
                    break
                logger.warning(f"Spotify error for {artist_name}: {e}")
            time.sleep(0.3)

        return list(candidates)[:MAX_NEW_ARTISTS * 3]  # Return extras for filtering
    except Exception as e:
        logger.error(f"Spotify related artists failed: {e}")
        return []


def scrape_genius_lyrics(artist_name: str, max_songs: int = SONGS_PER_ARTIST) -> list:
    """Scrape top songs for an artist from Genius."""
    token = os.getenv("GENIUS_ACCESS_TOKEN")
    if not token:
        logger.error("GENIUS_ACCESS_TOKEN not set")
        return []

    import lyricsgenius
    genius = lyricsgenius.Genius(token)
    genius.timeout = 15
    genius.retries = 3

    songs = []
    try:
        artist = genius.search_artist(artist_name, max_songs=max_songs, sort="popularity")
        if not artist:
            return []

        for song in artist.songs:
            lyrics = song.lyrics or ""
            if len(lyrics) < 50:
                continue
            # Clean lyrics
            lines = lyrics.split("\n")
            if lines and "Lyrics" in lines[0]:
                lines = lines[1:]
            clean = "\n".join(lines).strip()
            if clean.endswith("Embed"):
                clean = clean[:-5].strip()

            album = ""
            try:
                album = (song.album.name if hasattr(song.album, "name")
                         else (song.album.get("name", "") if isinstance(song.album, dict)
                               else str(song.album or "")))
            except:
                pass

            songs.append({
                "name": song.title,
                "artist": artist_name,
                "album": album,
                "lyrics": clean,
            })
    except Exception as e:
        logger.error("Genius scrape failed for %s (%s). The provider may be blocking automated access.",
                     artist_name, type(e).__name__)

    return songs


def scrape_lyrics(artist_name: str, max_songs: int = SONGS_PER_ARTIST) -> list:
    from app.lyrics_sources import get_artist_lyrics
    songs = get_artist_lyrics(artist_name, max_songs)
    if songs:
        logger.info("LRCLIB returned %s songs for %s", len(songs), artist_name)
        return songs
    if os.getenv('GENIUS_ACCESS_TOKEN'):
        return scrape_genius_lyrics(artist_name, max_songs)
    return []


def artist_candidates(discovered, existing_artists):
    fallback = [
        "Conan Gray", "Maisie Peters", "Girl in Red", "Clairo",
        "Phoebe Ryan", "Lennon Stella", "Maren Morris", "Noah Kahan",
        "Reneé Rapp", "Chappell Roan", "Ethel Cain", "Soccer Mommy",
        "Snail Mail", "Alvvays", "Men I Trust", "Weyes Blood",
    ]
    editorial = [b['artist'] for bridges in EDITORIAL_BRIDGES.values() for b in bridges]
    editorial.extend(a['name'] for artists in ERA_ARTISTS.values() for a in artists)
    seen = {normalize(a) for a in existing_artists} | {normalize('Taylor Swift')}
    candidates = []
    for source in (discovered, fallback, editorial):
        pool = list(dict.fromkeys(source))
        random.shuffle(pool)
        for artist in pool:
            key = normalize(artist)
            if key and key not in seen:
                seen.add(key)
                candidates.append(artist)
    return candidates


def related_catalog_artists(seed_artists, excluded):
    """Discover additional artists once the curated pool runs low."""
    candidates = []
    seen = set(excluded)
    for seed in random.sample(seed_artists, min(3, len(seed_artists))):
        search = requests.get("https://api.deezer.com/search/artist",
                              params={"q": seed, "limit": 5}, timeout=10)
        search.raise_for_status()
        matches = search.json()["data"]
        artist = next((item for item in matches if normalize(item["name"]) == normalize(seed)), None)
        if not artist:
            continue
        related = requests.get(f"https://api.deezer.com/artist/{artist['id']}/related",
                               params={"limit": 25}, timeout=10)
        related.raise_for_status()
        for item in related.json()["data"]:
            name = item["name"]
            key = normalize(name)
            if key and key not in seen:
                candidates.append(name)
                seen.add(key)
        if candidates:
            break
    return candidates


def main():
    # Load existing data
    if os.path.exists(LYRICS_PATH):
        with open(LYRICS_PATH) as f:
            existing = json.load(f)
    else:
        existing = []

    existing_artists = {s.get("artist", "").lower() for s in existing}
    existing_artist_list = list({s.get("artist", "") for s in existing})

    logger.info(f"Current corpus: {len(existing)} songs from {len(existing_artists)} artists")

    # Find new artists via Spotify
    discovered = get_related_artists_spotify(existing_artist_list, existing_artists)
    candidates = artist_candidates(discovered, existing_artists)
    if len(candidates) < MAX_NEW_ARTISTS:
        excluded = {normalize(a) for a in [*existing_artists, *candidates, "Taylor Swift"]}
        try:
            candidates.extend(related_catalog_artists(existing_artist_list or ["Taylor Swift"], excluded))
        except (requests.RequestException, ValueError, KeyError) as exc:
            logger.warning("Deezer discovery failed (%s)", type(exc).__name__)
            if not candidates:
                raise SystemExit(1) from exc
    if not candidates:
        logger.info("All discovered and curated artists are already in the corpus")
        return

    total_added = 0
    artists_added = 0
    known = {(normalize(s['name']), normalize(s['artist'])) for s in existing}
    for artist_name in candidates[:MAX_NEW_ARTISTS * 3]:
        logger.info(f"  Scraping {artist_name}...")
        songs = scrape_lyrics(artist_name)
        if songs:
            fresh = []
            for song in songs:
                key = (normalize(song['name']), normalize(song['artist']))
                if key not in known:
                    fresh.append(song)
                    known.add(key)
            existing.extend(fresh)
            total_added += len(fresh)
            if fresh:
                artists_added += 1
            logger.info(f"    Added {len(fresh)} songs")
        else:
            logger.info(f"    No songs found")
        if artists_added >= MAX_NEW_ARTISTS:
            break
        time.sleep(1)

    if total_added == 0:
        logger.error("No new lyrics could be fetched from LRCLIB or Genius; existing corpus retained.")
        raise SystemExit(1)

    # Save
    os.makedirs(ML_DATA, exist_ok=True)
    with TemporaryDirectory(dir=os.path.dirname(LYRICS_PATH)) as staging:
        staged = os.path.join(staging, "lyrics.json")
        with open(staged, "w") as f:
            json.dump(existing, f, ensure_ascii=False)
        os.replace(staged, LYRICS_PATH)

    new_total_artists = len({s.get("artist", "").lower() for s in existing})
    logger.info(f"\nDone! Added {total_added} songs from {artists_added} artists")
    logger.info(f"Corpus now: {len(existing)} songs from {new_total_artists} artists")


if __name__ == "__main__":
    main()
