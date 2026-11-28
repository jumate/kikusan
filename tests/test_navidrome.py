from unittest.mock import Mock

from kikusan.navidrome import NavidromeClient, NavidromeSong


def test_get_songs_with_rating_filters_exact_rating():
    client = NavidromeClient("http://navidrome", "user", "password")
    client.client = Mock()
    login_response = Mock()
    login_response.json.return_value = {"token": "token"}
    songs_response = Mock()
    songs_response.json.return_value = [
        {"id": "one-star", "rating": 1},
        {"id": "five-star", "rating": 5},
    ]
    client.client.post.return_value = login_response
    client.client.get.return_value = songs_response

    songs = client.get_songs_with_rating(1)

    assert songs == [{"id": "one-star", "rating": 1}]
    client.client.get.assert_called_once()
    assert client.client.get.call_args.kwargs["headers"] == {
        "X-ND-Authorization": "Bearer token"
    }


def test_purge_can_ignore_rating_star_but_still_respects_keep_playlist(
    tmp_path, monkeypatch
):
    from kikusan.reference_checker import (
        NavidromeProtectionCache,
        is_safe_to_delete,
    )

    file_path = tmp_path / "Artist - Song.opus"
    file_path.touch()
    song = NavidromeSong(
        id="song-id",
        path=str(file_path),
        title="Song",
        artist="Artist",
    )
    protection_cache = NavidromeProtectionCache(
        starred_songs=[song],
        keep_playlist_songs=[],
        enabled=True,
    )
    monkeypatch.setattr("kikusan.navidrome.is_navidrome_enabled", lambda: True)
    monkeypatch.setattr(
        "kikusan.reference_checker._extract_metadata",
        lambda _path: ("Artist", "Song"),
    )

    assert not is_safe_to_delete(
        file_path, tmp_path, navidrome_cache=protection_cache
    )
    assert is_safe_to_delete(
        file_path,
        tmp_path,
        navidrome_cache=protection_cache,
        ignore_starred=True,
    )

    protection_cache.keep_playlist_songs = [song]
    assert not is_safe_to_delete(
        file_path,
        tmp_path,
        navidrome_cache=protection_cache,
        ignore_starred=True,
    )
