# Kikusan fork: agent entry point

This repository is a personal fork of Kikusan. Use these documents as context:

- [README.md](./README.md): user-facing installation, configuration, and feature guide.
- [FORK_NOTES.md](./FORK_NOTES.md): canonical technical notes for this fork, including fork-specific behavior, operations, and recent changes.

`FORK_NOTES.md` replaces the former overlapping `CLAUDE_2.md` and
`CUSTOM_FEATURES.md`. Do not reintroduce duplicate feature descriptions here.

## Development

- Python support starts at 3.12; use `uv` for the project environment and commands.
- Treat implementation and tests as authoritative if documentation disagrees.
- Make focused changes and run the narrowest relevant tests first.
- Never add credentials to source code or documentation. Navidrome Subsonic
  authentication parameters may appear in HTTP request logs; redact them before
  sharing logs.
- Changes to containerized Python code require rebuilding and restarting the
  affected Docker service. See `FORK_NOTES.md` for the commands used here.
