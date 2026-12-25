# Contributing

Thanks for your interest. Intel Hub is a single-maintainer project, so the most useful contributions are clear bug reports and small, focused pull requests. For anything larger than a bug fix, please open an issue first so we can agree on the approach before you spend time on it.

By taking part you agree to follow the [Code of Conduct](CODE_OF_CONDUCT.md). Security problems go through the private process in [`SECURITY.md`](SECURITY.md), never through a public issue.

## Set up

```bash
uv venv --python 3.12.13
uv pip install --require-hashes -r requirements.lock
```

To run the service locally, copy the templates and fill them in (see [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md)):

```bash
cp .env.example .env
cp config.example.yaml config.yaml
docker compose up -d --build
```

## Before you open a pull request

All checks must pass; CI runs the same ones on every push to `main` and every pull request:

```bash
uv pip install ruff==0.17.8 mypy==2.5.0 types-PyYAML   # once; not part of the lock file
python -m compileall -q src tests
python -m unittest discover -s tests -p "test_*.py"
python scripts/audit_arch.py
python scripts/build_openapi.py --check
ruff check src tests scripts
mypy
```

After changing the API, run `python scripts/build_openapi.py` to update `docs/openapi.json`.

After changing `requirements.txt`, refresh the lock file:

```bash
uv pip compile requirements.txt --universal --python-version 3.12 --generate-hashes --no-header -o requirements.lock
```

- **Follow the rules in [`AGENTS.md`](https://github.com/fzh0919/intel-hub/blob/v0.4.0/AGENTS.md)** (as published with 0.4.0). They apply to human and AI-written code alike: the layer boundaries (`L0`–`L5`), file and function size limits, no silently swallowed exceptions, and the security redlines. `scripts/audit_arch.py` enforces the mechanical ones.
- **Tests stay offline.** No network access in tests; use fakes or mock transports.
- **Add or update tests** for any change that adds a branch, loop, parser or security check.
- **Keep the database compatible.** Schema changes must be idempotent migrations (`CREATE TABLE IF NOT EXISTS`, added columns); never drop tables.
- **New settings go into the templates.** Add them to `.env.example` or `config.example.yaml` and to [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md).
- **Never commit secrets or personal deployment files** (`.env`, `config.yaml`, `docker-compose.override.yml`, `data/`).
- **User-visible or contract changes** get a line in [`CHANGELOG.md`](CHANGELOG.md).

## AI-assisted contributions

This codebase is written by AI coding agents under human direction (see [`docs/BUILD_HISTORY.md`](docs/BUILD_HISTORY.md)), so AI-assisted pull requests are welcome on the same terms as any other: you are responsible for what you submit, you have read and understood every line, and the checks above pass. Please say in the pull request if an AI tool wrote most of the change.

## Commit messages

Use a short imperative subject in the [Conventional Commits](https://www.conventionalcommits.org/) style, for example `fix(collectors): retry on HTTP 503`, and explain *why* in the body when it is not obvious.

## License

By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE).
