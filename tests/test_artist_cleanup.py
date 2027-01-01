import json
from pathlib import Path

import pytest

from kikusan import artist_cleanup


def _write_noise(path: Path, canales=None) -> None:
    data = {
        "regex": artist_cleanup.DEFAULT_REGEX,
        "canales": canales or [],
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def noise(tmp_path, monkeypatch):
    noise_path = tmp_path / "artistas_ruido.json"
    cache_path = tmp_path / "artistas_canonico.json"
    monkeypatch.setenv("KIKUSAN_ARTIST_NOISE_JSON", str(noise_path))
    monkeypatch.setenv("KIKUSAN_ARTIST_CANON_CACHE", str(cache_path))
    monkeypatch.setenv("KIKUSAN_ARTIST_CANONICAL", "true")
    _write_noise(noise_path, ["Warner Music Spain", "Los Acústicos"])
    return noise_path, cache_path


def test_limpiar_artista_quita_ruido_y_canales(noise):
    assert artist_cleanup.limpiar_artista("Reincidentes TVOficial") == "Reincidentes"
    assert artist_cleanup.limpiar_artista("BananaramaOfficial") == "Bananarama"
    assert artist_cleanup.limpiar_artista("Artist (Official Video)") == "Artist"
    assert artist_cleanup.limpiar_artista("Los Acústicos, Estopa") == "Estopa"
    assert artist_cleanup.limpiar_artista("Warner Music Spain") == ""
    # No se tocan separadores legítimos si no se elimina ningún componente.
    assert artist_cleanup.limpiar_artista("Simon & Garfunkel") == "Simon & Garfunkel"


def test_resolve_artist_offline_solo_limpia(noise):
    assert artist_cleanup.resolve_artist(
        "Reincidentes TVOficial", "Un Dia Mas", network=False
    ) == "Reincidentes"


def test_canonicaliza_sustituye_y_crece_lista_negra(noise, monkeypatch):
    noise_path, cache_path = noise
    _write_noise(noise_path, [])  # lista negra vacía de inicio

    monkeypatch.setattr(
        artist_cleanup,
        "_canonical_lookup",
        lambda artist, title: ({"artist": "Andrés Calamaro",
                                "all_artists": ["Andrés Calamaro"]}, True),
    )

    resultado = artist_cleanup.resolve_artist(
        "Warner Music Spain", "Cruzando el paraiso"
    )
    assert resultado == "Andrés Calamaro"

    datos = json.loads(noise_path.read_text(encoding="utf-8"))
    assert "Warner Music Spain" in datos["canales"]

    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    assert "Andrés Calamaro" in cache.values()

    # Segunda vez: debe resolverse desde la caché sin volver a consultar.
    def _fail(*_args, **_kwargs):
        raise AssertionError("no debe consultar de nuevo")

    monkeypatch.setattr(artist_cleanup, "_canonical_lookup", _fail)
    assert artist_cleanup.resolve_artist(
        "Warner Music Spain", "Cruzando el paraiso"
    ) == "Andrés Calamaro"


def test_multiarista_conserva_solo_el_artista_real(noise, monkeypatch):
    # La fixture ya siembra "Los Acústicos" en la lista negra.
    monkeypatch.setattr(
        artist_cleanup,
        "_canonical_lookup",
        lambda artist, title: ({
            "artist": "Los Acústicos & Estopa",
            "all_artists": ["Los Acústicos & Estopa"],
            "matched": True,
        }, True),
    )

    assert artist_cleanup.resolve_artist(
        "Los Acústicos, Estopa", "Ya No Me Acuerdo"
    ) == "Estopa"


def test_no_sustituye_artista_real_por_titulo_homonimo(noise, monkeypatch):
    noise_path, cache_path = noise
    monkeypatch.setattr(
        artist_cleanup,
        "_canonical_lookup",
        lambda artist, title: ({
            "artist": "TAB SALDAÑA",
            "all_artists": ["TAB SALDAÑA"],
            "matched": False,
        }, True),
    )

    assert artist_cleanup.resolve_artist(
        "Reincidentes TVOficial", "Un Dia Mas"
    ) == "Reincidentes"

    datos = json.loads(noise_path.read_text(encoding="utf-8"))
    assert "Reincidentes" not in datos["canales"]
    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    assert cache and all(v is None for v in cache.values())


def test_normaliza_separador_navidrome(noise, monkeypatch):
    monkeypatch.setattr(
        artist_cleanup,
        "_canonical_lookup",
        lambda artist, title: ({
            "artist": "Reincidentes & Kutxi Romero",
            "all_artists": ["Reincidentes & Kutxi Romero"],
            "matched": True,
        }, True),
    )

    assert artist_cleanup.resolve_artist(
        "Reincidentes TVOficial", "El Peine de la Libertad"
    ) == "Reincidentes & Kutxi Romero"


def test_no_cachea_negativo_si_falla_la_red(noise, monkeypatch):
    _, cache_path = noise

    def _boom(_artist, _title):
        raise RuntimeError("sin red")

    monkeypatch.setattr(artist_cleanup, "_deezer_results", _boom)
    monkeypatch.setattr(artist_cleanup, "_musicbrainz_results", _boom)
    monkeypatch.setattr(artist_cleanup, "_itunes_results", _boom)

    resultado = artist_cleanup.resolve_artist(
        "Reincidentes TVOficial", "Un Dia Mas"
    )
    assert resultado == "Reincidentes"
    # No se ha escrito caché porque el fallo puede ser transitorio.
    assert not cache_path.exists()


def test_persist_false_no_escribe_ficheros(noise, monkeypatch):
    noise_path, cache_path = noise
    _write_noise(noise_path, [])

    monkeypatch.setattr(
        artist_cleanup,
        "_canonical_lookup",
        lambda artist, title: ({"artist": "Andrés Calamaro",
                                "all_artists": ["Andrés Calamaro"]}, True),
    )

    resultado = artist_cleanup.resolve_artist(
        "Warner Music Spain", "Cruzando el paraiso", persist=False
    )
    assert resultado == "Andrés Calamaro"
    assert not cache_path.exists()
    datos = json.loads(noise_path.read_text(encoding="utf-8"))
    assert datos["canales"] == []


def test_no_parte_nombres_con_barra_o_coma(noise, monkeypatch):
    assert artist_cleanup._normalizar_separador("AC/DC") == "AC/DC"
    assert artist_cleanup._normalizar_separador("10,000 Maniacs") == "10,000 Maniacs"
    assert artist_cleanup._normalizar_separador(
        "Reincidentes & Kutxi Romero"
    ) == "Reincidentes & Kutxi Romero"
    assert artist_cleanup._normalizar_separador(
        "Derek & The Dominos"
    ) == "Derek & The Dominos"
    assert artist_cleanup._normalizar_separador(
        "Reincidentes; Kutxi Romero"
    ) == "Reincidentes, Kutxi Romero"

    monkeypatch.setattr(
        artist_cleanup,
        "_canonical_lookup",
        lambda artist, title: ({"artist": "AC/DC",
                                "all_artists": ["AC/DC"],
                                "matched": True}, True),
    )
    assert artist_cleanup.resolve_artist("AC/DC", "Hells Bells") == "AC/DC"

    monkeypatch.setattr(
        artist_cleanup,
        "_canonical_lookup",
        lambda artist, title: ({"artist": "10,000 Maniacs",
                                "all_artists": ["10,000 Maniacs"],
                                "matched": True}, True),
    )
    assert artist_cleanup.resolve_artist(
        "10，000 Maniacs", "Because the Night"
    ) == "10,000 Maniacs"


def test_usa_musicbrainz_si_deezer_no_encuentra(noise, monkeypatch):
    monkeypatch.setattr(artist_cleanup, "_deezer_results", lambda artist, title: [])
    monkeypatch.setattr(
        artist_cleanup,
        "_musicbrainz_results",
        lambda artist, title: [{"title": "Cruzando el paraiso",
                                "artist": "Andrés Calamaro",
                                "rank": 90}],
    )
    monkeypatch.setattr(
        artist_cleanup,
        "_itunes_results",
        lambda artist, title: (_ for _ in ()).throw(
            artist_cleanup._ProveedorPausado()
        ),
    )

    assert artist_cleanup.resolve_artist(
        "Warner Music Spain", "Cruzando el paraiso"
    ) == "Andrés Calamaro"


def test_itunes_429_pausa_temporal(monkeypatch):
    class FakeResp:
        status_code = 429

    monkeypatch.setattr(artist_cleanup, "_itunes_block_until", 0.0)
    monkeypatch.setattr(
        artist_cleanup, "_http_get_reintento", lambda *a, **k: FakeResp()
    )

    with pytest.raises(artist_cleanup._ProveedorPausado):
        artist_cleanup._itunes_results("Artista", "X")
    assert artist_cleanup._itunes_block_until > 0

    monkeypatch.setattr(
        artist_cleanup,
        "_http_get_reintento",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no debe hacer HTTP")),
    )
    with pytest.raises(artist_cleanup._ProveedorPausado):
        artist_cleanup._itunes_results("Artista", "X")


def test_alias_resuelve_offline_cualquier_titulo(tmp_path, monkeypatch):
    noise_path = tmp_path / "artistas_ruido.json"
    noise_path.write_text(
        json.dumps({
            "regex": artist_cleanup.DEFAULT_REGEX,
            "canales": [],
            "alias": {"Canal Ejemplo": "Artista Real"},
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setenv("KIKUSAN_ARTIST_NOISE_JSON", str(noise_path))
    monkeypatch.setenv("KIKUSAN_ARTIST_CANON_CACHE", str(tmp_path / "cache.json"))
    monkeypatch.setenv("KIKUSAN_ARTIST_CANONICAL", "true")

    assert artist_cleanup.limpiar_artista("Canal Ejemplo") == "Artista Real"
    assert artist_cleanup.limpiar_artista(
        "Otro, Canal Ejemplo"
    ) == "Otro, Artista Real"
    assert artist_cleanup.resolve_artist(
        "Canal Ejemplo", "Cualquier Cancion", network=False
    ) == "Artista Real"


def test_pick_canonical_usa_artista_primario(noise):
    artista = "Andrés Calamaro, Gabriel Carámbula, Artie Resnik, Kenny Young"

    sin_match = artist_cleanup._pick_canonical(
        artista, "Bajo la Rambla",
        [{"title": "Bajo la Rambla", "artist": "Gabriel Carámbula", "rank": 100}],
    )
    assert sin_match and sin_match["matched"] is False

    con_match = artist_cleanup._pick_canonical(
        artista, "Bajo la Rambla",
        [{"title": "Bajo la Rambla", "artist": "Andrés Calamaro", "rank": 50}],
    )
    assert con_match and con_match["matched"] is True


def test_creditos_multiples_reducen_al_primario(noise, monkeypatch):
    monkeypatch.setattr(
        artist_cleanup,
        "_canonical_lookup",
        lambda artist, title: ({
            "artist": "Gabriel Carámbula",
            "all_artists": ["Gabriel Carámbula"],
            "matched": False,
        }, True),
    )

    assert artist_cleanup.resolve_artist(
        "Andrés Calamaro, Gabriel Carámbula, Artie Resnik, Kenny Young",
        "Bajo la Rambla",
    ) == "Andrés Calamaro"


def test_http_get_reintenta_ante_error_de_red(monkeypatch):
    class FakeResp:
        pass

    calls = {"n": 0}

    class FakeClient:
        def get(self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] < 3:
                raise artist_cleanup.httpx.ConnectError("dns falló")
            return FakeResp()

    monkeypatch.setattr(artist_cleanup, "_get_client", lambda: FakeClient())
    monkeypatch.setattr(artist_cleanup.time, "sleep", lambda *_: None)

    assert isinstance(artist_cleanup._http_get_reintento("http://x"), FakeResp)
    assert calls["n"] == 3


def test_extraer_candidatos_titulo(noise):
    assert ("Jarabe De palo", "Ying Yang") in artist_cleanup.extraer_candidatos_titulo(
        "Jarabe De palo - Ying Yang"
    )
    assert ("LOS DE MARRAS", "Hoy") in artist_cleanup.extraer_candidatos_titulo(
        'LOS DE MARRAS "Hoy" (Videoclip)'
    )
    assert ("Xoel López", "Tierra") in artist_cleanup.extraer_candidatos_titulo(
        '"Tierra" Xoel López'
    )
    assert ("Sierra Ferrell", "Don't Let Your Deal Go Down") in \
        artist_cleanup.extraer_candidatos_titulo(
            "Don't Let Your Deal Go Down // Sierra Ferrell"
        )


def test_candidato_desde_fichero(noise):
    assert artist_cleanup._candidato_desde_fichero(
        "Los Secretos - Qué solo estás.opus", "Qué solo estás"
    ) == ("Los Secretos", "Qué solo estás")
    assert artist_cleanup._candidato_desde_fichero(
        "x.opus", "Título"
    ) is None


def test_prioriza_artista_del_titulo_sobre_actual(noise, monkeypatch):
    def fake(artist, title):
        c = artist_cleanup.comparable(artist)
        if c == "marea":
            return ({"artist": "Marea", "all_artists": ["Marea"],
                     "matched": True}, True)
        if c == "fredagain":
            return ({"artist": "Fred again..", "all_artists": ["Fred again.."],
                     "matched": True}, True)
        return None, True

    monkeypatch.setattr(artist_cleanup, "_canonical_lookup", fake)
    assert artist_cleanup.resolve_artist(
        "Fred again", "Marea - La Rueca (Video clip)"
    ) == "Marea"


def test_canal_usa_artista_del_titulo_sin_match(noise, monkeypatch):
    monkeypatch.setattr(
        artist_cleanup, "_canonical_lookup", lambda artist, title: (None, True)
    )
    assert artist_cleanup.resolve_artist(
        "Román Música",
        "Joaquín Cardiel (Heroés del Silencio) y Amaral - Apuesta Por El Rock",
    ) == "Joaquín Cardiel y Amaral"


def test_preserva_punto_final(noise):
    assert artist_cleanup.limpiar_artista("U.D.O.") == "U.D.O."
    assert artist_cleanup.resolve_artist("U.D.O.", "Metal Never Dies", network=False) == "U.D.O."


def test_normaliza_unicode_y_ornamentos(noise):
    assert artist_cleanup.limpiar_artista(
        "★ 𝑲𝒂𝒄𝒆𝒚 𝑴𝒖𝒔𝒈𝒓𝒂𝒗𝒆𝒔 ★"
    ) == "Kacey Musgraves"
    assert artist_cleanup.limpiar_artista("10，000 Maniacs") == "10,000 Maniacs"


def test_canonicaliza_caja_y_acentos(noise, monkeypatch):
    monkeypatch.setattr(
        artist_cleanup,
        "_canonical_lookup",
        lambda artist, title: ({"artist": "Mägo de Oz",
                                "all_artists": ["Mägo de Oz"],
                                "matched": True}, True),
    )
    assert artist_cleanup.resolve_artist("MAGO DE OZ", "Fiesta pagana") == "Mägo de Oz"

    monkeypatch.setattr(
        artist_cleanup,
        "_canonical_lookup",
        lambda artist, title: ({"artist": "Andrés Calamaro",
                                "all_artists": ["Andrés Calamaro"],
                                "matched": True}, True),
    )
    assert artist_cleanup.resolve_artist("Andres Calamaro", "Flaca") == "Andrés Calamaro"


def test_coincidencia_difusa_de_artista(noise):
    canon = artist_cleanup._pick_canonical(
        "Miles Davies", "So What",
        [{"title": "So What", "artist": "Miles Davis", "rank": 10}],
    )
    assert canon and canon["matched"] is True


def test_creditos_multiples_prueba_cada_componente(noise, monkeypatch):
    def fake(artist, title):
        if artist_cleanup.comparable(artist) == "malareputacion":
            return ({"artist": "Mala Reputación",
                     "all_artists": ["Mala Reputación"],
                     "matched": True}, True)
        return None, True

    monkeypatch.setattr(artist_cleanup, "_canonical_lookup", fake)
    assert artist_cleanup.resolve_artist(
        "Francisco Villanueva, Mala Reputación, David Rodríguez Otero, "
        "Francisco Martínez, Juan Santamaría",
        "Abriendo Camino",
    ) == "Mala Reputación"


def test_no_pierde_acentos_del_nombre_actual(noise, monkeypatch):
    monkeypatch.setattr(
        artist_cleanup,
        "_canonical_lookup",
        lambda artist, title: ({"artist": "Manolo Garcia",
                                "all_artists": ["Manolo Garcia"],
                                "matched": True}, True),
    )
    assert artist_cleanup.resolve_artist(
        "Manolo García", "Pájaros de barro"
    ) == "Manolo García"

    monkeypatch.setattr(
        artist_cleanup,
        "_canonical_lookup",
        lambda artist, title: ({"artist": "Andrés Calamaro",
                                "all_artists": ["Andrés Calamaro"],
                                "matched": True}, True),
    )
    assert artist_cleanup.resolve_artist(
        "Andres Calamaro", "Flaca"
    ) == "Andrés Calamaro"
