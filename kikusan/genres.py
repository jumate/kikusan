"""Normalización de géneros musicales para el flujo de descarga.

Los proveedores devuelven nombres poco homogéneos: iTunes con ``country=ES``
usa géneros en español ("Alternativa y rock en español", "Música latina"), y
algunos son directamente basura ("people & blogs" es una categoría de YouTube).

``normalizar_genero`` traduce los conocidos a los nombres canónicos que usa el
resto de la biblioteca (``Rock Español``, ``Latino``, ``Pop Rock``...) y
devuelve ``""`` para los que deben descartarse.

La tabla es la misma que ``TRADUCCION_GENEROS`` en
``kikusan_config/rellenar_generos.py`` (ese script es standalone y no importa
kikusan). Si cambias una, cambia la otra para que ambos escriban lo mismo.
"""

# clave normalizada (minúsculas, espacios colapsados) -> género canónico.
# Un valor vacío significa "descartar este género y probar el siguiente
# proveedor".
TRADUCCION_GENEROS: dict[str, str] = {
    # iTunes ES / español
    "alternativa y rock en español": "Rock Español",
    "alternativa y rock en espanol": "Rock Español",
    "rock en español": "Rock Español",
    "rock en espanol": "Rock Español",
    "spanish rock": "Rock Español",
    "rock: independiente": "Rock Español",
    "pop en español": "Pop Español",
    "pop español": "Pop Español",
    "música latina": "Latino",
    "musica latina": "Latino",
    "urbano latino": "Latino",
    "pop latino": "Latino",
    "música mexicana": "Latino",
    "musica mexicana": "Latino",
    "músicas del mundo": "Música del Mundo",
    "musicas del mundo": "Música del Mundo",
    "cantautores contemporáneos": "Cantautor",
    "spanish singer": "Cantautor",
    "singer & songwriter": "Cantautor",
    # géneros en inglés (Deezer / MusicBrainz / iTunes)
    "latin": "Latino",
    "heavy metal": "Metal",
    "nu metal": "Metal",
    "metalcore": "Metal",
    "thrash metal": "Metal",
    "power metal": "Metal",
    "alternative": "Rock Alternativo",
    "alternativa": "Rock Alternativo",
    "alternative rock": "Rock Alternativo",
    "pop/rock": "Pop Rock",
    # basura (categorías de YouTube, valores genéricos)
    "people & blogs": "",
    "male vocalists": "",
    "entertainment": "",
    "music": "",
    "unknown": "",
    "desconocido": "",
}


def normalizar_genero(nombre: str) -> str:
    """Devuelve el género canónico o ``""`` si debe descartarse."""
    clave = " ".join((nombre or "").split()).lower()
    if not clave:
        return ""
    if clave in TRADUCCION_GENEROS:
        return TRADUCCION_GENEROS[clave]
    return (nombre or "").strip().title()
