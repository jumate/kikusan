from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from kikusan.cron.state import PlaylistState, TrackState
from kikusan.unavailable import load_unavailable, record_unavailable
from kikusan.cron.sync import (
    _fetch_youtube_tracks,
    _purge_rated_tracks,
    download_new_tracks,
    sync_playlist,
)
from kikusan.models.cron import PlaylistConfig


def test_fetch_youtube_tracks_uses_creator_before_uploader(monkeypatch):
    config = SimpleNamespace(cookie_file_path=None)
    monkeypatch.setattr("kikusan.cron.sync.get_config", lambda: config)
    monkeypatch.setattr(
        "kikusan.cron.sync.extract_info_with_retry",
        lambda **_kwargs: {
            "_type": "playlist",
            "entries": [
                {
                    "id": "video-id",
                    "title": "Bananarama - Cruel Summer",
                    "creator": "London Records, BananaramaOfficial",
                    "uploader": "London Records",
                }
            ],
        },
    )

    assert _fetch_youtube_tracks("https://www.youtube.com/playlist?list=test") == [
        ("video-id", "Bananarama - Cruel Summer", "London Records, BananaramaOfficial")
    ]


def test_download_new_tracks_applies_metadata_enrichment(tmp_path):
    audio_path = tmp_path / "song.opus"
    state = PlaylistState(
        playlist_name="test",
        url="https://music.youtube.com/playlist?list=test",
        last_check="",
        tracks=[],
    )
    config = SimpleNamespace(
        data_dir=tmp_path,
        unavailable_cooldown_hours=24,
        cookie_file_path=None,
        replaygain=False,
    )

    with (
        patch("kikusan.config.get_config", return_value=config),
        patch("kikusan.cron.sync.is_on_cooldown", return_value=False),
        patch("kikusan.cron.sync.download", return_value=audio_path),
        patch("kikusan.cron.sync.apply_download_metadata") as apply_metadata,
    ):
        result = download_new_tracks(
            [("video-id", "Soldier Of Fortune (2009 Digital Remaster)", "Deep Purple")],
            tmp_path,
            "opus",
            "%(title)s.%(ext)s",
            state,
        )

    assert result == {"downloaded": 1, "skipped": 0, "failed": 0}
    apply_metadata.assert_called_once_with(
        audio_path, "Soldier Of Fortune (2009 Digital Remaster)", "Deep Purple"
    )
    assert state.tracks[0].file_path == str(audio_path)


def test_purge_rated_tracks_deletes_audio_and_lyrics_but_keeps_state(tmp_path):
    audio_path = tmp_path / "Artist - Song.opus"
    lyrics_path = audio_path.with_suffix(".lrc")
    audio_path.touch()
    lyrics_path.touch()
    state = PlaylistState(
        playlist_name="test",
        url="https://music.youtube.com/playlist?list=test",
        last_check="",
        tracks=[
            TrackState(
                video_id="video-id",
                title="Song",
                artist="Artist",
                file_path=str(audio_path),
                downloaded_at="",
            )
        ],
    )
    navidrome_client = Mock()
    navidrome_client.get_songs_with_rating.return_value = [
        {
            "id": "song-id",
            "path": str(audio_path),
            "title": "Song",
            "artist": "Artist",
            "rating": 1,
        }
    ]

    with (
        patch(
            "kikusan.navidrome.get_navidrome_client",
            return_value=navidrome_client,
        ),
        patch(
            "kikusan.cron.sync.get_navidrome_protection_cache",
            return_value=SimpleNamespace(enabled=True),
        ),
        patch("kikusan.cron.sync.is_safe_to_delete", return_value=True),
    ):
        deleted = _purge_rated_tracks(state, tmp_path, 1)

    assert deleted == 1
    assert not audio_path.exists()
    assert not lyrics_path.exists()
    assert len(state.tracks) == 1
    navidrome_client.trigger_scan.assert_called_once_with()


def test_purge_rated_tracks_preserves_files_referenced_elsewhere(tmp_path):
    audio_path = tmp_path / "Artist - Song.opus"
    audio_path.touch()
    state = PlaylistState(
        playlist_name="test",
        url="https://music.youtube.com/playlist?list=test",
        last_check="",
        tracks=[
            TrackState(
                video_id="video-id",
                title="Song",
                artist="Artist",
                file_path=str(audio_path),
                downloaded_at="",
            )
        ],
    )
    navidrome_client = Mock()
    navidrome_client.get_songs_with_rating.return_value = [
        {
            "id": "song-id",
            "path": str(audio_path),
            "title": "Song",
            "artist": "Artist",
            "rating": 1,
        }
    ]

    with (
        patch(
            "kikusan.navidrome.get_navidrome_client",
            return_value=navidrome_client,
        ),
        patch(
            "kikusan.cron.sync.get_navidrome_protection_cache",
            return_value=SimpleNamespace(enabled=True),
        ),
        patch("kikusan.cron.sync.is_safe_to_delete", return_value=False),
    ):
        deleted = _purge_rated_tracks(state, tmp_path, 1)

    assert deleted == 0
    assert audio_path.exists()
    navidrome_client.trigger_scan.assert_not_called()


def test_sync_playlist_uses_configured_purge_rating(tmp_path):
    playlist_config = PlaylistConfig(
        name="test",
        url="https://music.youtube.com/playlist?list=test",
        sync=False,
        schedule="0 6 * * *",
        purge_rating=1,
    )
    state_dir = tmp_path / "state"
    state = PlaylistState(
        playlist_name="test",
        url=playlist_config.url,
        last_check="",
        tracks=[],
    )
    config = SimpleNamespace(data_dir=tmp_path)

    with (
        patch("kikusan.cron.sync.get_config", return_value=config),
        patch("kikusan.cron.sync.get_state_dir", return_value=state_dir),
        patch("kikusan.cron.sync.fetch_current_tracks", return_value=[]),
        patch("kikusan.cron.sync.load_state", return_value=state),
        patch("kikusan.cron.sync.compare_tracks", return_value=([], [])),
        patch(
            "kikusan.cron.sync.download_new_tracks",
            return_value={"downloaded": 0, "skipped": 0, "failed": 0},
        ),
        patch("kikusan.cron.sync._purge_rated_tracks", return_value=1) as purge,
        patch("kikusan.cron.sync.update_m3u_playlist"),
        patch("kikusan.cron.sync.save_state"),
    ):
        result = sync_playlist(
            playlist_config,
            tmp_path,
            "opus",
            "%(title)s.%(ext)s",
            purge_rating=playlist_config.purge_rating,
        )

    assert result.deleted == 1
    purge.assert_called_once_with(state, tmp_path, 1)


UNAVAILABLE_ERROR = (
    "ERROR: [youtube] video-id: Video unavailable. This video is not available"
)


def _throttle_config(tmp_path, **overrides):
    config = SimpleNamespace(
        data_dir=tmp_path,
        unavailable_cooldown_hours=24,
        cookie_file_path=None,
        replaygain=False,
        download_delay_seconds=0.0,
        throttle_backoff_seconds=30.0,
        throttle_max_streak=3,
    )
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def _empty_state():
    return PlaylistState(
        playlist_name="test",
        url="https://music.youtube.com/playlist?list=test",
        last_check="",
        tracks=[],
    )


def test_download_new_tracks_retries_unavailable_after_backoff(tmp_path):
    audio_path = tmp_path / "song.opus"
    state = _empty_state()
    config = _throttle_config(tmp_path)
    calls = {"n": 0}

    def fake_download(**_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            record_unavailable(tmp_path, "video-id", UNAVAILABLE_ERROR)
            raise RuntimeError(UNAVAILABLE_ERROR)
        return audio_path

    with (
        patch("kikusan.config.get_config", return_value=config),
        patch("kikusan.cron.sync.is_on_cooldown", return_value=False),
        patch("kikusan.cron.sync.download", side_effect=fake_download),
        patch("kikusan.cron.sync.apply_download_metadata"),
        patch("kikusan.cron.sync.time.sleep") as sleep,
    ):
        result = download_new_tracks(
            [("video-id", "Song", "Artist")],
            tmp_path,
            "opus",
            "%(title)s.%(ext)s",
            state,
        )

    assert result == {"downloaded": 1, "skipped": 0, "failed": 0}
    assert calls["n"] == 2
    sleep.assert_called_once_with(30.0)
    assert load_unavailable(tmp_path) == {}


def test_download_new_tracks_aborts_batch_on_unavailable_streak(tmp_path):
    state = _empty_state()
    config = _throttle_config(tmp_path, throttle_backoff_seconds=0.0)
    tracks = [(f"vid-{n}", f"Song {n}", "Artist") for n in range(4)]
    attempts = []

    def fake_download(**kwargs):
        attempts.append(kwargs["video_id"])
        record_unavailable(tmp_path, kwargs["video_id"], UNAVAILABLE_ERROR)
        raise RuntimeError(UNAVAILABLE_ERROR)

    with (
        patch("kikusan.config.get_config", return_value=config),
        patch("kikusan.cron.sync.is_on_cooldown", return_value=False),
        patch("kikusan.cron.sync.download", side_effect=fake_download),
        patch("kikusan.cron.sync.apply_download_metadata"),
        patch("kikusan.cron.sync.time.sleep") as sleep,
    ):
        result = download_new_tracks(
            tracks, tmp_path, "opus", "%(title)s.%(ext)s", state
        )

    assert result == {"downloaded": 0, "skipped": 0, "failed": 3}
    assert attempts == ["vid-0", "vid-0", "vid-1", "vid-1", "vid-2", "vid-2"]
    assert load_unavailable(tmp_path) == {}
    sleep.assert_not_called()


RATE_LIMIT_ERROR = (
    "ERROR: [youtube] video-id: Video unavailable. This content isn't available, "
    "try again later. The current session has been rate-limited by YouTube for "
    "up to an hour."
)


def test_download_new_tracks_treats_rate_limit_as_transient(tmp_path):
    state = _empty_state()
    config = _throttle_config(tmp_path, throttle_backoff_seconds=5.0)
    tracks = [(f"vid-{n}", f"Song {n}", "Artist") for n in range(4)]
    attempts = []

    def fake_download(**kwargs):
        attempts.append(kwargs["video_id"])
        raise RuntimeError(RATE_LIMIT_ERROR)

    with (
        patch("kikusan.config.get_config", return_value=config),
        patch("kikusan.cron.sync.is_on_cooldown", return_value=False),
        patch("kikusan.cron.sync.download", side_effect=fake_download),
        patch("kikusan.cron.sync.apply_download_metadata"),
        patch("kikusan.cron.sync.time.sleep") as sleep,
    ):
        result = download_new_tracks(
            tracks, tmp_path, "opus", "%(title)s.%(ext)s", state
        )

    assert result == {"downloaded": 0, "skipped": 0, "failed": 3}
    assert attempts == ["vid-0", "vid-0", "vid-1", "vid-1", "vid-2", "vid-2"]
    assert load_unavailable(tmp_path) == {}
    assert sleep.call_count == 3
    sleep.assert_called_with(5.0)


def test_download_new_tracks_counts_existing_file_as_skipped(tmp_path):
    audio_path = tmp_path / "song.opus"
    state = _empty_state()
    config = _throttle_config(tmp_path)

    def fake_download(**kwargs):
        kwargs["on_existing"]()
        return audio_path

    with (
        patch("kikusan.config.get_config", return_value=config),
        patch("kikusan.cron.sync.is_on_cooldown", return_value=False),
        patch("kikusan.cron.sync.download", side_effect=fake_download),
        patch("kikusan.cron.sync.apply_download_metadata"),
        patch("kikusan.cron.sync.time.sleep"),
    ):
        result = download_new_tracks(
            [("video-id", "Song", "Artist")],
            tmp_path,
            "opus",
            "%(title)s.%(ext)s",
            state,
        )

    assert result == {"downloaded": 0, "skipped": 1, "failed": 0}


def test_download_new_tracks_paces_between_downloads(tmp_path):
    audio_path = tmp_path / "song.opus"
    state = _empty_state()
    config = _throttle_config(tmp_path, download_delay_seconds=2.5)

    with (
        patch("kikusan.config.get_config", return_value=config),
        patch("kikusan.cron.sync.is_on_cooldown", return_value=False),
        patch("kikusan.cron.sync.download", return_value=audio_path),
        patch("kikusan.cron.sync.apply_download_metadata"),
        patch("kikusan.cron.sync.time.sleep") as sleep,
    ):
        result = download_new_tracks(
            [("a", "Song A", "Artist"), ("b", "Song B", "Artist")],
            tmp_path,
            "opus",
            "%(title)s.%(ext)s",
            state,
        )

    assert result == {"downloaded": 2, "skipped": 0, "failed": 0}
    sleep.assert_called_once_with(2.5)

def test_download_new_tracks_uses_youtube_music_alternative_id(tmp_path):
    audio_path = tmp_path / "song.opus"
    state = _empty_state()
    config = _throttle_config(tmp_path)
    seen_ids = []

    class FakeAlternatives:
        def __init__(self):
            pass

        def resolve(self, playlist_url, title, bad_video_id, artist=None):
            assert playlist_url.endswith("list=test")
            assert bad_video_id == "dead-video"
            return "good-video"

    def fake_download(**kwargs):
        seen_ids.append(kwargs["video_id"])
        if kwargs["video_id"] == "dead-video":
            record_unavailable(tmp_path, "dead-video", UNAVAILABLE_ERROR)
            raise RuntimeError(UNAVAILABLE_ERROR)
        return audio_path

    with (
        patch("kikusan.config.get_config", return_value=config),
        patch("kikusan.cron.sync.is_on_cooldown", return_value=False),
        patch("kikusan.cron.sync.download", side_effect=fake_download),
        patch("kikusan.cron.sync.apply_download_metadata"),
        patch("kikusan.cron.sync.time.sleep"),
        patch("kikusan.cron.sync.YoutubeMusicAlternativeIds", FakeAlternatives),
    ):
        result = download_new_tracks(
            [("dead-video", "Say Yes", "Chayanne")],
            tmp_path,
            "opus",
            "%(title)s.%(ext)s",
            state,
            playlist_url="https://music.youtube.com/playlist?list=test",
        )

    assert result == {"downloaded": 1, "skipped": 0, "failed": 0}
    assert seen_ids == ["dead-video", "good-video"]
    assert [track.video_id for track in state.tracks] == ["good-video"]
    assert load_unavailable(tmp_path) == {}


def test_download_new_tracks_without_alternative_keeps_unavailable_flow(tmp_path):
    state = _empty_state()
    config = _throttle_config(tmp_path, throttle_backoff_seconds=0.0)
    attempts = []

    class FakeAlternatives:
        def __init__(self):
            pass

        def resolve(self, playlist_url, title, bad_video_id, artist=None):
            return None

    def fake_download(**kwargs):
        attempts.append(kwargs["video_id"])
        record_unavailable(tmp_path, kwargs["video_id"], UNAVAILABLE_ERROR)
        raise RuntimeError(UNAVAILABLE_ERROR)

    with (
        patch("kikusan.config.get_config", return_value=config),
        patch("kikusan.cron.sync.is_on_cooldown", return_value=False),
        patch("kikusan.cron.sync.download", side_effect=fake_download),
        patch("kikusan.cron.sync.apply_download_metadata"),
        patch("kikusan.cron.sync.time.sleep"),
        patch("kikusan.cron.sync.YoutubeMusicAlternativeIds", FakeAlternatives),
    ):
        result = download_new_tracks(
            [("dead-video", "Song", "Artist")],
            tmp_path,
            "opus",
            "%(title)s.%(ext)s",
            state,
            playlist_url="https://music.youtube.com/playlist?list=test",
        )

    assert result == {"downloaded": 0, "skipped": 0, "failed": 1}
    assert attempts == ["dead-video", "dead-video"]
    assert "dead-video" in load_unavailable(tmp_path)


def test_youtube_music_playlist_id_only_for_playlist_urls():
    from kikusan.cron.sync import _youtube_music_playlist_id

    assert _youtube_music_playlist_id(
        "https://music.youtube.com/playlist?list=PL123"
    ) == "PL123"
    assert _youtube_music_playlist_id(
        "https://www.youtube.com/playlist?list=PL123"
    ) == "PL123"
    assert _youtube_music_playlist_id("https://www.youtube.com/watch?v=abc") is None
    assert _youtube_music_playlist_id("https://example.com/playlist?list=PL1") is None
    assert _youtube_music_playlist_id("") is None


def test_youtube_music_alternative_ids_resolves_by_title():
    from kikusan.cron.sync import YoutubeMusicAlternativeIds

    alternatives = YoutubeMusicAlternativeIds()

    class FakeClient:
        def get_playlist(self, playlist_id, limit=None):
            assert playlist_id == "PL123"
            return {
                "tracks": [
                    {"videoId": "dead-1", "title": "Amor Vertical (En Directo)"},
                    {"videoId": "good-1", "title": "Amor Vertical (En Directo)"},
                    {"videoId": "good-2", "title": "El Baile (feat. Perota Chingo)"},
                ]
            }

        def get_song(self, video_id):
            status = "OK" if video_id.startswith("good-") else "UNPLAYABLE"
            return {"playabilityStatus": {"status": status}}

    alternatives._client = FakeClient()

    assert alternatives.resolve(
        "https://music.youtube.com/playlist?list=PL123",
        "Amor Vertical (En Directo)",
        "dead-1",
    ) == "good-1"
    # Base-title fallback (parenthetical differences)
    assert alternatives.resolve(
        "https://music.youtube.com/playlist?list=PL123", "El Baile", "dead-2"
    ) == "good-2"
    # Unknown title
    assert alternatives.resolve(
        "https://music.youtube.com/playlist?list=PL123", "Nope", "dead-1"
    ) is None
    # Not a playlist url
    assert alternatives.resolve("https://example.com", "El Baile", "dead-2") is None


def test_youtube_music_alternative_ids_disambiguates_by_artist():
    from kikusan.cron.sync import YoutubeMusicAlternativeIds

    alternatives = YoutubeMusicAlternativeIds()

    class FakeClient:
        def get_playlist(self, playlist_id, limit=None):
            return {
                "tracks": [
                    {"videoId": "dead-1", "title": "Todos Mirando", "artists": []},
                    {
                        "videoId": "good-1",
                        "title": "Todos Mirando (feat. Barricada)",
                        "artists": [{"name": "La Marmita"}, {"name": "Dikers"}],
                    },
                    {
                        "videoId": "good-2",
                        "title": "Todos mirando (con Vito Sinkope) (feat. Vito)",
                        "artists": [{"name": "El Drogas"}],
                    },
                ]
            }

        def get_song(self, video_id):
            status = "OK" if video_id.startswith("good-") else "UNPLAYABLE"
            return {"playabilityStatus": {"status": status}}

    alternatives._client = FakeClient()
    url = "https://music.youtube.com/playlist?list=PL123"

    assert alternatives.resolve(url, "Todos Mirando", "dead-1", "La Marmita - Topic") == "good-1"
    assert alternatives.resolve(url, "Todos Mirando", "dead-1", "El Drogas") == "good-2"
    # Without artist the base-title match is ambiguous: do not guess.
    assert alternatives.resolve(url, "Todos Mirando", "dead-1") is None


def test_fetch_youtube_tracks_aligns_ids_with_youtube_music_listing(monkeypatch):
    from kikusan.cron.sync import _fetch_youtube_tracks

    config = SimpleNamespace(cookie_file_path=None)
    monkeypatch.setattr("kikusan.cron.sync.get_config", lambda: config)
    monkeypatch.setattr(
        "kikusan.cron.sync.extract_info_with_retry",
        lambda **_kwargs: {
            "_type": "playlist",
            "entries": [
                {"id": "dead-video-1", "title": "Amor Vertical (En Directo)", "uploader": "A"},
                {"id": "same-video-2", "title": "Otra", "uploader": "B"},
                {"id": "dead-video-3", "title": "Nunca M" + chr(0xe1) + "s (feat. Reincidentes)", "uploader": "C"},
            ],
        },
    )
    entries = [
        ("good-video-1", "Amor Vertical (En Directo)"),
        ("same-video-2", "Otra"),
        ("good-video-3", "Nunca m" + chr(0xe1) + "s (feat. Fernando Madina & Reincidentes)"),
    ]
    monkeypatch.setattr("kikusan.cron.sync._youtube_music_entries", lambda _pid: entries)

    tracks = _fetch_youtube_tracks(
        "https://music.youtube.com/playlist?list=PLxxx"
    )

    assert [t[0] for t in tracks] == ["good-video-1", "same-video-2", "good-video-3"]


def test_fetch_youtube_tracks_keeps_yt_dlp_ids_when_alignment_is_unexpected(monkeypatch):
    from kikusan.cron.sync import _fetch_youtube_tracks

    config = SimpleNamespace(cookie_file_path=None)
    monkeypatch.setattr("kikusan.cron.sync.get_config", lambda: config)
    monkeypatch.setattr(
        "kikusan.cron.sync.extract_info_with_retry",
        lambda **_kwargs: {
            "_type": "playlist",
            "entries": [{"id": "yt-dlp-1", "title": "Canci" + chr(0xf3) + "n", "uploader": "A"}],
        },
    )
    # Different title at the same position: do not replace the id.
    monkeypatch.setattr(
        "kikusan.cron.sync._youtube_music_entries",
        lambda _pid: [("other-id-1", "Otra cosa")],
    )

    tracks = _fetch_youtube_tracks("https://music.youtube.com/playlist?list=PLxxx")

    assert [t[0] for t in tracks] == ["yt-dlp-1"]


def test_fetch_youtube_tracks_ignores_alignment_for_non_playlist_urls(monkeypatch):
    from kikusan.cron.sync import _fetch_youtube_tracks

    config = SimpleNamespace(cookie_file_path=None)
    monkeypatch.setattr("kikusan.cron.sync.get_config", lambda: config)
    monkeypatch.setattr(
        "kikusan.cron.sync.extract_info_with_retry",
        lambda **_kwargs: {
            "_type": "playlist",
            "entries": [{"id": "yt-dlp-1", "title": "Song", "uploader": "A"}],
        },
    )
    called = []
    monkeypatch.setattr(
        "kikusan.cron.sync._youtube_music_entries",
        lambda pid: called.append(pid) or [("x", "Song")],
    )

    tracks = _fetch_youtube_tracks("https://example.com/listen?x=1")

    assert [t[0] for t in tracks] == ["yt-dlp-1"]
    assert called == []

