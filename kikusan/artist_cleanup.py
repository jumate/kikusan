"""Limpieza y canonicalización centralizada de nombres de artista.

La lista de "ruido" (regex + nombres de canal/etiqueta + alias) vive en
``kikusan_config/artistas_ruido.json`` y la comparten Kikusan, los proxies y
``retag.py``. Los resultados de la canonicalización (consulta a
Deezer/MusicBrainz/iTunes) se guardan en ``artistas_canonico.json`` para no
repetir consultas; cuando se sustituye un canal/etiqueta, su nombre se añade a
``canales`` para resolverlo offline a partir de la siguiente vez.

Variables de entorno:
  KIKUSAN_ARTIST_NOISE_JSON    ruta de artistas_ruido.json   (/config/artistas_ruido.json)
  KIKUSAN_ARTIST_CANON_CACHE   ruta de artistas_canonico.json (/config/artistas_canonico.json)
  KIKUSAN_ARTIST_CANONICAL     true | false                  (true)
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

DEFAULT_REGEX = (
    r"\s*[\(\[].*?[\)\]]"
    r"|\b(?:oficial|official|topic|vevo|tvoficial|tvofficial)\b"
)
_NOISE_PATH_DEFAULT = "/config/artistas_ruido.json"
_CACHE_PATH_DEFAULT = "/config/artistas_canonico.json"

# Prefijos/sufijos "de marca" que se quitan aunque el token vaya pegado
# ("BananaramaOfficial" -> "Bananarama", "Official Great White" -> "Great White").
_PREFIX_RE = re.compile(r"^\s*official(?:[\s._-]+|$)", re.IGNORECASE)
_SUFFIX_RE = re.compile(
    r"(?:(?<=\w)music(?:[\s._-]*official)?"
    r"|[\s._-]*(?:official|oficial|vevo|topic|tvoficial|tvofficial))\s*$",
    re.IGNORECASE,
)
SEPARADORES = re.compile(
    r"\s*(?:,|;|/|•|&|\bfeat\.?(?=\s)|\bft\.?(?=\s)|\bfeaturing\b)\s*",
    re.IGNORECASE,
)

_lock = threading.RLock()
_noise_state = {
    "path": None,
    "marca": None,
    "regex": re.compile(DEFAULT_REGEX, re.IGNORECASE),
    "canales": set(),
    "alias": {},
    "exists": False,
}
_cache_state = {"path": None, "data": {}}
_MISSING = object()


def noise_path() -> Path:
    return Path(os.getenv("KIKUSAN_ARTIST_NOISE_JSON", _NOISE_PATH_DEFAULT))


def cache_path() -> Path:
    return Path(os.getenv("KIKUSAN_ARTIST_CANON_CACHE", _CACHE_PATH_DEFAULT))


def canonical_enabled() -> bool:
    return os.getenv("KIKUSAN_ARTIST_CANONICAL", "true").lower() not in (
        "false", "0", "no", "off",
    )


def comparable(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", texto or "")
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return "".join(c for c in texto.lower() if c.isalnum())


def _write_json(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        tmp.replace(path)
    except OSError as exc:
        logger.warning("No se pudo escribir %s: %s", path, exc)


_client_lock = threading.Lock()
_client: httpx.Client | None = None


def _get_client() -> httpx.Client:
    """Cliente httpx compartido (reutiliza conexiones y DNS)."""
    global _client
    with _client_lock:
        if _client is None:
            _client = httpx.Client(timeout=8)
        return _client


def _http_get_reintento(url: str, *, intentos: int = 3, **kwargs):
    """GET con reintentos ante fallos transitorios de red/DNS."""
    ultimo: Exception | None = None
    for i in range(intentos):
        try:
            return _get_client().get(url, **kwargs)
        except httpx.RequestError as exc:
            ultimo = exc
            if i + 1 < intentos:
                time.sleep(0.5 * (i + 1))
    raise ultimo if ultimo else RuntimeError("fallo HTTP desconocido")


def _load_noise() -> tuple[re.Pattern, set[str], dict[str, str]]:
    path = noise_path()
    clave = str(path)
    with _lock:
        try:
            marca = (clave, os.path.getmtime(path))
        except OSError:
            if _noise_state["path"] != clave or _noise_state["exists"]:
                _noise_state.update(
                    path=clave,
                    marca=None,
                    regex=re.compile(DEFAULT_REGEX, re.IGNORECASE),
                    canales=set(),
                    alias={},
                    exists=False,
                )
            return _noise_state["regex"], _noise_state["canales"], _noise_state["alias"]
        if _noise_state["path"] == clave and _noise_state["marca"] == marca:
            return _noise_state["regex"], _noise_state["canales"], _noise_state["alias"]
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raw = {}
        except Exception:
            logger.warning("No se pudo leer %s; usando valores por defecto", path)
            raw = {}
        patron = raw.get("regex") or DEFAULT_REGEX
        try:
            rx = re.compile(patron, re.IGNORECASE)
        except re.error:
            logger.warning("regex inválida en %s; usando la de por defecto", path)
            rx = re.compile(DEFAULT_REGEX, re.IGNORECASE)
        canales = {comparable(c) for c in raw.get("canales", []) if comparable(c)}
        alias = {
            comparable(k): v
            for k, v in (raw.get("alias") or {}).items()
            if comparable(k) and isinstance(v, str) and v.strip()
        }
        _noise_state.update(
            path=clave, marca=marca, regex=rx, canales=canales, alias=alias, exists=True
        )
        return rx, canales, alias


def _add_canales(nombres: list[str]) -> None:
    nombres = [n.strip() for n in nombres if n and n.strip()]
    if not nombres:
        return
    path = noise_path()
    with _lock:
        raw: dict = {}
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raw = {}
            except Exception:
                raw = {}
        lista = list(raw.get("canales", []))
        existentes = {comparable(x) for x in lista}
        nuevos = []
        for n in nombres:
            c = comparable(n)
            if c and c not in existentes:
                lista.append(n)
                existentes.add(c)
                nuevos.append(n)
        if not nuevos:
            return
        raw.setdefault("regex", DEFAULT_REGEX)
        raw["canales"] = lista
        _write_json(path, raw)
        # Forzar recarga en la próxima llamada.
        _noise_state["marca"] = None
        logger.info("Añadidos a la lista negra de artistas: %s", nuevos)


def _cache_load() -> dict:
    path = cache_path()
    clave = str(path)
    with _lock:
        if _cache_state["path"] != clave:
            data: dict = {}
            try:
                if path.exists():
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(data, dict):
                        data = {}
            except Exception:
                data = {}
            _cache_state.update(path=clave, data=data)
        return _cache_state["data"]


def _cache_get(key: str):
    data = _cache_load()
    with _lock:
        return data.get(key, _MISSING) if key in data else _MISSING


def _cache_set(key: str, value) -> None:
    data = _cache_load()
    with _lock:
        if key in data and data[key] == value:
            return
        data[key] = value
        _write_json(cache_path(), data)


def _unir_componentes(texto: str) -> str:
    """Parte por separadores, deduplica y une con el separador de Navidrome."""
    salida: list[str] = []
    vistos: set[str] = set()
    for p in SEPARADORES.split(texto):
        p = p.strip()
        c = comparable(p)
        if c and c not in vistos:
            vistos.add(c)
            salida.append(p)
    return ", ".join(salida)


_STRIP_CHARS = " \t\r\n,_-★☆♪♫•·|!?¿¡\"'“”«»"


def limpiar_artista(nombre: str) -> str:
    """Quita ruido (regex + lista negra) y aplica alias canal→artista.

    Normaliza Unicode (NFKC: tipografías matemáticas, comas de ancho completo,
    etc.) y quita adornos en los bordes (★, emojis, etc.). Si el nombre es
    multi-artista y ningún componente se elimina ni tiene alias, se conserva el
    texto original para no reescribir separadores legítimos ("Simon & Garfunkel").
    """
    rx, canales, alias = _load_noise()
    texto = unicodedata.normalize("NFKC", (nombre or "")).strip(_STRIP_CHARS)
    texto = _PREFIX_RE.sub("", texto)
    while True:
        sin_sufijo = _SUFFIX_RE.sub("", texto).strip(_STRIP_CHARS)
        if sin_sufijo == texto:
            break
        texto = sin_sufijo
    texto = rx.sub("", texto).strip(_STRIP_CHARS)
    if not texto:
        return ""
    alias_directo = alias.get(comparable(texto))
    if alias_directo:
        return _unir_componentes(alias_directo)
    partes = [p.strip() for p in SEPARADORES.split(texto) if p and p.strip()]
    norm: list[str] = []
    cambio = False
    for p in partes:
        q = rx.sub("", p).strip(_STRIP_CHARS)
        if not q:
            cambio = True
            continue
        alias_q = alias.get(comparable(q))
        if alias_q:
            cambio = True
            norm.extend(
                s.strip() for s in SEPARADORES.split(alias_q) if s.strip()
            )
            continue
        if comparable(q) in canales:
            cambio = True
            continue
        norm.append(q)
    if not cambio:
        return texto
    return _unir_componentes(", ".join(norm))


def _norm_title(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", texto or "")
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    texto = re.sub(r"\s*[\(\[].*?[\)\]]", "", texto)
    return "".join(c for c in texto.lower() if c.isalnum())


def _titles_match(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) >= 4 and len(b) >= 4 and (a in b or b in a):
        return True
    if min(len(a), len(b)) >= 5:
        return SequenceMatcher(None, a, b).ratio() >= 0.85
    return False


def _titulo_busqueda(title: str) -> str:
    """Título sin anotaciones entre paréntesis/corchetes, para consultar APIs."""
    t = re.sub(r"\s*[\(\[].*?[\)\]]", "", title or "").strip()
    return t or (title or "")


def _componentes(texto: str) -> list[str]:
    return [c.strip() for c in SEPARADORES.split(texto or "") if c and c.strip()]


def _artista_para_query(artist: str) -> str:
    """Artista principal limpio para la consulta ('' si vacío o parece canal)."""
    limpio = limpiar_artista(artist)
    if not limpio:
        return ""
    partes = _componentes(limpio)
    primario = partes[0] if partes else limpio
    if _es_canal_sospechoso(primario):
        return ""
    return primario


class _ProveedorPausado(Exception):
    """Proveedor temporalmente bloqueado (p. ej. Deezer/iTunes 429 o MB 503)."""


_deezer_lock = threading.Lock()
_deezer_last = 0.0
_deezer_block_until = 0.0


def _deezer_request(params: dict):
    global _deezer_last, _deezer_block_until
    if time.monotonic() < _deezer_block_until:
        raise _ProveedorPausado()
    with _deezer_lock:
        delay = 0.1 - (time.monotonic() - _deezer_last)
        if delay > 0:
            time.sleep(delay)
        _deezer_last = time.monotonic()
    resp = _http_get_reintento("https://api.deezer.com/search", params=params)
    if resp.status_code == 429:
        _deezer_block_until = time.monotonic() + 60
        logger.warning("Deezer devolvió 429; se pausa 1 minuto")
        raise _ProveedorPausado()
    resp.raise_for_status()
    return resp


def _deezer_results(artist: str, title: str) -> list[dict]:
    base = _artista_para_query(artist)
    consultas = []
    if base:
        consultas.append(f"{base} {title}")
    consultas.append(title)

    def _parse(data: list[dict]) -> list[dict]:
        out = []
        for item in data:
            artista = (item.get("artist") or {}).get("name")
            if artista:
                out.append({
                    "title": item.get("title", ""),
                    "artist": artista,
                    "rank": item.get("rank", 0) or 0,
                })
        return out

    for q in consultas:
        resp = _deezer_request({"q": q, "limit": 10})
        out = _parse(resp.json().get("data", []))
        if out:
            return out
    return []


_itunes_block_until = 0.0


def _itunes_results(artist: str, title: str) -> list[dict]:
    global _itunes_block_until
    if time.monotonic() < _itunes_block_until:
        raise _ProveedorPausado()
    base = _artista_para_query(artist)
    term = f"{base} {title}".strip() if base else title
    resp = _http_get_reintento(
        "https://itunes.apple.com/search",
        params={"term": term, "entity": "song", "country": "ES", "limit": 10},
    )
    if resp.status_code == 429:
        _itunes_block_until = time.monotonic() + 300
        logger.warning("iTunes devolvió 429; se pausa 5 minutos")
        raise _ProveedorPausado()
    resp.raise_for_status()
    data = resp.json().get("results", [])
    return [
        {"title": r.get("trackName", ""), "artist": r.get("artistName", ""), "rank": 0}
        for r in data
        if r.get("artistName")
    ]


_MB_HEADERS = {
    "User-Agent": "kikusan-artist-cleanup/1.0 (https://github.com/jumate/kikusan)",
    "Accept": "application/json",
}
_MB_LOCK = threading.Lock()
_mb_last = 0.0
_mb_block_until = 0.0


def _musicbrainz_results(artist: str, title: str) -> list[dict]:
    global _mb_last, _mb_block_until
    if time.monotonic() < _mb_block_until:
        raise _ProveedorPausado()
    with _MB_LOCK:
        delay = 1.1 - (time.monotonic() - _mb_last)
        if delay > 0:
            time.sleep(delay)
        try:
            resp = _http_get_reintento(
                "https://musicbrainz.org/ws/2/recording/",
                params={"query": f'recording:"{title}"', "fmt": "json", "limit": 10},
                headers=_MB_HEADERS,
            )
            if resp.status_code in (429, 503):
                _mb_block_until = time.monotonic() + 600
                logger.warning(
                    "MusicBrainz devolvió %s; se pausa 10 minutos", resp.status_code
                )
                raise _ProveedorPausado()
            resp.raise_for_status()
            data = resp.json().get("recordings", [])
        finally:
            _mb_last = time.monotonic()
    out = []
    for rec in data:
        nombres = []
        for c in (rec.get("artist-credit") or []):
            if isinstance(c, dict):
                nm = c.get("name") or (c.get("artist") or {}).get("name")
                if nm:
                    nombres.append(nm)
        if nombres:
            out.append({
                "title": rec.get("title", ""),
                "artist": ", ".join(nombres),
                "rank": rec.get("score", 0) or 0,
            })
    return out


_PALABRAS_CANAL = (
    "music", "musica", "records", "record", "oficial", "official", "topic",
    "vevo", "channel", "canal", "label", "sello", "producciones",
    "productions", "entertainment", "films", "media", "spain", "espana",
    "latino", "tv",
)


def _es_canal_sospechoso(nombre: str) -> bool:
    """Heurística: ¿el nombre parece un canal/etiqueta en vez de un artista?"""
    c = comparable(nombre)
    if not c:
        return True
    return any(pal in c for pal in _PALABRAS_CANAL)


# Separadores claramente multi-artista. Deliberadamente NO incluye "/", ","
# ni "&" para no partir nombres propios como "AC/DC", "10,000 Maniacs" o
# "Derek & The Dominos".
_SEP_MULTI = re.compile(
    r"\s*(?:;|•|\bfeat\.?(?=\s)|\bft\.?(?=\s)|\bfeaturing\b)\s*",
    re.IGNORECASE,
)


def _normalizar_separador(nombre: str) -> str:
    """Reúne los componentes con el separador de Navidrome (", ")."""
    partes = [p.strip() for p in _SEP_MULTI.split(nombre) if p and p.strip()]
    salida: list[str] = []
    vistos: set[str] = set()
    for p in partes:
        c = comparable(p)
        if c and c not in vistos:
            vistos.add(c)
            salida.append(p)
    return ", ".join(salida) if salida else nombre.strip()


def _limpiar_resultado_canonico(nombre: str) -> str:
    limpio = limpiar_artista(nombre)
    return _normalizar_separador(limpio) if limpio else ""


def _pick_canonical(artist: str, title: str, results: list[dict]) -> dict | None:
    qn = _norm_title(title)
    if not qn:
        return None
    matches = [r for r in results if _titles_match(qn, _norm_title(r["title"]))]
    if not matches:
        return None
    partes = [comparable(c) for c in _componentes(limpiar_artista(artist))]
    partes = [c for c in partes if c]
    primario = partes[0] if partes else comparable(artist)

    def _coincide(resultado: dict) -> bool:
        ra = comparable(resultado["artist"])
        if not primario:
            return False
        if len(primario) >= 3 and (primario in ra or ra in primario):
            return True
        if len(primario) >= 5 and len(ra) >= 5:
            return SequenceMatcher(None, primario, ra).ratio() >= 0.8
        return False

    coincidentes = [r for r in matches if _coincide(r)]
    if coincidentes:
        coincidentes.sort(key=lambda r: r.get("rank", 0), reverse=True)
        best = coincidentes[0]
        matched = True
    else:
        matches.sort(key=lambda r: r.get("rank", 0), reverse=True)
        best = matches[0]
        matched = False
    all_artists = sorted({r["artist"] for r in matches})
    return {
        "artist": best["artist"],
        "all_artists": all_artists,
        "matched": matched,
    }


def _canonical_lookup(artist: str, title: str) -> tuple[dict | None, bool]:
    """Devuelve (resultado, hubo_respuesta).

    Prefiere un resultado cuyo artista coincida con el candidato; si ningún
    proveedor lo consigue, devuelve el mejor resultado sin coincidencia con
    ``matched=False`` (``resolve_artist`` decide si confiar en él).

    ``hubo_respuesta`` es False solo si todos los proveedores fallaron por red;
    así no cacheamos un "no encontrado" transitorio.
    """
    if not title or not _norm_title(title):
        return None, True
    busqueda = _limpiar_titulo_busqueda(title)
    hubo_respuesta = False
    mejor_sin_match: dict | None = None
    # Si el candidato es un artista real (no vacío ni con pinta de canal), basta
    # con Deezer: si no lo confirma, nos quedamos con el candidato. Los
    # proveedores secundarios (MusicBrainz/iTunes) solo se usan cuando hay que
    # buscar por título (canal/etiqueta o nombre vacío), reduciendo el riesgo de
    # 429/503 y de sustituciones raras.
    limpio_prev = limpiar_artista(artist)
    if not limpio_prev or _es_canal_sospechoso(limpio_prev):
        proveedores = (
            ("deezer", _deezer_results),
            ("musicbrainz", _musicbrainz_results),
            ("itunes", _itunes_results),
        )
    else:
        proveedores = (("deezer", _deezer_results),)
    for nombre, fn in proveedores:
        try:
            results = fn(artist, busqueda)
        except _ProveedorPausado:
            continue
        except Exception as exc:
            logger.warning(
                "Canonicalización %s falló para %r - %r: %s", nombre, artist, title, exc
            )
            continue
        hubo_respuesta = True
        canon = _pick_canonical(artist, title, results)
        if not canon:
            continue
        canon["provider"] = nombre
        if canon.get("matched"):
            logger.info(
                "Canonicalizado %r -> %r (%s, coincide) para %r",
                artist, canon["artist"], nombre, title,
            )
            return canon, True
        if mejor_sin_match is None:
            mejor_sin_match = canon
    if mejor_sin_match:
        logger.info(
            "Canonicalización sin coincidencia %r -> %r (%s) para %r",
            artist, mejor_sin_match["artist"], mejor_sin_match["provider"], title,
        )
    return mejor_sin_match, hubo_respuesta


def _maybe_grow_blacklist(limpio: str, canon: str, all_artists: list[str]) -> None:
    if not limpio:
        return
    canon_c = comparable(canon)
    if comparable(limpio) == canon_c:
        return
    all_c = [comparable(a) for a in all_artists if comparable(a)]
    comps = [c.strip() for c in SEPARADORES.split(limpio) if c and c.strip()]
    nuevos = []
    for comp in comps:
        cc = comparable(comp)
        if not cc or len(cc) < 3:
            continue
        if cc == canon_c or cc in canon_c or canon_c in cc:
            continue
        # No añadir un componente que aparezca en algún artista del resultado
        # (evita meter en la lista negra coautores reales tipo "Queen & Bowie").
        if any(cc in ac or ac in cc for ac in all_c):
            continue
        # Solo crecemos con nombres con pinta de canal/etiqueta: así nunca
        # metemos un coautor real (p. ej. "Reincidentes") por un resultado dudoso.
        if not _es_canal_sospechoso(comp):
            continue
        nuevos.append(comp)
    if nuevos:
        _add_canales(nuevos)


_SEP_GUION_TITULO = re.compile(r"\s+[-\u2013\u2014]\s+")
_CITA_ARTISTA_TITULO = re.compile(
    r'^\s*(?P<artista>.+?)\s*["“«](?P<cancion>[^"”»]+)["”»]'
)
_CITA_TITULO_ARTISTA = re.compile(
    r'^\s*["“«](?P<cancion>[^"”»]+)["”»]\s*[-\u2013\u2014]?\s*(?P<artista>.+?)\s*$'
)
_DOBLE_BARRA = re.compile(r"^\s*(?P<a>.+?)\s*//\s*(?P<b>.+?)\s*$")
_FEAT_TITULO = re.compile(
    r"[\(\[]\s*(?:feat\.?|ft\.?|featuring)\s+(?P<artista>[^\)\]]+)[\)\]]",
    re.IGNORECASE,
)
_PIPE = re.compile(r"\s*\|\s*")


def _limpiar_titulo_busqueda(title: str) -> str:
    """Título de canción para consultar APIs (sin colas/anotaciones)."""
    t = re.sub(r"\s*[\(\[].*?[\)\]]", "", title or "")
    for sep in (r"\s*\|\s*", r"\s*//\s*", r"\s+[-\u2013\u2014]\s+"):
        t = re.split(sep, t, maxsplit=1)[0]
    return t.strip(" -–—|:/\"“”«»'")


def extraer_candidatos_titulo(title: str) -> list[tuple[str, str]]:
    """Extrae (artista, canción) plausibles del título.

    Patrones: ``Artista - Canción``, ``Artista "Canción"``, ``"Canción" Artista``,
    ``Canción // Artista`` (ambos órdenes), ``(feat. X)`` y segmentos con ``|``.
    """
    t = (title or "").strip()
    if not t:
        return []
    out: list[tuple[str, str]] = []

    def add(artista: str, cancion: str) -> None:
        a = (artista or "").strip(" -–—|:/\"“”«»'")
        c = _limpiar_titulo_busqueda(cancion)
        if a and c:
            out.append((a, c))

    m = _CITA_ARTISTA_TITULO.match(t)
    if m:
        add(m.group("artista"), m.group("cancion"))
    m = _CITA_TITULO_ARTISTA.match(t)
    if m:
        add(m.group("artista"), m.group("cancion"))
    m = _DOBLE_BARRA.match(t)
    if m:
        a, b = m.group("a"), m.group("b")
        add(b, a)
        add(a, b)
    m = _SEP_GUION_TITULO.search(t)
    if m:
        add(t[: m.start()], t[m.end():])
    m = _FEAT_TITULO.search(t)
    if m:
        add(m.group("artista"), re.sub(r"[\(\[].*?[\)\]]", "", t))
    if "|" in t:
        partes = [p.strip() for p in _PIPE.split(t) if p.strip()]
        for i in range(len(partes) - 1):
            add(partes[i], partes[i + 1])

    vistos: set[tuple[str, str]] = set()
    res: list[tuple[str, str]] = []
    for a, c in out:
        ca, cc = comparable(a), comparable(c)
        if ca and cc and (ca, cc) not in vistos:
            vistos.add((ca, cc))
            res.append((a, c))
    return res


def _candidato_desde_fichero(filename: str, title: str) -> tuple[str, str] | None:
    """Si el nombre del fichero es ``Artista - <título>``, devuelve el artista."""
    if not filename:
        return None
    stem = Path(filename).stem
    m = _SEP_GUION_TITULO.search(stem)
    if not m:
        return None
    artista = stem[: m.start()].strip(" -–—")
    resto = stem[m.end():].strip()
    if not artista or not resto:
        return None
    ct, cr = comparable(title), comparable(resto)
    if ct and cr and (ct in cr or cr in ct):
        return artista, title
    return None


def _cuenta_acentos(texto: str) -> int:
    """Cuenta letras no ASCII (acentos, diéresis, ñ…)."""
    return sum(1 for c in (texto or "") if c.isalpha() and ord(c) > 127)


def _procesar_resultado(raw: str, limpio: str) -> str:
    if comparable(raw) and comparable(raw) == comparable(limpio):
        # Solo cambia caja/acentos/Unicode: usa la forma canónica sin tocar
        # separadores (así "AC/DC" o "Simon & Garfunkel" no se parten, pero
        # "MAGO DE OZ" -> "Mägo de Oz" y "Andres Calamaro" -> "Andrés Calamaro").
        # Si el nombre actual tiene más acentos que el canónico (p. ej. Deezer
        # devuelve "Manolo Garcia"), se conserva el actual para no perderlos.
        canon = limpiar_artista(raw) or raw
        if _cuenta_acentos(limpio) > _cuenta_acentos(canon):
            return limpio
        return canon
    return _limpiar_resultado_canonico(raw)


def resolve_artist(
    artist: str,
    title: str,
    *,
    network: bool | None = None,
    persist: bool = True,
    filename: str | None = None,
) -> str:
    """Limpia el artista y, si la red está activa, lo canonicaliza.

    - Sin red: solo regex + lista negra.
    - Con red: prueba primero el artista actual (si no es canal) y luego
      candidatos deducidos del título/nombre de fichero (``Artista - Canción``,
      ``Artista "Canción"``, ``//``, ``feat.``, ``|``). Acepta una sustitución
      solo si el resultado coincide con el candidato; para canales/vacío acepta
      la mejor búsqueda por título.
    - Un tag con 3+ créditos se reduce al artista primario si no hay confirmación.
    - ``persist=False`` (p. ej. en dry-run) no escribe caché ni lista negra.
    """
    limpio = limpiar_artista(artist)
    if network is None:
        network = canonical_enabled()
    if not network or not title:
        return limpio or (artist or "")
    key = f"{comparable(artist)}|{comparable(title)}"
    cached = _cache_get(key)
    if cached is not _MISSING:
        if cached:
            return cached
        return limpio or (artist or "")

    partes = _componentes(limpio)
    sospechoso = (not limpio) or _es_canal_sospechoso(limpio)

    def _es_sospechoso(nombre: str) -> bool:
        n = limpiar_artista(nombre)
        return (not n) or _es_canal_sospechoso(n)

    candidatos: list[tuple[str, str]] = []
    vistos: set[tuple[str, str]] = set()

    def _add_candidato(a: str, c: str) -> None:
        a = (a or "").strip()
        c = (c or "").strip()
        if not a or not c:
            return
        k = (comparable(a), comparable(c))
        if k not in vistos:
            vistos.add(k)
            candidatos.append((a, c))

    for a, c in extraer_candidatos_titulo(title):
        _add_candidato(limpiar_artista(a), c)
    fc = _candidato_desde_fichero(filename, title) if filename else None
    if fc:
        _add_candidato(limpiar_artista(fc[0]), fc[1])
    if len(partes) >= 3:
        # Tag con 3+ créditos (músicos/compositores): probar cada nombre como
        # artista para ver cuál confirma la canción (p. ej. "Mala Reputación").
        for comp in partes[:8]:
            _add_candidato(limpiar_artista(comp) or comp, title)
    _add_candidato(limpio or artist, title)

    fallback_info: dict | None = None
    hubo_respuesta = False
    for cand_artist, cand_title in candidatos:
        info, hubo = _canonical_lookup(cand_artist, cand_title)
        hubo_respuesta = hubo_respuesta or hubo
        if not info:
            continue
        if info.get("matched"):
            canon = _procesar_resultado(info["artist"], limpio)
            if not canon:
                continue
            if persist:
                _cache_set(key, canon)
                _cache_set(f"{comparable(canon)}|{comparable(title)}", canon)
                _maybe_grow_blacklist(limpio or artist, canon, info.get("all_artists", []))
            return canon
        if _es_sospechoso(cand_artist) and fallback_info is None:
            fallback_info = info

    if fallback_info:
        canon = _procesar_resultado(fallback_info["artist"], limpio)
        if canon:
            if persist:
                _cache_set(key, canon)
                _cache_set(f"{comparable(canon)}|{comparable(title)}", canon)
                _maybe_grow_blacklist(
                    limpio or artist, canon, fallback_info.get("all_artists", [])
                )
            return canon

    # Si el artista actual era un canal/etiqueta, confiamos en el primer
    # candidato no sospechoso deducido del título/nombre de fichero.
    if sospechoso:
        for ca, _ct in candidatos:
            if _es_sospechoso(ca):
                continue
            nombre = limpiar_artista(ca)
            if not nombre or comparable(nombre) == comparable(limpio):
                continue
            if persist:
                _cache_set(key, nombre)
                _cache_set(f"{comparable(nombre)}|{comparable(title)}", nombre)
            return nombre

    # Fallback final: créditos múltiples -> artista primario; si no, conservar.
    if len(partes) >= 3:
        primario = partes[0]
        if persist:
            _cache_set(key, primario)
            _cache_set(f"{comparable(primario)}|{comparable(title)}", primario)
        return primario
    if hubo_respuesta and persist:
        _cache_set(key, None)
    return limpio or (artist or "")
