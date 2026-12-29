"""Playlist synchronization logic."""

import logging
import re
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import yt_dlp

from kikusan.config import get_config
from kikusan.cron.config import PlaylistConfig
from kikusan.cron.state import PlaylistState, TrackState, get_state_dir, load_state, save_state
from kikusan.download import download
from kikusan.metadata_enrichment import apply_download_metadata
from kikusan.playlist import add_to_m3u, rebuild_m3u
from kikusan.reference_checker import get_navidrome_protection_cache, is_safe_to_delete
from kikusan.unavailable import (
    get_unavailable_record,
    is_on_cooldown,
    is_rate_limited_error,
    is_unavailable_error,
    record_unavailable,
    restore_unavailable_record,
)
from kikusan.yt_dlp_wrapper import extract_info_with_retry

logger = logging.getLogger(__name__)


@dataclass
class SyncResult:
    """Result of a playlist sync operation."""

    downloaded: int
    skipped: int
    deleted: int
    failed: int



def _youtube_music_playlist_id(url: str) -> str | None:
    """Playlist id for a YouTube Music playlist URL; None for anything else."""
    if not url:
        return None
    parsed = urllib.parse.urlparse(url)
    if "youtube.com" not in (parsed.netloc or ""):
        return None
    if parsed.path.rstrip("/") != "/playlist":
        return None
    values = urllib.parse.parse_qs(parsed.query).get("list")
    return values[0] if values else None


def _normalize_title(title: str) -> str:
    text = unicodedata.normalize("NFKD", title or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(text.casefold().split())


def _base_title(title: str) -> str:
    return " ".join(re.sub(r"\s*[(\[].*?[)\]]", " ", title).split())


def _artist_keys(artist: str) -> set[str]:
    """Comparable artist names: no '- Topic', split on separators."""
    text = unicodedata.normalize("NFKD", artist or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    text = text.split(" - topic")[0]
    parts = re.split(r"\s*(?:,|;|&|/| feat\.? )\s*", text)
    return {" ".join(p.split()) for p in parts if p.strip()}


class YoutubeMusicAlternativeIds:
    """Resolves the playable id for a YouTube Music playlist entry.

    yt-dlp can return, for some YouTube Music playlist entries, the id of a
    "video" that is no longer available instead of the id of the song the
    YouTube Music UI shows (same title). When a download fails as unavailable,
    this resolver looks the playlist up with ytmusicapi and returns the
    alternative id for the same title, if it is playable.
    """

    def __init__(self) -> None:
        self._entries: dict[str, list[tuple[str, str, list[str]]]] = {}
        self._playable: dict[str, bool] = {}
        self._client = None

    def _ytm(self):
        if self._client is None:
            from ytmusicapi import YTMusic

            self._client = YTMusic()
        return self._client

    def _playlist_entries(self, playlist_id: str) -> list[tuple[str, str, list[str]]]:
        if playlist_id not in self._entries:
            entries: list[tuple[str, str, list[str]]] = []
            try:
                playlist = self._ytm().get_playlist(playlist_id, limit=None) or {}
                for track in playlist.get("tracks", []):
                    video_id = track.get("videoId")
                    title = track.get("title") or ""
                    artists = [
                        str(a.get("name"))
                        for a in (track.get("artists") or [])
                        if isinstance(a, dict) and a.get("name")
                    ]
                    if video_id and title:
                        entries.append((title, video_id, artists))
            except Exception as exc:
                logger.warning(
                    "Could not list YouTube Music playlist %s for alternative ids: %s",
                    playlist_id,
                    exc,
                )
            self._entries[playlist_id] = entries
        return self._entries[playlist_id]

    def _is_playable(self, video_id: str) -> bool:
        if video_id not in self._playable:
            try:
                song = self._ytm().get_song(video_id) or {}
                status = (song.get("playabilityStatus") or {}).get("status")
                self._playable[video_id] = status == "OK"
            except Exception as exc:
                logger.debug("YouTube Music get_song(%s) failed: %s", video_id, exc)
                self._playable[video_id] = False
        return self._playable[video_id]

    def resolve(
        self,
        playlist_url: str,
        title: str,
        bad_video_id: str,
        artist: str | None = None,
    ) -> str | None:
        playlist_id = _youtube_music_playlist_id(playlist_url)
        if not playlist_id:
            return None
        wanted = _normalize_title(title)
        wanted_base = _base_title(wanted)
        if not wanted:
            return None

        entries = self._playlist_entries(playlist_id)
        for matcher in (
            lambda other: _normalize_title(other) == wanted,
            lambda other: _base_title(_normalize_title(other)) == wanted_base,
        ):
            candidates = [
                video_id
                for other_title, video_id, _artists in entries
                if video_id != bad_video_id and matcher(other_title)
            ]
            if len(candidates) > 1 and artist:
                by_artist = [
                    video_id
                    for video_id in candidates
                    if self._artist_matches(playlist_id, video_id, artist)
                ]
                if by_artist:
                    candidates = by_artist
            if len(candidates) == 1 and self._is_playable(candidates[0]):
                return candidates[0]
            if candidates:
                # Ambiguous or the candidate is not playable: do not guess.
                return None
        return None

    def _artist_matches(self, playlist_id: str, video_id: str, artist: str) -> bool:
        wanted = _artist_keys(artist)
        for _title, entry_id, artists in self._playlist_entries(playlist_id):
            if entry_id != video_id:
                continue
            return bool(wanted & _artist_keys(", ".join(artists)))
        return False


def sync_playlist(
    playlist_config: PlaylistConfig,
    download_dir: Path,
    audio_format: str,
    filename_template: str,
    organization_mode: str = "flat",
    use_primary_artist: bool = False,
    purge_rating: int | None = None,
) -> SyncResult:
    """
    Synchronize a playlist with its configured source.

    Args:
        playlist_config: Playlist configuration
        download_dir: Download directory
        audio_format: Audio format (opus, mp3, flac)
        filename_template: Filename template for downloads
        organization_mode: File organization mode ("flat" or "album")
        use_primary_artist: Extract primary artist for folder (before feat., &, etc.)
        purge_rating: Optionally delete playlist tracks with this Navidrome rating

    Returns:
        SyncResult with counts of operations performed
    """
    logger.info("Starting sync for playlist: %s", playlist_config.name)

    config = get_config()
    state_dir = get_state_dir(config.data_dir)

    try:
        # Fetch current tracks from URL
        current_tracks = fetch_current_tracks(playlist_config.url)
        if not current_tracks and purge_rating is None:
            logger.warning("No tracks found in playlist: %s", playlist_config.name)
            return SyncResult(downloaded=0, skipped=0, deleted=0, failed=0)

        logger.info("Found %d track(s) in playlist", len(current_tracks))

        # Load existing state
        state = load_state(state_dir, playlist_config.name)
        if not state:
            # Create fresh state
            state = PlaylistState(
                playlist_name=playlist_config.name,
                url=playlist_config.url,
                last_check=datetime.now().isoformat(),
                tracks=[],
            )
            logger.info("Created fresh state for playlist: %s", playlist_config.name)

        # Compare tracks
        new_tracks, removed_tracks = compare_tracks(current_tracks, state)

        logger.info(
            "Changes detected: %d new, %d removed",
            len(new_tracks),
            len(removed_tracks),
        )

        # Download new tracks
        download_result = download_new_tracks(
            new_tracks,
            download_dir,
            audio_format,
            filename_template,
            state,
            organization_mode,
            use_primary_artist,
            playlist_url=playlist_config.url,
        )

        deleted_count = 0
        if purge_rating is not None:
            deleted_count = _purge_rated_tracks(
                state, config.data_dir, purge_rating
            )

        # Remove old tracks if sync=true
        if playlist_config.sync and removed_tracks:
            deleted_count += remove_old_tracks(
                removed_tracks, state, download_dir, config.data_dir
            )

        # Update M3U playlist
        update_m3u_playlist(playlist_config.name, state, download_dir)

        # Update and save state
        state.url = playlist_config.url
        state.last_check = datetime.now().isoformat()
        save_state(state_dir, state)

        result = SyncResult(
            downloaded=download_result["downloaded"],
            skipped=download_result["skipped"],
            deleted=deleted_count,
            failed=download_result["failed"],
        )

        logger.info(
            "Sync completed for %s: %d downloaded, %d skipped, %d deleted, %d failed",
            playlist_config.name,
            result.downloaded,
            result.skipped,
            result.deleted,
            result.failed,
        )

        return result

    except Exception as e:
        logger.error("Sync failed for %s: %s", playlist_config.name, e)
        return SyncResult(downloaded=0, skipped=0, deleted=0, failed=1)


def _purge_rated_tracks(
    state: PlaylistState, data_dir: Path, rating: int
) -> int:
    """Delete locally downloaded tracks from this playlist with the exact rating."""
    from kikusan.navidrome import (
        NavidromeSong,
        get_navidrome_client,
        match_by_metadata,
        normalize_string,
    )

    client = get_navidrome_client()
    if not client:
        logger.warning(
            "Cannot purge %d-star tracks for %s: Navidrome is not configured",
            rating,
            state.playlist_name,
        )
        return 0

    protection_cache = get_navidrome_protection_cache()
    if not protection_cache.enabled:
        logger.warning(
            "Cannot purge %d-star tracks for %s: Navidrome protections unavailable",
            rating,
            state.playlist_name,
        )
        return 0

    rated_songs = client.get_songs_with_rating(rating)
    if not rated_songs:
        return 0

    deleted_count = 0
    deleted_paths: set[Path] = set()
    for song_data in rated_songs:
        navidrome_song = NavidromeSong(
            id=str(song_data.get("id", "")),
            path=str(song_data.get("path", "")),
            title=str(song_data.get("title", "")),
            artist=str(song_data.get("artist", "")),
        )
        navidrome_basename = normalize_string(Path(navidrome_song.path).stem)

        for track in state.tracks:
            file_path = Path(track.file_path)
            if file_path in deleted_paths or not file_path.is_file():
                continue

            path_matches = (
                bool(navidrome_basename)
                and normalize_string(file_path.stem) == navidrome_basename
            )
            metadata_matches = match_by_metadata(
                track.artist, track.title, navidrome_song
            )
            if not path_matches and not metadata_matches:
                continue

            if not is_safe_to_delete(
                file_path,
                data_dir,
                current_playlist_name=state.playlist_name,
                navidrome_cache=protection_cache,
                ignore_starred=True,
            ):
                logger.info(
                    "Skipping purge of %s because another source or keep playlist references it",
                    file_path.name,
                )
                break

            try:
                file_path.unlink()
                deleted_paths.add(file_path)
                deleted_count += 1
                logger.info(
                    "Purged %d-star track from %s: %s",
                    rating,
                    state.playlist_name,
                    file_path.name,
                )
            except OSError as e:
                logger.error("Failed to purge %s: %s", file_path, e)
                break

            try:
                file_path.with_suffix(".lrc").unlink()
            except FileNotFoundError:
                pass
            except OSError as e:
                logger.warning("Failed to delete lyrics %s: %s", file_path, e)
            break

    if deleted_count:
        client.trigger_scan()
    return deleted_count


def fetch_current_tracks(url: str) -> list[tuple[str, str, str]]:
    """
    Fetch current tracks from a playlist URL.

    Handles YouTube/YouTube Music and Deezer URLs.

    Args:
        url: Playlist URL

    Returns:
        List of tuples: (video_id, title, artist)
    """
    # Check if Deezer URL
    from kikusan.deezer import is_deezer_url

    if is_deezer_url(url):
        return _fetch_deezer_tracks(url)
    else:
        return _fetch_youtube_tracks(url)


_LOOSE_TITLE_RE = re.compile(r"[^a-z0-9]+")
_FEAT_PAREN_RE = re.compile(
    r"\s*[(\[]\s*(?:feat\.?|ft\.?|con)\b[^)\]]*[)\]]", re.IGNORECASE
)


def _loose_title(title: str) -> str:
    text = unicodedata.normalize("NFKD", title or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    return " ".join(_LOOSE_TITLE_RE.sub(" ", text).split())


def _titles_compatible(left: str, right: str) -> bool:
    a, b = _loose_title(left), _loose_title(right)
    if not a or not b:
        return False
    if a == b or a.startswith(b) or b.startswith(a):
        return True
    a = _loose_title(_FEAT_PAREN_RE.sub("", left or ""))
    b = _loose_title(_FEAT_PAREN_RE.sub("", right or ""))
    return bool(a and b and a == b)


def _youtube_music_entries(playlist_id: str) -> list[tuple[str, str]]:
    """(videoId, title) of the playlist as YouTube Music shows it."""
    try:
        from ytmusicapi import YTMusic

        playlist = YTMusic().get_playlist(playlist_id, limit=None) or {}
    except Exception as exc:
        logger.debug("Could not list YouTube Music playlist %s: %s", playlist_id, exc)
        return []
    return [
        (track.get("videoId") or "", track.get("title") or "")
        for track in playlist.get("tracks", [])
    ]


def _align_youtube_music_ids(
    tracks: list[tuple[str, str, str]], playlist_id: str
) -> list[tuple[str, str, str]]:
    """Use the ids YouTube Music shows for the playlist entries.

    yt-dlp sometimes returns the id of a dead "video" for a playlist entry
    while YouTube Music shows another (playable) id for the same song. The
    state stores the playable id, so without this every sync sees those tracks
    as new and removed again. Only the entries whose title matches at the same
    position are replaced; anything unexpected keeps the yt-dlp id.
    """
    entries = _youtube_music_entries(playlist_id)
    if not entries or len(entries) != len(tracks):
        return tracks
    aligned = []
    for (video_id, title, artist), (ytm_id, ytm_title) in zip(tracks, entries):
        if ytm_id and ytm_id != video_id and _titles_compatible(title, ytm_title):
            video_id = ytm_id
        aligned.append((video_id, title, artist))
    return aligned


def _fetch_youtube_tracks(url: str) -> list[tuple[str, str, str]]:
    """Fetch tracks from YouTube/YouTube Music playlist."""
    config = get_config()

    try:
        ydl_opts = {"quiet": True, "no_warnings": True, "extract_flat": True}
        info = extract_info_with_retry(
            ydl_opts=ydl_opts,
            url=url,
            download=False,
            cookie_file=config.cookie_file_path,
            config=config,
        )

        # Check if this is a playlist
        if info.get("_type") != "playlist" and "entries" not in info:
            # Single video, treat as one-item playlist
            video_id = info.get("id")
            title = info.get("title", "Unknown")
            artist = info.get("artist") or info.get("creator") or info.get("uploader", "Unknown")
            return [(video_id, title, artist)]

        # Extract tracks from playlist
        entries = info.get("entries", [])
        tracks = []
        for entry in entries:
            if not entry:
                continue
            video_id = entry.get("id")
            title = entry.get("title", "Unknown")
            artist = entry.get("artist") or entry.get("creator") or entry.get("uploader", "Unknown")
            if video_id:
                tracks.append((video_id, title, artist))

        playlist_id = _youtube_music_playlist_id(url)
        if playlist_id:
            tracks = _align_youtube_music_ids(tracks, playlist_id)

        return tracks

    except Exception as e:
        logger.error("Failed to fetch YouTube playlist: %s", e)
        return []


def _fetch_deezer_tracks(url: str) -> list[tuple[str, str, str]]:
    """
    Fetch tracks from Deezer playlist and search YouTube Music.

    Returns video IDs from YouTube Music search results.
    """
    try:
        from kikusan.deezer import get_tracks_from_url
        from kikusan.search import search

        deezer_tracks = get_tracks_from_url(url)
        if not deezer_tracks:
            return []

        youtube_tracks = []
        for dz_track in deezer_tracks:
            # Search YouTube Music for this track
            results = search(dz_track.search_query, limit=1)
            if results:
                yt_track = results[0]
                youtube_tracks.append((yt_track.video_id, yt_track.title, yt_track.artist))
            else:
                logger.warning(
                    "Could not find on YouTube Music: %s - %s",
                    dz_track.artist,
                    dz_track.name,
                )

        return youtube_tracks

    except Exception as e:
        logger.error("Failed to fetch Deezer playlist: %s", e)
        return []


def compare_tracks(
    current: list[tuple[str, str, str]], state: PlaylistState
) -> tuple[list[tuple[str, str, str]], list[TrackState]]:
    """
    Compare current tracks with state to identify changes.

    Args:
        current: Current tracks from playlist
        state: Existing playlist state

    Returns:
        Tuple of (new_tracks, removed_tracks)
    """
    current_ids = {track[0] for track in current}
    state_ids = {track.video_id for track in state.tracks}

    new_ids = current_ids - state_ids
    removed_ids = state_ids - current_ids

    new_tracks = [t for t in current if t[0] in new_ids]
    removed_tracks = [t for t in state.tracks if t.video_id in removed_ids]

    return new_tracks, removed_tracks


def download_new_tracks(
    tracks: list[tuple[str, str, str]],
    download_dir: Path,
    audio_format: str,
    filename_template: str,
    state: PlaylistState,
    organization_mode: str = "flat",
    use_primary_artist: bool = False,
    playlist_url: str | None = None,
) -> dict:
    """
    Download new tracks and update state.

    Downloads are paced with a pause between tracks. A "Video unavailable"
    failure is treated as a throttling symptom first: the record is rolled back,
    the loop pauses and the track is retried once. If several consecutive tracks
    keep failing, the batch is aborted, rolling back those records, so the
    remaining tracks are left pending for the next run instead of being marked
    unavailable.

    Args:
        tracks: List of tuples (video_id, title, artist)
        download_dir: Download directory
        audio_format: Audio format
        filename_template: Filename template
        state: Playlist state to update
        organization_mode: File organization mode ("flat" or "album")
        use_primary_artist: Extract primary artist for folder (before feat., &, etc.)
        playlist_url: Playlist URL; when it is a YouTube Music playlist, an
            unavailable id returned by yt-dlp is retried with the playable id
            for the same title from the YouTube Music playlist listing.

    Returns:
        Dict with counts: downloaded, skipped, failed
    """
    downloaded = 0
    skipped = 0
    failed = 0

    from kikusan.config import (
        DEFAULT_DOWNLOAD_DELAY_SECONDS,
        DEFAULT_THROTTLE_BACKOFF_SECONDS,
        DEFAULT_THROTTLE_MAX_STREAK,
        get_config,
    )
    config = get_config()
    cooldown_hours = config.unavailable_cooldown_hours
    delay_seconds = float(
        getattr(config, "download_delay_seconds", DEFAULT_DOWNLOAD_DELAY_SECONDS)
    )
    backoff_seconds = float(
        getattr(config, "throttle_backoff_seconds", DEFAULT_THROTTLE_BACKOFF_SECONDS)
    )
    max_unavailable_streak = int(
        getattr(config, "throttle_max_streak", DEFAULT_THROTTLE_MAX_STREAK)
    )

    unavailable_streak = 0
    # Records overwritten during the current unavailable streak, for rollback.
    streak_records: list[tuple[str, dict | None]] = []
    alternatives = (
        YoutubeMusicAlternativeIds()
        if playlist_url and _youtube_music_playlist_id(playlist_url)
        else None
    )

    def _pause(seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)

    for i, (video_id, title, artist) in enumerate(tracks, 1):
        # Check if video is on unavailable cooldown
        if is_on_cooldown(config.data_dir, video_id, cooldown_hours):
            logger.info(
                "[%d/%d] Skipping (unavailable cooldown): %s - %s",
                i, len(tracks), artist, title,
            )
            skipped += 1
            continue

        logger.info("[%d/%d] Checking: %s - %s", i, len(tracks), artist, title)

        previous_record = get_unavailable_record(config.data_dir, video_id)
        succeeded = False
        unavailable_error = False
        was_existing = False
        alternative_tried = False

        def _mark_existing() -> None:
            nonlocal was_existing
            was_existing = True

        for attempt in (1, 2):
            try:
                audio_path = download(
                    video_id=video_id,
                    output_dir=download_dir,
                    audio_format=audio_format,
                    filename_template=filename_template,
                    fetch_lyrics=True,
                    organization_mode=organization_mode,
                    use_primary_artist=use_primary_artist,
                    cookie_file=config.cookie_file_path,
                    apply_replaygain=config.replaygain,
                    on_existing=_mark_existing,
                )

                if audio_path:
                    apply_download_metadata(audio_path, title, artist)

                    # Add to state
                    track_state = TrackState(
                        video_id=video_id,
                        title=title,
                        artist=artist,
                        file_path=str(audio_path),
                        downloaded_at=datetime.now().isoformat(),
                    )
                    state.tracks.append(track_state)
                    if was_existing:
                        skipped += 1
                    else:
                        downloaded += 1
                    succeeded = True
                else:
                    # download() returned None (file not found after download)
                    failed += 1

                break

            except Exception as e:
                logger.error("Failed to download %s - %s: %s", artist, title, e)
                is_unavailable = is_unavailable_error(str(e))
                is_rate_limit = is_rate_limited_error(str(e))

                if is_unavailable and alternatives is not None and not alternative_tried:
                    alternative_tried = True
                    alternative = alternatives.resolve(playlist_url, title, video_id, artist)
                    if alternative and alternative != video_id:
                        logger.warning(
                            "Video id %s is unavailable; retrying with the YouTube Music "
                            "id %s: %s - %s",
                            video_id, alternative, artist, title,
                        )
                        restore_unavailable_record(config.data_dir, video_id, previous_record)
                        video_id = alternative
                        previous_record = get_unavailable_record(config.data_dir, video_id)
                        continue

                is_throttle = is_unavailable or is_rate_limit

                if is_throttle and attempt == 1:
                    # A lone "Video unavailable" inside a large batch is usually
                    # YouTube throttling/bot heuristics, not a dead video: undo the
                    # optimistic record, pause and retry once.
                    logger.warning(
                        "Possible YouTube throttling (%s); pausing "
                        "%.0fs before retrying: %s - %s",
                        "rate-limited" if is_rate_limit else "Video unavailable",
                        backoff_seconds, artist, title,
                    )
                    if is_unavailable:
                        restore_unavailable_record(config.data_dir, video_id, previous_record)
                    _pause(backoff_seconds)
                    continue

                failed += 1
                unavailable_error = is_throttle
                if is_unavailable:
                    # Record unavailable videos for cooldown
                    record_unavailable(
                        config.data_dir, video_id, str(e), title=title, artist=artist
                    )
                break

        if succeeded:
            if previous_record is not None:
                # Downloadable again: drop any stale cooldown record
                restore_unavailable_record(config.data_dir, video_id, None)
            unavailable_streak = 0
            streak_records.clear()
        elif unavailable_error:
            unavailable_streak += 1
            streak_records.append((video_id, previous_record))
            if max_unavailable_streak and unavailable_streak >= max_unavailable_streak:
                logger.warning(
                    "Aborting batch after %d consecutive unavailable tracks: YouTube is "
                    "likely throttling this host. %d track(s) left pending for the next run.",
                    unavailable_streak,
                    len(tracks) - i,
                )
                for failed_video_id, record in streak_records:
                    restore_unavailable_record(config.data_dir, failed_video_id, record)
                break
        else:
            unavailable_streak = 0
            streak_records.clear()

        if i < len(tracks):
            _pause(delay_seconds)

    return {"downloaded": downloaded, "skipped": skipped, "failed": failed}


def remove_old_tracks(
    tracks: list[TrackState],
    state: PlaylistState,
    download_dir: Path,
    data_dir: Path | None = None,
) -> int:
    """
    Remove tracks that are no longer in the playlist.

    Only deletes files if they are not referenced by other playlists or plugins.
    Deletes audio files, .lrc files, and removes from state.

    Args:
        tracks: Tracks to remove
        state: Playlist state to update
        download_dir: Download directory (used to check cross-references)
        data_dir: Data directory for state files (defaults to config.data_dir)

    Returns:
        Number of tracks deleted
    """
    if data_dir is None:
        from kikusan.config import get_config
        data_dir = get_config().data_dir
    deleted_count = 0
    skipped_count = 0

    # Fetch Navidrome protection data once for batch
    navidrome_cache = get_navidrome_protection_cache()

    for track in tracks:
        logger.info("Removing: %s - %s", track.artist, track.title)

        file_path = Path(track.file_path)

        # Check if file is referenced by other playlists/plugins
        if file_path.exists():
            if not is_safe_to_delete(
                file_path,
                data_dir,
                current_playlist_name=state.playlist_name,
                navidrome_cache=navidrome_cache,
            ):
                logger.info(
                    "Skipping deletion of %s (referenced by other playlists/plugins)",
                    file_path.name,
                )
                skipped_count += 1
                # Still remove from current playlist state
                state.tracks = [t for t in state.tracks if t.video_id != track.video_id]
                continue

            # Safe to delete - no other references
            try:
                file_path.unlink()
                logger.debug("Deleted: %s", file_path)
                deleted_count += 1
            except Exception as e:
                logger.error("Failed to delete %s: %s", file_path, e)
                continue

            # Delete .lrc file if exists
            lrc_path = file_path.with_suffix(".lrc")
            try:
                lrc_path.unlink()
                logger.debug("Deleted lyrics: %s", lrc_path)
            except FileNotFoundError:
                pass  # Already deleted, that's fine
            except Exception as e:
                logger.warning("Failed to delete lyrics %s: %s", lrc_path, e)

        # Remove from state
        state.tracks = [t for t in state.tracks if t.video_id != track.video_id]

    if skipped_count > 0:
        logger.info(
            "Skipped deletion of %d file(s) referenced by other sources",
            skipped_count,
        )

    return deleted_count


def update_m3u_playlist(
    playlist_name: str, state: PlaylistState, download_dir: Path
) -> None:
    """
    Update M3U playlist file with current tracks.

    Rebuilds the playlist from current state to maintain order.

    Args:
        playlist_name: Playlist name
        state: Current playlist state
        download_dir: Download directory
    """
    if not state.tracks:
        logger.debug("No tracks in state, skipping M3U update")
        return

    # Get all file paths that actually exist
    file_paths = []
    for track in state.tracks:
        path = Path(track.file_path)
        if path.exists():
            file_paths.append(path)
        else:
            logger.warning("Track file not found: %s", path)

    try:
        rebuild_m3u(file_paths, playlist_name, download_dir)
        logger.debug("Updated M3U playlist: %s.m3u", playlist_name)
    except Exception as e:
        logger.error("Failed to update M3U playlist: %s", e)
