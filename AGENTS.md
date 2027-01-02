# Working on judge

- No provider names or provider-specific code in this repository.
- Support the CLI on Linux with Python 3.11+ and macOS with Python 3.13+. Keep the embedded package usable on Python 3.11+ on both. Use only the standard library.
- Keep CLI transports separate from the portable files in [embed.json](judge/embed.json). Test the copied package when changing it.
- Keep tests offline. Use fake responses and temporary sessions. Never put credentials or private session records in fixtures.
- Run `python3 -B -m unittest discover -s tests` from the repository root. See [development](docs/development.md) for temporary directory requirements.
- Update the [CLI guide](docs/usage.md) and both READMEs when user-facing behavior changes. Use English except in README.ja.md.
