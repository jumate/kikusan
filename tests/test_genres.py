from pathlib import Path

import pytest

from kikusan import metadata_enrichment
from kikusan.genres import normalizar_genero


@pytest.fixture(autouse=True)
def _no_canonical_network(tmp_path, monkeypatch):
    monkeypatch.setenv("KIKUSAN_ARTIST_CANONICAL", "false")
    monkeypatch.setenv("KIKUSAN_ARTIST_NOISE_JSON", str(tmp_path / "noise.json"))
    monkeypatch.setenv("KIKUSAN_ARTIST_CANON_CACHE", str(tmp_path / "cache.json"))


@pytest.mark.parametrize(
    ("entrada", "esperado"),
    [
        ("Alternativa y rock en español", "Rock Español"),
        ("Alternativa Y Rock En Español", "Rock Español"),
        ("Música latina", "Latino"),
        ("Latin", "Latino"),
        ("Pop/Rock", "Pop Rock"),
        ("alternative rock", "Rock Alternativo"),
        ("  heavy metal ", "Metal"),
        ("Rock", "Rock"),
        ("Pop", "Pop"),
        ("R&B", "R&B"),
        ("", ""),
        (None, ""),
    ],
)
def test_normalizar_genero_traduce_y_capitaliza(entrada, esperado):
    assert normalizar_genero(entrada) == esperado


@pytest.mark.parametrize(
    "basura",
    ["people & blogs", "People & Blogs", "music", "Music", "entertainment", "male vocalists", "unknown"],
)
def test_normalizar_genero_descarta_basura(basura):
    assert normalizar_genero(basura) == ""


def test_get_music_genre_traduce_el_nombre_del_proveedor(monkeypatch):
    monkeypatch.setattr(
        metadata_enrichment, "_lookup_itunes_genre", lambda *_: "Alternativa y rock en español"
    )
    monkeypatch.setattr(
        metadata_enrichment,
        "_lookup_deezer_genre",
        lambda *_: (_ for _ in ()).throw(AssertionError("should not be called")),
    )

    assert metadata_enrichment.get_music_genre("Albertucho", "Manos de trapo") == "Rock Español"


def test_get_music_genre_sigue_con_el_siguiente_si_el_genero_es_basura(monkeypatch):
    monkeypatch.setattr(metadata_enrichment, "_lookup_itunes_genre", lambda *_: "People & Blogs")
    monkeypatch.setattr(metadata_enrichment, "_lookup_deezer_genre", lambda *_: "Rock")
    monkeypatch.setattr(
        metadata_enrichment,
        "_lookup_musicbrainz_genre",
        lambda *_: (_ for _ in ()).throw(AssertionError("should not be called")),
    )

    assert metadata_enrichment.get_music_genre("Artist", "Song") == "Rock"


def test_apply_download_metadata_traduce_genero_especifico_existente(monkeypatch, tmp_path):
    class FakeAudio(dict):
        def save(self):
            self.saved = True

    audio = FakeAudio(title=["Old Title"], genre=["Música latina"])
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
    assert audio["genre"] == ["Latino"]


def test_apply_download_metadata_borra_genero_especifico_basura(monkeypatch, tmp_path):
    class FakeAudio(dict):
        def save(self):
            self.saved = True

    audio = FakeAudio(title=["Song"], genre=["People & Blogs"])
    monkeypatch.setattr(metadata_enrichment, "File", lambda *_args, **_kwargs: audio)
    monkeypatch.setattr(metadata_enrichment, "get_music_genre", lambda *_: None)

    result = metadata_enrichment.apply_download_metadata(
        Path(tmp_path / "song.opus"), "Song", "Artist"
    )

    assert result
    assert "genre" not in audio
