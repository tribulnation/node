# Contributing

Bug reports and pull requests are welcome. For anything bigger than a fix, please open an issue first so we can agree on the approach. Security problems go through [SECURITY.md](SECURITY.md), not the issue tracker.

## Setup

```bash
git clone https://github.com/tribulnation/node.git
cd node
uv venv -p 3.12 && uv pip install -e '.[test]' ruff pyright
```

## Commands

- Format and lint: `ruff format .`, `ruff check .` (reads `ruff.toml`)
- Type checking: `pyright` (reads `pyrightconfig.json`)
- Tests: `pytest`
- Shell scripts: `shellcheck -x install.sh src/tribulnation/node/installer/{install,uninstall}.sh src/tribulnation/node/installer/lib/progress.sh`

CI runs all of these on every pull request (`.github/workflows/check.yml`). The tests don't need a node: nothing in them installs packages, starts services or talks to Tailscale.

## Repository layout

```
src/tribulnation/node/   # the tn-node service and the `tn node` commands
  installer/             # the installer `tn node install` runs (shipped in the package)
install.sh               # the one-line installer (or, run from a checkout, installs it)
docs/                    # user docs
tests/
```

More detail, including what each module does, is in [docs/development.md](docs/development.md).

## Guidelines

- Keep `tn-node` small and strict. It is the node's only door: a new route needs a scope in `rules.py` and tests for who may and may not use it.
- Never log or return secrets (exchange keys, tokens). The API returns which secret fields are set, never their values.
- User-facing commands are `tn node ...`; `tn-node` is only the service name.
- If you change routes, installer options or files on the node, update the matching page in `docs/` in the same pull request.

## Releasing

Bump `version` in `pyproject.toml` on a branch named `release/node` and open a pull request. Merging it publishes `tribulnation-node` to PyPI through trusted publishing and creates the `v<version>` tag and GitHub release (`.github/workflows/release.yml`). See [docs/development.md](docs/development.md#releases).
