"""Tests for playlist URL validation in cron config."""

import pytest

from kikusan.cron.config import load_config, validate_url


def test_validate_url_accepts_deezer_playlist_url():
    validate_url("https://www.deezer.com/playlist/908622995", "deezer-list")


def test_validate_url_accepts_localized_deezer_playlist_url():
    validate_url("https://www.deezer.com/us/playlist/908622995", "deezer-list")


def test_load_config_accepts_playlist_purge_rating(tmp_path):
    config_path = tmp_path / "cron.yaml"
    config_path.write_text(
        """\
playlists:
  favorites:
    url: https://music.youtube.com/playlist?list=test
    sync: false
    schedule: "0 6 * * *"
    purge_rating: 1
""",
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.playlists["favorites"].purge_rating == 1


@pytest.mark.parametrize("rating", ["0", "6", "true", "'1'"])
def test_load_config_rejects_invalid_purge_rating(tmp_path, rating):
    config_path = tmp_path / "cron.yaml"
    config_path.write_text(
        f"""\
playlists:
  favorites:
    url: https://music.youtube.com/playlist?list=test
    sync: false
    schedule: "0 6 * * *"
    purge_rating: {rating}
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="purge_rating"):
        load_config(config_path)
