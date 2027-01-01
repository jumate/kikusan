from pathlib import Path

import pytest

from kikusan import metadata_enrichment
from mutagen.id3 import COMM, ID3


@pytest.fixture(autouse=True)
def _no_canonical_network(tmp_path, monkeypatch):
    """Evita consultas de red y usa una lista de ruido vacía en estos tests."""
    monkeypatch.setenv("KIKUSAN_ARTIST_CANONICAL", "false")
    monkeypatch.setenv("KIKUSAN_ARTIST_NOISE_JSON", str(tmp_path / "noise.json"))
    monkeypatch.setenv("KIKUSAN_ARTIST_CANON_CACHE", str(tmp_path / "cache.json"))


@pytest.mark.parametrize(
    ("title", "artist", "expected_title", "expected_artist", "expected_comment"),
    [
        ("Alice Cooper - Poison", "Official Alice Cooper", "Poison", "Alice Cooper", None),
        ("Blondie - Call me", "BlondieMusicOfficial", "Call me", "Blondie", None),
        (
            "Great White - Once Bitten Twice Shy",
            "Official Great White TV",
            "Once Bitten Twice Shy",
            "Great White",
            None,
        ),
        (
            "Bananarama - Cruel Summer (Official Video)",
            "London Records, BananaramaOfficial",
            "Cruel Summer",
            "Bananarama",
            ["Official Video"],
        ),
    ],
)
def test_apply_download_metadata_cleans_youtube_channel_metadata(
    monkeypatch,
    tmp_path,
    title,
    artist,
    expected_title,
    expected_artist,
    expected_comment,
):
    class FakeAudio(dict):
        def save(self):
            self.saved = True

    audio = FakeAudio(genre=["Music"])
    monkeypatch.setattr(metadata_enrichment, "File", lambda *_args, **_kwargs: audio)
    genre_lookups = []
    monkeypatch.setattr(
        metadata_enrichment,
        "get_music_genre",
        lambda artist, title: genre_lookups.append((artist, title)),
    )

    result = metadata_enrichment.apply_download_metadata(
        Path(tmp_path / "song.opus"), title, artist
    )

    assert result
    assert audio["title"] == [expected_title]
    assert audio["artist"] == [expected_artist]
    assert genre_lookups == [(expected_artist, expected_title)]
    if expected_comment:
        assert audio["comment"] == expected_comment


def test_get_music_genre_uses_first_successful_source(monkeypatch):
    monkeypatch.setattr(metadata_enrichment, "_lookup_itunes_genre", lambda *_: None)
    monkeypatch.setattr(metadata_enrichment, "_lookup_deezer_genre", lambda *_: "Rock")
    monkeypatch.setattr(
        metadata_enrichment,
        "_lookup_musicbrainz_genre",
        lambda *_: (_ for _ in ()).throw(AssertionError("should not be called")),
    )

    assert metadata_enrichment.get_music_genre("Test Artist", "Test Song") == "Rock"


def test_apply_download_metadata_replaces_title_and_generic_genre(monkeypatch, tmp_path):
    class FakeAudio(dict):
        def save(self):
            self.saved = True

    audio = FakeAudio(title=["Artist - Song (Official Video)"], genre=["Music"])
    monkeypatch.setattr(metadata_enrichment, "File", lambda *_args, **_kwargs: audio)
    # get_music_genre() ya devuelve el género normalizado (kikusan.genres)
    monkeypatch.setattr(metadata_enrichment, "get_music_genre", lambda *_: "Rock")

    result = metadata_enrichment.apply_download_metadata(
        Path(tmp_path / "song.opus"),
        "Artist - Song (Official Vynil Video) (Official Video)",
        "Artist",
    )

    assert result
    assert audio["title"] == ["Song"]
    assert audio["comment"] == ["Official Vynil Video", "Official Video"]
    assert audio["genre"] == ["Rock"]
    assert audio.saved


def test_apply_download_metadata_moves_parenthetical_suffix_to_comment(monkeypatch, tmp_path):
    class FakeAudio(dict):
        def save(self):
            self.saved = True

    audio = FakeAudio(genre=["Rock"])
    audio.tags = ID3()
    audio.tags.add(COMM(encoding=3, lang="eng", desc="", text="Prueba"))
    monkeypatch.setattr(metadata_enrichment, "File", lambda *_args, **_kwargs: audio)

    result = metadata_enrichment.apply_download_metadata(
        Path(tmp_path / "song.mp3"),
        "Deep Purple - Soldier Of Fortune (2009 Digital Remaster)",
        "Deep Purple",
    )

    assert result
    assert audio["title"] == ["Soldier Of Fortune"]
    assert audio["genre"] == ["Rock"]
    assert [frame.text[0] for frame in audio.tags.getall("COMM")] == [
        "Prueba; 2009 Digital Remaster"
    ]


def test_apply_download_metadata_removes_generic_genre_when_lookup_fails(monkeypatch, tmp_path):
    class FakeAudio(dict):
        def save(self):
            self.saved = True

    audio = FakeAudio(title=["Song"], genre=["Music"])
    monkeypatch.setattr(metadata_enrichment, "File", lambda *_args, **_kwargs: audio)
    monkeypatch.setattr(metadata_enrichment, "get_music_genre", lambda *_: None)

    result = metadata_enrichment.apply_download_metadata(
        Path(tmp_path / "song.opus"), "Song", "Artist"
    )

    assert result
    assert "genre" not in audio


def test_apply_download_metadata_preserves_existing_specific_genre(monkeypatch, tmp_path):
    class FakeAudio(dict):
        def save(self):
            self.saved = True

    audio = FakeAudio(title=["Old Title"], genre=["Music", "Rock"])
    monkeypatch.setattr(metadata_enrichment, "File", lambda *_args, **_kwargs: audio)
    monkeypatch.setattr(
        metadata_enrichment,
        "get_music_genre",
        lambda *_: (_ for _ in ()).throw(AssertionError("genre lookup is unnecessary")),
    )

    result = metadata_enrichment.apply_download_metadata(
        Path(tmp_path / "song.opus"), "Clean Title", "Artist"
    )

    assert result
    assert audio["title"] == ["Clean Title"]
    assert audio["genre"] == ["Rock"]

def test_apply_download_metadata_puts_annotation_before_url(monkeypatch, tmp_path):
    class FakeAudio(dict):
        def save(self):
            self.saved = True

    url = "https://www.youtube.com/watch?v=abc12345678"
    audio = FakeAudio(genre=["Rock"], comment=[url])
    monkeypatch.setattr(metadata_enrichment, "File", lambda *_args, **_kwargs: audio)

    result = metadata_enrichment.apply_download_metadata(
        Path(tmp_path / "song.opus"),
        "Deep Purple - Soldier Of Fortune (2009 Digital Remaster)",
        "Deep Purple",
    )

    assert result
    assert audio["comment"] == ["2009 Digital Remaster", url]


def test_apply_download_metadata_recovers_url_from_description_tag(monkeypatch, tmp_path):
    class FakeAudio(dict):
        def save(self):
            self.saved = True

    url = "https://www.youtube.com/watch?v=abc12345678"
    audio = FakeAudio(genre=["Rock"], description=[url])
    monkeypatch.setattr(metadata_enrichment, "File", lambda *_args, **_kwargs: audio)

    result = metadata_enrichment.apply_download_metadata(
        Path(tmp_path / "song.opus"),
        "Son Como Hormigas (Remasterizado)",
        "Barón Rojo - Topic",
    )

    assert result
    assert audio["comment"] == ["Remasterizado", url]


def test_apply_download_metadata_backfills_url_when_comment_missing(monkeypatch, tmp_path):
    class FakeAudio(dict):
        def save(self):
            self.saved = True

    url = "https://www.youtube.com/watch?v=abc12345678"
    audio = FakeAudio(genre=["Rock"], description=[url])
    monkeypatch.setattr(metadata_enrichment, "File", lambda *_args, **_kwargs: audio)

    result = metadata_enrichment.apply_download_metadata(
        Path(tmp_path / "song.opus"), "Toca Madera", "Panzer - Topic"
    )

    assert result
    assert audio["comment"] == [url]

def test_update_youtube_url_replaces_video_id_preserving_annotations(monkeypatch, tmp_path):
    class FakeAudio(dict):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.tags = self
            self.saved = False

        def save(self):
            self.saved = True

    old_url = "https://www.youtube.com/watch?v=OLDID000001"
    new_url = "https://www.youtube.com/watch?v=NEWID000001"
    audio = FakeAudio(
        comment=["2009 Digital Remaster", old_url],
        description=[old_url],
        purl=[old_url],
        genre=["Rock"],
    )
    monkeypatch.setattr(metadata_enrichment, "File", lambda *_args, **_kwargs: audio)

    changed = metadata_enrichment.update_youtube_url(
        tmp_path / "song.opus", "NEWID000001"
    )

    assert changed
    assert audio.saved
    assert audio["comment"] == ["2009 Digital Remaster", new_url]
    assert audio["description"] == [new_url]
    assert audio["purl"] == [new_url]
    assert audio["genre"] == ["Rock"]


def test_update_youtube_url_does_not_add_url_to_files_without_one(monkeypatch, tmp_path):
    class FakeAudio(dict):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.tags = self
            self.saved = False

        def save(self):
            self.saved = True

    audio = FakeAudio(comment=["Solo comentario"], genre=["Rock"])
    monkeypatch.setattr(metadata_enrichment, "File", lambda *_args, **_kwargs: audio)

    changed = metadata_enrichment.update_youtube_url(
        tmp_path / "song.opus", "NEWID000001"
    )

    assert not changed
    assert not audio.saved
    assert audio["comment"] == ["Solo comentario"]
