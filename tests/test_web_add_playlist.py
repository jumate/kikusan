"""Tests for adding playlists to the download queue."""

import pytest
from starlette.requests import Request

from kikusan.search import Track
from kikusan.web.app import QueueAddPlaylistRequest, add_playlist_to_queue


class _DummyConfig:
    multi_user = False
    cookie_file_path = None

    def effective_playlist_name(self, _remote_user):
        return None


class _DummyQueueManager:
    def __init__(self):
        self.jobs = []

    async def add_job(self, **kwargs):
        self.jobs.append(kwargs)
        return f"job-{len(self.jobs)}"


@pytest.mark.asyncio
async def test_youtube_playlist_is_queued_without_cover_url(monkeypatch):
    """YouTube playlists don't provide cover_url through the Deezer metadata path."""
    import kikusan.web.app as web_app

    queue_manager = _DummyQueueManager()
    track = Track(
        video_id="video12345",
        title="Test Song",
        artist="Test Artist",
        artists=["Test Artist"],
        album="Test Album",
        duration_seconds=180,
        thumbnail_url=None,
        view_count=None,
    )
    monkeypatch.setattr(web_app, "queue_manager", queue_manager)
    monkeypatch.setattr(web_app, "get_config", lambda: _DummyConfig())
    monkeypatch.setattr("kikusan.deezer.is_deezer_url", lambda _url: False)
    monkeypatch.setattr(
        "kikusan.search.parse_youtube_url",
        lambda _url: {"type": "playlist", "id": "playlist123"},
    )
    monkeypatch.setattr(
        web_app,
        "extract_info_with_retry",
        lambda **_kwargs: {"title": "Test Playlist"},
    )
    monkeypatch.setattr(
        "kikusan.search.get_playlist_tracks",
        lambda _playlist_id, allow_ugc: [track],
    )

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/queue/add-playlist",
            "headers": [],
            "query_string": b"",
            "server": ("test", 80),
            "client": ("test", 123),
            "scheme": "http",
            "http_version": "1.1",
        }
    )
    result = await add_playlist_to_queue(
        QueueAddPlaylistRequest(url="https://music.youtube.com/playlist?list=playlist123"),
        request,
    )

    assert result["track_count"] == 1
    assert queue_manager.jobs[0]["cover_url"] is None
    assert queue_manager.jobs[0]["title"] == "Test Song"
    assert queue_manager.jobs[0]["artist"] == "Test Artist"
