"""Manual smoke test for the Last.fm similar artists plugin."""

import logging
import os

from kikusan.plugins.lastfm_similar import LastfmSimilarPlugin


def run_test() -> None:
    required_environment = (
        "LASTFM_API_KEY",
        "LASTFM_USERNAME",
        "NAVIDROME_URL",
        "NAVIDROME_USER",
        "NAVIDROME_PASSWORD",
    )
    missing = [name for name in required_environment if not os.getenv(name)]
    if missing:
        raise RuntimeError(
            "Set these environment variables before running the smoke test: "
            + ", ".join(missing)
        )

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    config = {
        "api_key": os.environ["LASTFM_API_KEY"],
        "username": os.environ["LASTFM_USERNAME"],
        "discover_limit": 3,
        "library_limit": 2,
        "new_releases_limit": 1,
        "tracks_per_artist": 1,
        "seed_artists": "Dire Straits, Pink Floyd",
        "use_recent_listening": True,
        "deeper_cuts": False,
        "only_tags": "",
        "skip_tags": "",
        "exclude_artists": "",
    }

    print("\n--- INICIANDO PRUEBA DEL PLUGIN ---")
    songs = LastfmSimilarPlugin().fetch_songs(config)

    print("\n--- RESULTADOS DE LA PRUEBA ---")
    print(f"Se han encontrado {len(songs)} canciones.")
    for index, song in enumerate(songs, 1):
        print(f"{index}. [{song.reason}] {song.artist} - {song.title}")


if __name__ == "__main__":
    run_test()
