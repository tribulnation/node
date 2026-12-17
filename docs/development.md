<!-- github-only -->
<table><tr>
<td align="center"><a href="index.md">Docs</a></td>
<td align="center"><a href="install.md">Install</a></td>
<td align="center"><a href="accounts.md">Accounts</a></td>
<td align="center"><a href="access.md">Access</a></td>
<td align="center"><a href="security.md">Security</a></td>
<td align="center"><a href="acl.md">Access rule</a></td>
<td align="center"><b>Development</b></td>
</tr></table>
<!-- /github-only -->

# Development

```bash
uv venv -p 3.12 && uv pip install -e '.[test]' ruff pyright
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/pyright
shellcheck -x install.sh src/tribulnation/node/installer/{install,uninstall}.sh src/tribulnation/node/installer/lib/progress.sh
```

## Layout

```
src/tribulnation/node/   # the tn-node service and the `tn node` commands
  app.py                 # the HTTP front door: who is calling, scopes, proxying
  listeners.py           # loopback TCP (tokens only) and the door socket for tailscale serve
  rules.py               # path aliases, the scope each request needs, the deny list
  tokens.py              # hashed API tokens
  accounts.py            # venues, request validation, engine config rendering
  accounts_api.py        # /node/credentials endpoints
  ctl.py                 # the root helper run by tn-ctl.service
  cli.py                 # `tn node ...` (and the `tn-node` entry point systemd runs)
  installer/             # package data: what `tn node install` / `uninstall` run
    install.sh           # the installer (run as root)
    uninstall.sh
    lib/progress.sh      # the installer's step and progress output
    lib/firewall.sh      # the engine firewall (nftables table inet tn_node)
    systemd/             # the units the installer installs (tn-firewall loads the firewall)
install.sh               # the one-line installer: pinned uv, then `tn node install` from PyPI;
                         # run from a checkout, it installs tn-node from the checkout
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

The installer installs `tribulnation-node` from PyPI at its own version (`NODE_VERSION` in
`src/tribulnation/node/installer/install.sh`), and the one-line `install.sh` names that
version too; a test keeps both equal to `version` in `pyproject.toml`, so bump all three
together. Until the release is on PyPI, the one-line install from `main` fails, so merge the
release PR soon after the version bump.

To try an unreleased build, put the wheel in a local package index (a PEP 503 `simple/`
folder) and set `TN_NODE_INDEX_URL` to it (for testing only; it defaults to PyPI, takes only
`https://` or `file://` URLs, and `tn node install` passes it through `sudo`):
`TN_NODE_INDEX_URL=file:///srv/idx/simple/ tn node install`. Or run `sudo ./install.sh`
from the checkout.

<!-- next -->

---

← [Optional: isolate the node with a Tailscale access rule](acl.md)

<!-- /next -->
