"""tn-node settings, read from a small TOML file (default ``/etc/tn-node/node.toml``)."""

import ipaddress
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing_extensions import Any

DEFAULT_PATH = '/etc/tn-node/node.toml'
DEFAULT_ORIGINS = ('https://app.tribulnation.com',)


@dataclass(frozen=True)
class Config:
  host: str = '127.0.0.1'
  port: int = 8795
  engine_url: str = 'http://127.0.0.1:312'
  engine_version: str | None = None
  """Written by install.sh; shown in /status."""
  door_socket: str | None = None
  """The unix socket `tailscale serve` proxies to (``/run/tn-node/door.sock``, written by
  install.sh). Only requests that come in on it may be the owner by ``Tailscale-User-Login``;
  on ``host:port`` only tokens work. Unset: no door socket, no browser owner."""
  allowed_origins: tuple[str, ...] = DEFAULT_ORIGINS
  owner_login: str | None = None
  """The Tailscale login of the node's owner (e.g. ``you@example.com``). A browser request
  is the owner's only when it comes in on the door socket from an allowed Origin *and*
  `tailscale serve` says it is from this login (``Tailscale-User-Login``). Written by install.sh: the login that
  approved the machine, or ``--owner-login``. Unset: no browser owner, tokens only."""
  tailscale_socket: str = '/var/run/tailscale/tailscaled.sock'
  tailscale_dns_name: str | None = None
  """Written by install.sh after `tailscale serve`; /status falls back to it when the local
  tailscaled API does not answer."""
  engine_home: str = '/var/lib/tn-engine'
  """The engine's folder: ``engine.toml`` (its ``[accounts]`` block written only by tn-ctl,
  as root). Its old ``.env`` is emptied: secrets live in ``engine_credentials``."""
  engine_credentials: str = '/etc/tn-engine/credentials.env'
  """The engine's secrets (root:tn-engine 0640), loaded by tn-engine.service
  (``EnvironmentFile=``) and written only by tn-ctl."""
  ctl_requests: str = '/var/lib/tn-node/requests'
  """Where tn-node drops requests for the tn-ctl helper (tn-node's own state dir)."""
  ctl_state: str = '/var/lib/tn-ctl'
  """tn-ctl's folder: staged accounts (root only), ``accounts.json`` and results (readable
  by the tn-node group)."""
  tokens_path: str = '/var/lib/tn-node/tokens.json'
  """API tokens, hashed (tn-node's state dir, 0600). See ``tokens.py``."""
  ctl_timeout: float = 20.0
  """Seconds tn-node waits for tn-ctl on an account change."""
  restart_timeout: float = 420.0
  """Seconds tn-node waits for an engine restart (stop, start, health, maybe a rollback)."""

  @classmethod
  def load(cls, path: str | Path | None = None) -> 'Config':
    """Read the file; a missing file gives the defaults, unknown keys are ignored."""
    p = Path(path or os.environ.get('TN_NODE_CONFIG', DEFAULT_PATH))
    if not p.exists():
      return cls()
    data = tomllib.loads(p.read_text())
    known = {k: data.pop(k) for k in list(data) if k in cls.__dataclass_fields__}
    if isinstance(known.get('owner_login'), str):
      known['owner_login'] = known['owner_login'].strip() or None
    if 'allowed_origins' in known:
      known['allowed_origins'] = tuple(
        str(o).rstrip('/') for o in known['allowed_origins']
      )
    return cls(**known)


def is_loopback(host: str) -> bool:
  """True for ``localhost`` and loopback addresses (127.0.0.0/8, ::1)."""
  if host.strip().lower() == 'localhost':
    return True
  try:
    return ipaddress.ip_address(host.strip().strip('[]')).is_loopback
  except ValueError:
    return False


def owner_login_from_status(status: dict[str, Any]) -> str | None:
  """The owner's login from ``tailscale status --json``: the user who logged this machine
  in. ``None`` for a tagged machine (it belongs to its tags, not to a user: the owner must
  then be given with ``--owner-login``) or when the answer has no such user."""
  me = status.get('Self') or {}
  if me.get('Tags'):
    return None
  user = (status.get('User') or {}).get(str(me.get('UserID')))
  login = (user or {}).get('LoginName') or ''
  return login.strip() or None
