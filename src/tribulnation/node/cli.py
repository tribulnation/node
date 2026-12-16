"""``tn node``: run the control plane and ask it how things are."""

import json
import sys

import click

from .config import Config


@click.group()
def app() -> None:
  """The node: the front door to your Tribulnation engine (the tn-node service)."""


@app.command()
@click.option('--config', 'path', help='Config file (default /etc/tn-node/node.toml).')
def serve(path: str | None) -> None:
  """Serve the API on the configured local address."""
  import uvicorn

  from .app import create_app

  cfg = Config.load(path)
  try:
    asgi = create_app(cfg)
  except ValueError as e:
    click.echo(f'error: {e}', err=True)
    sys.exit(1)
  uvicorn.run(
    asgi,
    host=cfg.host,
    port=cfg.port,
    log_level='info',
    proxy_headers=False,
    server_header=False,
  )


@app.command()
@click.option('--config', 'path', help='Config file (default /etc/tn-node/node.toml).')
def status(path: str | None) -> None:
  """Print GET /status of the local node."""
  import httpx

  cfg = Config.load(path)
  try:
    r = httpx.get(f'http://{cfg.host}:{cfg.port}/status', timeout=5)
  except httpx.HTTPError as exc:
    click.echo(f'tn-node is not answering on {cfg.host}:{cfg.port}: {exc}', err=True)
    sys.exit(1)
  data = r.json()
  click.echo(json.dumps(data, indent=2))
  sys.exit(0 if data.get('engine', {}).get('healthy') else 2)


@app.group()
def token() -> None:
  """API tokens for scripts and AI agents (run on the node as root: sudo tn node token ...)."""


def _store(path: str | None):
  from .tokens import TokenStore

  cfg = Config.load(path)
  store = TokenStore(cfg.tokens_path)
  folder = store.path.parent
  if not folder.is_dir():
    click.echo(
      f'{folder} does not exist: is tn-node installed on this machine?', err=True
    )
    sys.exit(1)
  return store


def _need_access(store) -> None:
  import os

  if not os.access(store.path.parent, os.W_OK | os.X_OK):
    click.echo(
      f'cannot write {store.path}: run it as root (sudo tn node token ...)', err=True
    )
    sys.exit(1)


_CONFIG = click.option(
  '--config', 'path', help='Config file (default /etc/tn-node/node.toml).'
)


@token.command('create')
@click.option('--name', required=True, help='A label, e.g. "my-agent".')
@click.option(
  '--scope',
  'scope',
  required=True,
  help='Comma-separated: read, trade (engine writes), accounts (exchange accounts).',
)
@click.option(
  '--expires-days', type=int, default=None, help='Expire after N days (default: never).'
)
@_CONFIG
def token_create(
  name: str, scope: str, expires_days: int | None, path: str | None
) -> None:
  """Make a token and print it once (tn-node keeps only a hash)."""
  from .tokens import TokenError

  store = _store(path)
  _need_access(store)
  try:
    rec, tok = store.create(name, scope, expires_days)
  except TokenError as e:
    click.echo(f'error: {e.reason}', err=True)
    sys.exit(1)
  info = rec.public()
  click.echo(
    f'Made token {info["id"]} "{info["name"]}" (scopes: {",".join(info["scopes"])}; '
    f'expires: {info["expires"] or "never"}).',
    err=True,
  )
  click.echo('Copy it now, it is not shown again:', err=True)
  click.echo(tok)


@token.command('list')
@click.option('--json', 'as_json', is_flag=True, help='JSON output.')
@_CONFIG
def token_list(as_json: bool, path: str | None) -> None:
  """List tokens (never the tokens themselves)."""
  store = _store(path)
  _need_access(store)
  rows = [t.public() for t in store.list()]
  if as_json:
    click.echo(json.dumps({'tokens': rows}, indent=2))
    return
  if not rows:
    click.echo('No tokens.')
    return
  click.echo(
    f'{"ID":<13} {"NAME":<24} {"SCOPES":<20} {"CREATED":<21} {"LAST USED":<21} EXPIRES'
  )
  for r in rows:
    click.echo(
      f'{r["id"]:<13} {r["name"]:<24} {",".join(r["scopes"]):<20} {r["created"]:<21} '
      f'{r["last_used"] or "-":<21} {r["expires"] or "never"}'
    )


@token.command('revoke')
@click.argument('id_or_name')
@_CONFIG
def token_revoke(id_or_name: str, path: str | None) -> None:
  """Revoke a token by id or name; it stops working at once."""
  store = _store(path)
  _need_access(store)
  rec = store.find(id_or_name)
  if rec is None or not store.revoke(rec.id):
    click.echo(f'no token {id_or_name!r}', err=True)
    sys.exit(1)
  click.echo(f'Revoked {rec.id} "{rec.name}".')


@app.group()
def credentials() -> None:
  """Exchange-account credentials staged for the engine (run on the node as root)."""


def _ctl_client(path: str | None):
  import os
  import pwd
  from pathlib import Path

  from .accounts_api import CtlClient

  cfg = Config.load(path)
  if os.geteuid() != 0:
    click.echo('run it as root (sudo tn node credentials ...)', err=True)
    sys.exit(1)
  try:
    pw = pwd.getpwnam('tn-node')
  except KeyError:
    click.echo('no tn-node user: is tn-node installed on this machine?', err=True)
    sys.exit(1)
  client = CtlClient(
    Path(cfg.ctl_requests), Path(cfg.ctl_state), file_owner=(pw.pw_uid, pw.pw_gid)
  )
  return cfg, client


def _ctl_call(client, op: str, timeout: float) -> tuple[int, dict]:
  import asyncio

  return asyncio.run(client.call(op, timeout=timeout))


@credentials.command('list')
@click.option('--json', 'as_json', is_flag=True, help='JSON output.')
@_CONFIG
def credentials_list(as_json: bool, path: str | None) -> None:
  """List accounts (public parts only) and what is waiting to be applied."""
  cfg, client = _ctl_client(path)
  status, payload = _ctl_call(client, 'refresh', min(cfg.ctl_timeout, 10.0))
  m = client.manifest()
  if m is None:
    click.echo(f'error: {payload.get("error", "no account list")} ({status})', err=True)
    sys.exit(1)
  if as_json:
    click.echo(json.dumps(m, indent=2))
    return
  rows = m.get('accounts', []) + m.get('by_hand', [])
  if not rows:
    click.echo('No accounts.')
  else:
    click.echo(f'{"LABEL":<25} {"VENUE":<20} {"STATUS":<17} SECRETS SET')
    for r in rows:
      st = r.get('status', 'applied')
      if r.get('pending'):
        st = f'pending {r["pending"]}'
      if not r.get('managed', True):
        st += ' (by hand)'
      click.echo(
        f'{r["label"]:<25} {r["venue"]:<20} {st:<17} {",".join(r.get("secrets_set", [])) or "-"}'
      )
  n = m.get('pending_count') or 0
  last = m.get('last_apply') or {}
  if n:
    click.echo(
      f'{n} change(s) waiting: tn node credentials apply (restarts the engine) or discard.'
    )
  if last.get('result') == 'rolled_back':
    click.echo(f'Last apply was rolled back: {last.get("reason")}')


@credentials.command('apply')
@_CONFIG
def credentials_apply(path: str | None) -> None:
  """Apply every waiting change in one engine restart (rolled back if it fails)."""
  cfg, client = _ctl_client(path)
  click.echo('Applying (the engine restarts if anything changed)...', err=True)
  status, data = _ctl_call(client, 'apply', cfg.restart_timeout)
  if status != 200:
    click.echo(f'error: {data.get("error")} ({status})', err=True)
    sys.exit(1)
  if data.get('result') == 'applied':
    if data.get('restarted'):
      click.echo(
        f'Applied {data.get("applied_changes")} change(s); the engine is healthy.'
      )
    else:
      click.echo('Nothing to apply.')
    return
  click.echo(f'Rolled back: {data.get("reason")}', err=True)
  if not data.get('engine_healthy'):
    click.echo('The engine is still not healthy (journalctl -u tn-engine).', err=True)
  sys.exit(2)


@credentials.command('discard')
@_CONFIG
def credentials_discard(path: str | None) -> None:
  """Drop every waiting change (the engine keeps running as it is)."""
  cfg, client = _ctl_client(path)
  status, data = _ctl_call(client, 'discard', cfg.ctl_timeout)
  if status != 200:
    click.echo(f'error: {data.get("error")} ({status})', err=True)
    sys.exit(1)
  click.echo(f'Discarded {data.get("discarded", 0)} change(s).')


@app.command(hidden=True)
@click.option('--config', 'path', help='Config file (default /etc/tn-node/node.toml).')
@click.option(
  '--migrate', is_flag=True, help='Only move the old engine .env into credentials.env.'
)
def ctl(path: str | None, migrate: bool) -> None:
  """Handle queued account and restart requests (run as root by tn-ctl.service)."""
  from .ctl import main as ctl_main

  sys.exit(ctl_main(path, migrate=migrate))


def main() -> None:
  """The ``tn-node`` entry point the systemd units run; people use ``tn node``."""
  app(prog_name='tn-node')
