"""Metadata enrichment helpers for downloaded music."""

import logging
import re
import threading
import time
from pathlib import Path

import httpx
from mutagen import File
from mutagen.id3 import COMM, ID3

from kikusan.artist_cleanup import limpiar_artista, resolve_artist
from kikusan.genres import normalizar_genero

logger = logging.getLogger(__name__)

_MUSICBRAINZ_HEADERS = {
    "User-Agent": "kikusan/0.23.1 (https://github.com/jumate/kikusan)",
    "Accept": "application/json",
}
_MUSICBRAINZ_LOCK = threading.Lock()
_last_musicbrainz_request = 0.0

_TRAILING_VIDEO_SUFFIX_RE = re.compile(
    r"\s*\[(?=[^\]]*\b(?:official|video|vinyl|vynil|visualizer|lyrics|audio|hd|4k)\b)"
    r"[^\]]*\]\s*$",
    re.IGNORECASE,
)
_TRAILING_PARENTHETICAL_RE = re.compile(r"\s*\(([^()]*)\)\s*$")


def _clean_artist_name(artist: str) -> str:
    """Remove common channel labels surrounding an artist name.

    Delegates to the centralised cleaner (regex + blacklist from
    ``artistas_ruido.json``) so download, tagging, retag and the proxies share
    the same noise list.
    """
    return limpiar_artista(artist)


def _artist_key(artist: str) -> str:
    return re.sub(r"[\W_]+", "", artist.casefold())


def _title_prefix_matches_artist(prefix: str, artist: str) -> bool:
    prefix_key = _artist_key(prefix)
    if len(prefix_key) < 3:
        return False

    artist_names = re.split(r"[,;]", artist)
    for name in artist_names:
        artist_key = _artist_key(_clean_artist_name(name))
        if artist_key == prefix_key or artist_key == f"{prefix_key}tv":
            return True
    return False


def _clean_download_title(title: str, artist: str) -> tuple[str, str, list[str]]:
    """Clean title and artist, moving trailing parentheticals to comments."""
    original = title.strip()
    cleaned = original
    clean_artist = _clean_artist_name(artist)
    comments = []

    separator = re.search(r"\s+[-\u2013\u2014]\s+", cleaned)
    if separator:
        artist_prefix = cleaned[: separator.start()].strip()
        if _title_prefix_matches_artist(artist_prefix, artist):
            clean_artist = artist_prefix
            cleaned = cleaned[separator.end() :].strip()

    while match := _TRAILING_PARENTHETICAL_RE.search(cleaned):
        comment = match.group(1).strip()
        without_parenthetical = cleaned[: match.start()].strip()
        if not without_parenthetical:
            break
        if comment:
            comments.insert(0, comment)
        cleaned = without_parenthetical

    while True:
        without_suffix = _TRAILING_VIDEO_SUFFIX_RE.sub("", cleaned).strip()
        if without_suffix == cleaned or not without_suffix:
            break
        cleaned = without_suffix

    return cleaned or original, clean_artist, comments


_YOUTUBE_URL_RE = re.compile(
    r"https?://(?:(?:www|music)\.)?youtube\.com/watch\?v=[A-Za-z0-9_-]+"
    r"|https?://youtu\.be/[A-Za-z0-9_-]+"
)


_YOUTUBE_VIDEO_ID_RE = re.compile(
    r"((?:youtube\.com/watch\?v=|youtu\.be/))[A-Za-z0-9_-]{11}"
)


def _find_youtube_url(texts: list[str]) -> str | None:
    for text in texts:
        match = _YOUTUBE_URL_RE.search(text)
        if match:
            return match.group(0)
    return None


def update_youtube_url(file_path: Path | str, video_id: str) -> bool:
    """Point the YouTube URL tags of an existing file at `video_id`.

    Used when an already downloaded file is reused for a different video_id
    (the playlist now references the same song with another video). Only the
    id inside existing YouTube URLs (comment/description/purl) is replaced;
    title annotations in the comment are preserved.
    """
    file_path = Path(file_path)
    try:
        audio = File(file_path, easy=True)
        if audio is None or audio.tags is None:
            return False

        changed = False
        for key in ("comment", "description", "purl"):
            values = audio.get(key, [])
            if isinstance(values, str):
                values = [values]
            updated = []
            for value in values:
                if not isinstance(value, str):
                    updated.append(value)
                    continue
                new_value = _YOUTUBE_VIDEO_ID_RE.sub(
                    lambda match: match.group(1) + video_id, value
                )
                if new_value != value:
                    changed = True
                updated.append(new_value)
            if updated != values:
                audio[key] = updated

        if changed:
            audio.save()
            logger.info("Updated YouTube URL to %s for %s", video_id, file_path.name)
        return changed
    except Exception as error:
        logger.warning("Failed to update YouTube URL for %s: %s", file_path.name, error)
        return False


def _youtube_url_from_tags(audio) -> str | None:
    for key in ("description", "purl"):
        try:
            values = audio.get(key, [])
        except Exception:
            continue
        if isinstance(values, str):
            values = [values]
        url = _find_youtube_url([v for v in values if isinstance(v, str)])
        if url:
            return url
    return None


def _append_comments(audio, comments: list[str]) -> None:
    tags = getattr(audio, "tags", None)
    if isinstance(tags, ID3):
        if not comments:
            return
        frames = tags.getall("COMM")
        existing = {
            text.strip().casefold()
            for frame in frames
            for text in frame.text
        }
        for comment in comments:
            if comment.casefold() not in existing:
                if frames:
                    frame = frames[0]
                    if frame.text:
                        frame.text[0] = f"{frame.text[0].rstrip()}; {comment}"
                    else:
                        frame.text.append(comment)
                else:
                    frame = COMM(encoding=3, lang="eng", desc="", text=comment)
                    tags.add(frame)
                    frames.append(frame)
                existing.add(comment.casefold())
        return

    existing_comments = audio.get("comment", [])
    if isinstance(existing_comments, str):
        existing_comments = [existing_comments]
    existing_comments = [
        value for value in existing_comments
        if isinstance(value, str) and value.strip()
    ]

    url = _find_youtube_url(existing_comments) or _youtube_url_from_tags(audio)

    # Keep the YouTube URL and place the title annotations in front of it so
    # they never replace the URL (e.g. "Remasterizado" before the watch link).
    updated_comments = [
        value for value in existing_comments
        if not _YOUTUBE_URL_RE.search(value)
    ]
    existing = {value.strip().casefold() for value in updated_comments}
    for comment in comments:
        if comment.casefold() not in existing:
            updated_comments.append(comment)
            existing.add(comment.casefold())
    if url:
        updated_comments.append(url)

    if updated_comments != existing_comments:
        audio["comment"] = updated_comments


def _lookup_itunes_genre(artist: str, title: str) -> str | None:
    try:
        response = httpx.get(
            "https://itunes.apple.com/search",
            params={"term": f"{artist} {title}", "entity": "song", "country": "ES", "limit": 1},
            timeout=8,
        )
        response.raise_for_status()
        results = response.json().get("results", [])
        if results:
            genre = results[0].get("primaryGenreName")
            if isinstance(genre, str) and genre.strip() and genre.lower() != "music":
                return genre.strip()
    except (httpx.HTTPError, ValueError, AttributeError, IndexError, TypeError) as error:
        logger.warning("iTunes genre lookup failed for %s - %s: %s", artist, title, error)
    return None


def _lookup_deezer_genre(artist: str, title: str) -> str | None:
    try:
        response = httpx.get(
            "https://api.deezer.com/search",
            params={"q": f'artist:"{artist}" track:"{title}"', "limit": 1},
            timeout=8,
        )
        response.raise_for_status()
        results = response.json().get("data", [])
        if not results:
            return None

        album_id = results[0].get("album", {}).get("id")
        if not album_id:
            return None

        response = httpx.get(f"https://api.deezer.com/album/{album_id}", timeout=8)
        response.raise_for_status()
        genres = response.json().get("genres", {}).get("data", [])
        if genres:
            genre = genres[0].get("name")
            if isinstance(genre, str) and genre.strip() and genre.lower() != "music":
                return genre.strip()
    except (httpx.HTTPError, ValueError, AttributeError, IndexError, TypeError) as error:
        logger.warning("Deezer genre lookup failed for %s - %s: %s", artist, title, error)
    return None


def _request_musicbrainz(url: str, params: dict[str, str]) -> dict:
    global _last_musicbrainz_request

    with _MUSICBRAINZ_LOCK:
        delay = 1.1 - (time.monotonic() - _last_musicbrainz_request)
        if delay > 0:
            time.sleep(delay)
        try:
            response = httpx.get(
                url, params=params, headers=_MUSICBRAINZ_HEADERS, timeout=8
            )
            response.raise_for_status()
            return response.json()
        finally:
            _last_musicbrainz_request = time.monotonic()


def _top_musicbrainz_tag(tags: list[dict]) -> str | None:
    ranked_tags = sorted(tags, key=lambda tag: tag.get("count", 0), reverse=True)
    if not ranked_tags:
        return None
    name = ranked_tags[0].get("name")
    if isinstance(name, str) and name.strip() and name.lower() != "music":
        return name.strip()
    return None


def _lookup_musicbrainz_genre(artist: str, title: str) -> str | None:
    try:
        recording_data = _request_musicbrainz(
            "https://musicbrainz.org/ws/2/recording/",
            {"query": f'artist:"{artist}" AND recording:"{title}"', "fmt": "json", "limit": "1"},
        )
        recordings = recording_data.get("recordings", [])
        if recordings and recordings[0].get("tags"):
            genre = _top_musicbrainz_tag(recordings[0]["tags"])
            if genre:
                return genre

        artist_data = _request_musicbrainz(
            "https://musicbrainz.org/ws/2/artist/",
            {"query": f'artist:"{artist}"', "fmt": "json", "limit": "1"},
        )
        artists = artist_data.get("artists", [])
        if artists and artists[0].get("tags"):
            return _top_musicbrainz_tag(artists[0]["tags"])
    except (httpx.HTTPError, ValueError, AttributeError, IndexError, TypeError) as error:
        logger.warning("MusicBrainz genre lookup failed for %s - %s: %s", artist, title, error)
    return None


def get_music_genre(artist: str, title: str) -> str | None:
    """Look up a specific genre, preferring iTunes, then Deezer, then MusicBrainz.

    The provider name is normalised (see ``kikusan.genres``): translated to the
    canonical Spanish name (``Alternativa y rock en español`` -> ``Rock
    Español``) and generic junk (``People & Blogs``, ``Music``) discarded so the
    next provider is tried.
    """
    for lookup in (_lookup_itunes_genre, _lookup_deezer_genre, _lookup_musicbrainz_genre):
        genre = lookup(artist, title)
        if not genre:
            continue
        normalizado = normalizar_genero(genre)
        if normalizado:
            return normalizado
        logger.info(
            "Discarding generic genre %r for %s - %s", genre, artist, title
        )
    logger.info("No genre found for %s - %s", artist, title)
    return None


def apply_download_metadata(file_path: Path | str, title: str, artist: str) -> bool:
    """Clean title and artist tags, preserving title annotations as comments."""
    file_path = Path(file_path)
    clean_title, clean_artist, title_comments = _clean_download_title(title, artist)
    if not clean_title:
        logger.warning("Skipping metadata update for %s: song title is empty", file_path.name)
        return False

    clean_artist = resolve_artist(clean_artist, clean_title, filename=file_path.name)

    try:
        audio = File(file_path, easy=True)
        if audio is None:
            logger.warning("Could not read audio tags from %s", file_path.name)
            return False

        audio["title"] = [clean_title]
        if clean_artist:
            audio["artist"] = [clean_artist]
        _append_comments(audio, title_comments)
        current_genres = audio.get("genre", [])
        specific_genres = [
            value
            for value in current_genres
            if value.strip().lower() not in {"", "music", "unknown", "desconocido"}
        ]
        genre = (
            get_music_genre(clean_artist, clean_title)
            if clean_artist and not specific_genres
            else None
        )
        if genre:
            audio["genre"] = [genre]
        elif specific_genres:
            normalizados: list[str] = []
            for value in specific_genres:
                limpio = normalizar_genero(value)
                if limpio and limpio not in normalizados:
                    normalizados.append(limpio)
            if normalizados:
                if normalizados != current_genres:
                    audio["genre"] = normalizados
            elif current_genres:
                del audio["genre"]
        elif current_genres:
            del audio["genre"]
        audio.save()
    except Exception as error:
        logger.warning("Failed to update song metadata for %s: %s", file_path.name, error)
        return False

    logger.info("Updated song title and genre for %s", file_path.name)
    return True
