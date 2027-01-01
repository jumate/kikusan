# Kikusan fork: technical notes

**Canonical fork-specific context. Last reviewed: 2026-11-28.**

Kikusan is a YouTube Music search and download tool with CLI, web, and cron
workflows. This repository is a personal fork of
[dadav/kikusan](https://github.com/dadav/kikusan), archived by its owner on
2026-03-30. The original MIT license and attribution are retained. The fork is
maintained on a best-effort basis.

See [README.md](./README.md) for user-facing setup and general features.
Implementation and tests are authoritative when behavior changes.

## Runtime and upstream differences

- Python requirement: `>=3.12`; dependencies and commands are managed with
  `uv`.
- The Docker image includes Deno. `yt-dlp[default,deno]` and the JavaScript
  runtime are used for YouTube extraction challenges.
- The lockfile currently pins yt-dlp `2026.10.26` and yt-dlp-ejs `0.8.0`.
  Recheck these versions after dependency updates.
- `kikusan/download.py` uses yt-dlp's `default` player client with
  `-tv_downgraded`; `kikusan/yt_dlp_wrapper.py` has alternate retry strategies
  for ambiguous YouTube extraction failures. This is the current state; older
  notes that said the client override had been removed are stale.
- Format selection prefers a compatible audio-only stream to avoid needless
  re-encoding. Check the actual yt-dlp output when investigating codec or
  quality regressions.
- LRCLIB lookups send an application User-Agent, retry transient failures, and
  avoid caching temporary failures as permanent "no lyrics" results.

When updating yt-dlp, use:

```bash
uv lock --upgrade-package yt-dlp
sudo docker compose build --no-cache kikusan-cron
sudo docker compose up -d kikusan-cron
```

## Download metadata cleanup

`kikusan/metadata_enrichment.py` cleans metadata tags after a download:

- Removes common channel branding from artist names and can infer an artist
  from a matching artist prefix in the downloaded title.
- Removes trailing video labels and parenthetical title annotations from the
  `TITLE` tag; parenthetical text is placed in `COMMENT` in front of the
  YouTube URL, which is preserved (and recovered from `description`/`purl` when
  the `comment` tag lacks it).
- Replaces generic/unknown genres when a specific genre is found, looking in
  this order: iTunes, Deezer, then MusicBrainz. The provider name is normalised
  with `kikusan.genres.normalizar_genero()`: translated to the canonical
  Spanish genre (`Alternativa y rock en español` -> `Rock Español`, `Música
  latina` -> `Latino`, `Pop/Rock` -> `Pop Rock`) and junk values
  (`people & blogs`, `music`, `entertainment`...) discarded so the next
  provider is tried. Existing specific genres in the file are translated the
  same way. The table mirrors `TRADUCCION_GENEROS` in
  `kikusan_config/rellenar_generos.py`; keep both in sync.
- The cleaner changes audio tags, not the physical filename.
- When a playlist returns a new video_id for a song whose audio file already
  exists, download() skips the download but updates the YouTube URL in the
  existing file's comment/description/purl tags to the new ID
  (update_youtube_url() in kikusan/metadata_enrichment.py), so the file
  does not keep pointing at the old video.

Cron playlist downloads call this from `kikusan/cron/sync.py`; queued web
downloads call it from `kikusan/queue.py`. Cron metadata extraction prefers
yt-dlp's `artist`, then `creator`, then `uploader`.

### Centralised artist noise list and canonicalisation

`kikusan/artist_cleanup.py` is the single implementation used by download
(`metadata_enrichment.apply_download_metadata`), `tagging.py` and
`retag.py`. The noise list lives in `kikusan_config/artistas_ruido.json`
(`regex` + `canales`), shared read-only with `audiomuse-proxy` and
`maestro-proxy` (env `RUIDO_JSON`, default `/data/artistas_ruido.json`).

- Deterministic step (offline): strip the `regex` tokens/brackets and drop any
  component of a multi-artist string that is in `canales`. A channel component
  is removed and only the real artist is kept.
- Artist inference: candidates are parsed from the title (`A - B`, `A "B"`,
  `"B" A`, `A // B`, `(feat. X)`, `|` segments) and, when it is
  `Artist - Title`, from the filename. Title-derived candidates are tried
  before the current artist; when the current artist is a channel/empty and
  nothing matches online, the first non-channel title/filename candidate is
  used. Titles match fuzzily (difflib ratio >= 0.85) and trailing dots are
  preserved (`U.D.O.`).
- Canonical step (network, env `KIKUSAN_ARTIST_CANONICAL`, default true):
  query Deezer (`q=<artista> <título>`), then MusicBrainz and iTunes (in that
  order) only when the candidate is empty/channel-like (title-only lookup);
  with a real-artist candidate only Deezer is used. Substitute only if the
  result matches the candidate or the candidate is empty / channel-like.
  Results are cached in `kikusan_config/artistas_canonico.json`
  (`KIKUSAN_ARTIST_CANON_CACHE`). iTunes backs off 5 min on 429 and MusicBrainz
  10 min on 429/503. Negative results are cached only when a provider answered
  (not on network errors).
- Multi-artist joining uses Navidrome's default separator `", "`; only clear
  separators (`;`, `•`, `feat.`, `ft.`) are split, never `/`, `,` or `&`, so
  names like `AC/DC`, `10,000 Maniacs` or `Derek & The Dominos` are not broken.
  The `alias` map in `artistas_ruido.json` resolves one-to-one channels offline
  for any title.
- `retag.py` (in `kikusan_config`) also cleans the artist tags of existing
  files; use `--dry-run` to preview and `--offline` to skip the network.

Focused tests: `tests/test_metadata_enrichment.py` and
`tests/test_cron_sync.py`.

## Navidrome rating purge

`purge_rating` is supported on both plugin flows and cron playlists. In a
playlist entry in `cron.yaml`, set an exact rating from 1 to 5:

```yaml
playlists:
  prueba:
    url: "https://music.youtube.com/playlist?list=PLAYLIST_ID"
    sync: true
    schedule: "0 6 * * *"
    purge_rating: 1
```

The playlist option is validated by `kikusan/cron/config.py`, stored on
`PlaylistConfig`, and passed by the scheduler to `kikusan/cron/sync.py`. It
still runs when the source playlist has no tracks. It requires
`NAVIDROME_URL`, `NAVIDROME_USER`, and `NAVIDROME_PASSWORD` in the cron
container.

The purge:

1. Authenticates to Navidrome's native API and pages through rated songs.
2. Selects songs whose rating equals the configured value and matches them to
   files in that playlist's saved state by normalized filename or metadata.
3. Deletes the audio file and its `.lrc` sidecar, while retaining the track in
   state so it is not downloaded again while still present in the source.
4. Rebuilds the M3U from paths that still exist and requests a Navidrome scan
   after successful deletion.

Deletion still respects cross-playlist/plugin references and the configured
Navidrome `keep` playlist; only the star protection for the rating being
purged is bypassed. `NAVIDROME_KEEP_PLAYLIST` changes the protected playlist
name; its default is `keep`. If that playlist is absent, the log says so and
that particular protection is not active.

The scan request uses the configured `NAVIDROME_USER` via the Subsonic API.
That account must be authorized to start scans. An HTTP 200 response can still
contain a Subsonic application error such as code 50; in that case, the files
may already be deleted, but the scan did not start. The current code does not
read `NAVIDROME_ADMIN_USER` or `NAVIDROME_ADMIN_PASSWORD` as separate scan
credentials.

The Last.fm plugin's `purge_rating` is configured inside its plugin `config`.
Its existing purge path requires `flow_name`; it retains plugin state after
purging for the same no-redownload behavior.

### Credential handling

Subsonic authentication values (`t` and `s`) can appear in request URLs logged
by HTTP clients. Redact these values before sharing logs; if exposed, rotate
the Navidrome password and update the container's secret/environment.

The recent cron run purged two one-star tracks successfully, but Navidrome
returned Subsonic error 50 for `startScan`, and the default `keep` playlist
was not present. This indicates an account-permission/configuration issue, not
a failed file purge.

## Last.fm plugin and Flow behavior

`kikusan/plugins/lastfm_similar.py` combines Last.fm recommendations with the
Navidrome library:

- Separates recommendations into Discover, Library, and new-release pools;
  new releases use ListenBrainz.
- Uses recent listening, optional seed artists, tag filters, genre selection,
  deeper cuts, and Navidrome checks to avoid duplicate tracks.
- Flow downloads can be grouped as a compilation with a shared album name and
  `AlbumArtist=Varios Artistas`; the recommendation reason and genre are stored
  in `COMMENT` and `GENRE`.
- Plugin sync rebuilds its M3U after purge and cleans temporary
  `recent_download` files.

The manual smoke test is `kikusan/plugins/test_plugin.py`. It imports the
plugin through `kikusan.plugins.lastfm_similar`, reads
`LASTFM_API_KEY`/`LASTFM_USERNAME` and Navidrome credentials from the
environment, and performs no network work during pytest collection. Do not
put real credentials in this file.

## Download pacing and throttling detection

Large cron playlist syncs download tracks sequentially. Once YouTube decides a
host is throttled, it answers `Video unavailable` for every following track,
which used to record the whole tail of the batch as unavailable (and, after
enough cycles, permanent).

`kikusan/cron/sync.py` (`download_new_tracks`) now:

- pauses `KIKUSAN_DOWNLOAD_DELAY_SECONDS` (default `3.0`) between tracks;
- on a `Video unavailable` error, rolls back that record, pauses
  `KIKUSAN_THROTTLE_BACKOFF_SECONDS` (default `30.0`) and retries the track
  once; a successful retry also drops any stale cooldown record;
- aborts the batch when `KIKUSAN_THROTTLE_MAX_STREAK` (default `3`) consecutive
  tracks keep failing even after the retry, rolling back those records so the
  remaining tracks stay pending for the next run.

`kikusan/unavailable.py` exposes `get_unavailable_record` and
`restore_unavailable_record` for that rollback. The plugin sync flow does not
use this pacing yet.

### Unplayable ids in YouTube Music playlists

yt-dlp occasionally returns, for a YouTube Music playlist entry, the id of a
"video" that is no longer available instead of the id of the song that the
YouTube Music UI shows for the same title (for example, `Amor Vertical (En
Directo)`: yt-dlp returns the dead video id, the UI a playable song id). Those
tracks fail as `Video unavailable`, and because the batch aborts after three
consecutive failures the rest of the playlist stays pending forever.

`kikusan/cron/sync.py` also has `YoutubeMusicAlternativeIds`: when a download
fails as unavailable and the playlist URL is a YouTube Music playlist, it
lists the playlist with `ytmusicapi` (unauthenticated) and looks up the
alternative id for the same title (exact normalized title first, then without
parentheticals; ties are disambiguated by artist; only when it is unique and
`playabilityStatus == OK`). The
track is retried with that id and the state stores it; if there is no
alternative the usual backoff/streak logic applies unchanged.

### File lookup no longer matches on a shared prefix

`_file_exists()` in `kikusan/download.py` (flat/pure_album) used to match any
file whose name started with the first 50 characters of the expected name.
With long multi-artist names (for example `Marea, César Ramallo, … - `), every
song of the batch shared those 50 characters, so a new song was taken as
already downloaded and `apply_download_metadata()` rewrote the title/URL of
another song's file. The lookup now accepts only the exact name, a name with a
suffix, or a name truncated to the byte limit.

### Stable ids when reading a YouTube Music playlist

`_fetch_youtube_tracks()` aligns the playlist entries with the listing
YouTube Music shows (`ytmusicapi`, unauthenticated) before comparing them with
the state: yt-dlp sometimes returns the id of a dead "video" where YouTube
Music shows the playable song id for the same title. Without it every sync
saw ~50 tracks as new and removed again (they were downloaded as "already
exists" and re-appended to the state). Only entries whose title matches at the
same position are replaced; anything unexpected keeps the yt-dlp id.

Focused tests: `tests/test_cron_sync.py` and `tests/test_config.py`.

## Other fork features

- Cron supports playlist, plugin, and YouTube Music Explore syncs, hooks, and
  Deezer playlist/album sources. Deezer tracks are resolved to YouTube Music
  before download.
- Deezer and YouTube cover art handling includes square crops and embedded
  artwork; temporary thumbnails are removed after embedding.
- The web UI includes search, playlists, Explore, and queue workflows. See
  `README.md` and the relevant code/tests for detailed endpoint behavior.
- `kikusan/unavailable.py` records unavailable videos with a configurable
  cooldown; `kikusan/replaygain.py` applies optional ReplayGain/R128 tags.
- Metadata and lyrics lookups use SQLite caching. Lyrics lookup has
  clean-metadata fallbacks for titles containing video labels or artist
  prefixes.
- `kikusan/reference_checker.py` protects files referenced by other playlists
  or plugins, starred in Navidrome, or present in the configured keep playlist.

## Useful code map

- `kikusan/cron/config.py`, `kikusan/models/cron.py`: cron configuration and
  validation.
- `kikusan/cron/scheduler.py`, `kikusan/cron/sync.py`: scheduling and playlist
  sync.
- `kikusan/plugins/sync.py`: plugin sync and plugin rating purge.
- `kikusan/navidrome.py`, `kikusan/reference_checker.py`: Navidrome API and
  safe-delete checks.
- `kikusan/metadata_enrichment.py`, `kikusan/tagging.py`, `kikusan/lyrics.py`:
  tags, lyrics, and enrichment.
- `kikusan/yt_dlp_wrapper.py`: extraction retries and cookie behavior.

## Development and operations

Run the focused tests for recent cron, purge, and metadata changes with:

```bash
uv run pytest tests/test_cron_sync.py tests/test_cron_config_urls.py \
  tests/test_navidrome.py tests/test_metadata_enrichment.py
```

Run all tests with `uv run pytest tests`. Tests involving POSIX shell commands
or Unix path expectations should be run in the Linux/Docker environment.

Run all cron jobs once:

```bash
sudo docker compose exec kikusan-cron \
  uv run kikusan cron --once --config /config/cron.yaml
```

After changing Python code used by the container, rebuild and restart it:

```bash
sudo docker compose build kikusan-cron
sudo docker compose up -d kikusan-cron
```
