# Kikusan fork: agent entry point

Personal fork of Kikusan.

## Docs (open only when needed)
- [FORK_NOTES.md](./FORK_NOTES.md): read before changing fork-specific
  behavior or deploying.
- [README.md](./README.md): read for user-facing installation, configuration
  or features.

Do not duplicate their content in this file.

## Development
- Python 3.12+; use `uv` for the environment and commands.
- Tests: `uv run pytest <path>`. Run the narrowest relevant tests first.
- Code and tests are authoritative if documentation disagrees.
- Make focused changes.
- Containerized Python changes need the affected Docker service rebuilt and
  restarted (commands in FORK_NOTES.md).

## Running tests from this SMB checkout

This working tree can live on an SMB share, where `uv run` fails because it
cannot execute `.venv/Scripts/python.exe` (`Acceso denegado`, os error 5).
Run pytest in Docker instead of using the host `.venv`:

```bash
sudo docker run --rm -e UV_PROJECT_ENVIRONMENT=/tmp/venv \
  -v "$PWD":/app -w /app \
  ghcr.io/astral-sh/uv:python3.14-bookworm \
  uv run --with pytest pytest tests/test_unavailable.py tests/test_cron_sync.py -q
```

- Run it from the repository root on the Docker host.
- Always pass `-e UV_PROJECT_ENVIRONMENT=/tmp/venv`: otherwise `uv` creates
  `/app/.venv` (i.e. the host's `./.venv`) owned by root and deletes any
  existing one. Nobody uses a host `.venv` in this checkout, so keep it out of
  the mounted tree.
- Matches the Dockerfile Python (3.14) and installs dependencies from
  `uv.lock`. The first run downloads dependencies; add
  `-v kikusan-uv-cache:/root/.cache/uv` to reuse the uv cache between runs.
- For the full test suite add `--with pytest-asyncio` (`test_queue.py` imports
  `pytest_asyncio`).
- The image built by `Dockerfile` only copies `kikusan/` and does not install
  `pytest`, so `docker compose exec kikusan-cron uv run pytest` does not work
  as-is. Mount the checkout as shown above (or rebuild with the tests).

## Secrets
- Never read `.env` files, or add credentials to code or docs.
- HTTP logs may contain Navidrome Subsonic auth parameters; redact them before
  sharing.