# Development

```bash
uv venv -p 3.12 && uv pip install -e '.[test]' ruff pyright
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/pyright
shellcheck -x install.sh uninstall.sh lib/progress.sh
```

## Layout

```
src/tribulnation/node/   # the tn-node service and the `tn node` commands
  app.py                 # the HTTP front door: who is calling, scopes, proxying
  rules.py               # path aliases, the scope each request needs, the deny list
  tokens.py              # hashed API tokens
  accounts.py            # venues, request validation, engine config rendering
  accounts_api.py        # /node/credentials endpoints
  ctl.py                 # the root helper run by tn-ctl.service
  cli.py                 # `tn node ...` (and the `tn-node` entry point systemd runs)
systemd/                 # the units install.sh installs
lib/progress.sh          # the installer's step and progress output
install.sh, uninstall.sh
tests/
```

## CI

`.github/workflows/check.yml` runs on every pull request and push to `main`, on
GitHub-hosted runners: ruff, pyright, pytest, shellcheck, and a build of the sdist and
wheel checked with `twine check --strict`.

## Releases

To release, bump `version` in `pyproject.toml` on a `release/node` branch and merge it to
`main`. CI checks that the version went up. The release workflow
(`.github/workflows/release.yml`) builds the package from the merge commit, publishes it to
PyPI as `tribulnation-node` through a trusted publisher, and creates a `v<version>` tag and
GitHub release with generated notes. Other merges don't publish.

`install.sh` installs `tn-node` from the checkout it runs in, so a node picks up a new
version with `git pull && sudo ./install.sh` (see [Update](install.md#update)).
