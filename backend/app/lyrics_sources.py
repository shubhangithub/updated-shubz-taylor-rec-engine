"""Documented lyric API access with attribution, exact artist matching and throttling."""
import logging
import re
import threading
import time
import unicodedata
from email.utils import parsedate_to_datetime

import requests

logger = logging.getLogger(__name__)
USER_AGENT = 'ShubzTaylorRecEngine/2.0 (https://shubz-taylor-recommendation-engine.vercel.app)'
_lock = threading.Lock()
_next_request_at = 0.0
_rate_limited_until = 0.0


def normalize(value):
    return re.sub(r'[^\w]+', ' ', unicodedata.normalize('NFKC', value).casefold()).strip()


def _search_lrclib(artist, track=None):
    """Return None when the provider is unavailable, or a page of search results."""
    global _next_request_at, _rate_limited_until
    params = {'artist_name': artist, 'track_name': track} if track else {'q': artist}
    with _lock:
        if time.time() < _rate_limited_until:
            logger.warning('LRCLIB rate limit is active; retaining the existing corpus')
            return None
        time.sleep(max(0, _next_request_at - time.time()))
        try:
            response = requests.get('https://lrclib.net/api/search', params=params,
                                    headers={'User-Agent': USER_AGENT}, timeout=15)
            _next_request_at = time.time() + 0.3
            if response.status_code == 429:
                retry_after = response.headers.get('Retry-After', '60')
                try:
                    delay = float(retry_after)
                except ValueError:
                    try:
                        delay = parsedate_to_datetime(retry_after).timestamp() - time.time()
                    except (TypeError, ValueError):
                        delay = 60
                _rate_limited_until = time.time() + max(1, delay)
                logger.warning('LRCLIB rate limited this client; deferring further requests')
                return None
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            logger.warning('LRCLIB lookup failed for %s (%s)', artist, type(exc).__name__)
            return None


def _matching_songs(records, artist, max_songs, track=None):
    songs, seen = [], set()
    for record in records:
        if normalize(record.get('artistName', '')) != normalize(artist) or record.get('instrumental'):
            continue
        title = (record.get('trackName') or '').strip()
        # Some community records include the artist as a title prefix.
        if ' - ' in title and normalize(title.split(' - ', 1)[0]) == normalize(artist):
            title = title.split(' - ', 1)[1].strip()
        lyrics = (record.get('plainLyrics') or '').strip()
        key = normalize(title)
        if not key or key in seen or len(lyrics) < 50 or (track and key != normalize(track)):
            continue
        seen.add(key)
        songs.append({'name': title, 'artist': artist, 'album': record.get('albumName', ''),
                      'lyrics': lyrics, 'lyrics_source': 'LRCLIB',
                      'lyrics_source_url': f"https://lrclib.net/api/get/{record['id']}"})
        if len(songs) >= max_songs:
            break
    return songs


def get_artist_lyrics(artist, max_songs=10):
    """Use catalog titles when artist search only finds collaborations or instrumentals."""
    if max_songs <= 0:
        return []
    records = _search_lrclib(artist)
    if records is None:
        return []
    songs = _matching_songs(records, artist, max_songs)
    if songs:
        return songs

    try:
        response = requests.get('https://itunes.apple.com/search',
                                params={'term': artist, 'entity': 'song', 'attribute': 'artistTerm', 'limit': 50},
                                headers={'User-Agent': USER_AGENT}, timeout=15)
        response.raise_for_status()
        tracks = response.json().get('results', [])
    except (requests.RequestException, ValueError) as exc:
        logger.warning('iTunes artist lookup failed for %s (%s)', artist, type(exc).__name__)
        return []

    seen = set()
    for track in tracks:
        title = (track.get('trackName') or '').strip()
        key = normalize(title)
        if not key or key in seen or normalize(track.get('artistName') or '') != normalize(artist):
            continue
        seen.add(key)
        records = _search_lrclib(artist, title)
        if records is None:
            break
        songs.extend(_matching_songs(records, artist, 1, track=title))
        if len(songs) >= max_songs or len(seen) >= 10:
            break
    return songs
