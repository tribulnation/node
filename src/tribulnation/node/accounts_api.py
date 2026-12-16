"""``/node/credentials`` (also ``/node/accounts``) and ``/node/engine/restart``: tn-node's side
of account management. ``/api/node/...`` are deprecated aliases (rewritten by the door).

Changes are staged: ``PUT``, ``DELETE`` and ``POST .../generate`` never restart the engine
unless called with ``?apply=true``. ``POST .../apply`` applies every staged change in one
engine restart (rolled back if the engine does not come up healthy); ``POST .../discard``
drops them. ``PUT ...?dry_run=true`` stages nothing: it answers whether the account would
be staged (scope, venue, label, connector), so a client can check before it asks a venue
for a key. ``GET`` lists each account with ``status`` (``applied`` or ``pending``),
``pending`` (``add``, ``replace``, ``delete`` or null) and a top-level ``pending_count``.

tn-node never touches the engine's files. Each write becomes a request file for the root
helper ``tn-ctl`` (see ``ctl.py``); tn-node waits for its answer and passes it on. Reads come
from ``accounts.json``, the public list tn-ctl keeps, plus the engine's own view.

Write endpoints need the ``accounts`` scope (the door checks it) and
``Content-Type: application/json``. Without a token, the request must come from an allowed
``Origin`` (the header must be present): with the content type that forces a CORS preflight,
so no other web page can send them. Responses never contain secrets.
"""

import asyncio
import contextlib
import json
import os
import time
from pathlib import Path
from typing_extensions import Any

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import accounts as acc
from .accounts import Invalid
from .config import Config

MAX_BODY = 16 * 1024
RESTART_NOTE = (
  'Restarting the engine stops every running task first (each cancels its open orders, '
  'up to 75 s), then starts the engine with the new accounts. Stacks come back only if '
  'the engine re-applies them on start ([daemon.stacks] reapply_on_start) or you re-apply '
  'them.'
)


class CtlClient:
  """Drops requests for tn-ctl and waits for the answers."""

  def __init__(
    self,
    requests_dir: Path,
    state_dir: Path,
    poll: float = 0.1,
    file_owner: tuple[int, int] | None = None,
  ):
    self.requests_dir = requests_dir
    self.state_dir = state_dir
    self.poll = poll
    self.file_owner = file_owner
    """``(uid, gid)`` for request files: root (``tn node credentials``) queues them as
    tn-node, the only owner tn-ctl accepts."""

  def ensure_dir(self) -> None:
    with contextlib.suppress(OSError):
      self.requests_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

  async def call(
    self,
    op: str,
    *,
    timeout: float,
    venue: str | None = None,
    label: str | None = None,
    body: dict[str, Any] | None = None,
  ) -> tuple[int, dict[str, Any]]:
    """``(http status, payload)``: tn-ctl's answer, or 503/504 when it does not come."""
    req_id = os.urandom(16).hex()
    req = {
      'op': op,
      'venue': venue,
      'label': label,
      'body': body or {},
      'deadline': time.time() + timeout,
    }
    self.ensure_dir()
    tmp = self.requests_dir / f'{req_id}.tmp'
    final = self.requests_dir / f'{req_id}.json'
    try:
      fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
      if self.file_owner is not None:
        os.fchown(fd, *self.file_owner)
      with os.fdopen(fd, 'w') as f:
        json.dump(req, f)
      os.replace(tmp, final)
    except OSError:
      with contextlib.suppress(OSError):
        os.unlink(tmp)
      return 503, {
        'error': 'tn-node cannot queue requests for tn-ctl (see journalctl -u tn-node)'
      }
    del req, body

    result_path = self.state_dir / 'results' / f'{req_id}.json'
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
      try:
        result = json.loads(result_path.read_text())
      except (FileNotFoundError, ValueError):
        await asyncio.sleep(self.poll)
        continue
      if result.get('ok'):
        return 200, result.get('data') or {}
      return int(result.get('status', 500)), {'error': result.get('error', 'failed')}
    with contextlib.suppress(OSError):
      os.unlink(final)  # not taken yet: withdraw it (it also carries secrets)
    return 504, {
      'error': 'tn-ctl did not answer in time (systemctl status tn-ctl.path tn-ctl.service)'
    }

  def manifest(self) -> dict[str, Any] | None:
    try:
      return json.loads((self.state_dir / 'accounts.json').read_text())
    except (OSError, ValueError):
      return None


def _err(status: int, reason: str) -> JSONResponse:
  return JSONResponse({'error': reason}, status_code=status)


async def _json_body(request: Request, *, required: bool) -> dict[str, Any]:
  """The request's JSON object, after the CSRF-shape checks.

  Raises:
    Invalid: no Origin, not JSON, too large, not an object.
  """
  caller = request.scope.get('tn.caller')
  by_token = caller is not None and caller.kind == 'token'
  if not by_token and 'origin' not in request.headers:
    raise Invalid(
      403, 'write requests need an Origin header (an allowed web page) or a token'
    )
  ctype = request.headers.get('content-type', '').split(';')[0].strip().lower()
  raw = b''
  async for chunk in request.stream():
    raw += chunk
    if len(raw) > MAX_BODY:
      raise Invalid(413, 'body too large')
  if not raw.strip() and not required:
    return {}
  if ctype != 'application/json':
    raise Invalid(415, 'send Content-Type: application/json')
  try:
    data = json.loads(raw)
  except ValueError:
    raise Invalid(400, 'body is not JSON') from None
  if not isinstance(data, dict):
    raise Invalid(400, 'body must be a JSON object')
  return data


def account_routes(
  config: Config,
  engine: httpx.AsyncClient,
  ctl: CtlClient,
  *,
  prefix: str = '/node/accounts',
  restart: bool = True,
) -> list[Route]:
  """The account routes under ``prefix``, and ``/node/engine/restart`` when ``restart``."""

  async def engine_view() -> tuple[dict[str, Any], set[str] | None]:
    try:
      h = await engine.get('/api/health', timeout=3.0)
      health = h.json() if h.status_code == 200 else {}
      healthy = health.get('status') == 'ok'
      ids: set[str] | None = None
      if healthy:
        m = await engine.get('/api/markets', timeout=10.0)
        if m.status_code == 200:
          ids = {str(a.get('id')) for a in m.json() if isinstance(a, dict)}
      return {'healthy': healthy, 'tasks': health.get('tasks')}, ids
    except (httpx.HTTPError, ValueError, AttributeError):
      return {'healthy': False, 'tasks': None}, None

  async def list_accounts(_: Request) -> Response:
    manifest = ctl.manifest()
    if manifest is None:
      status, payload = await ctl.call('refresh', timeout=min(config.ctl_timeout, 10.0))
      manifest = ctl.manifest()
      if manifest is None:
        return _err(
          status if status != 200 else 503, payload.get('error', 'no account list yet')
        )
    eng, ids = await engine_view()
    for row in manifest.get('accounts', []) + manifest.get('by_hand', []):
      # The engine lists markets only for venues with a connector and a catalogue entry.
      row['engine_markets'] = None if ids is None else row['label'] in ids
    manifest['engine'] = eng
    manifest['restart_note'] = RESTART_NOTE
    have = manifest.get('connectors')
    manifest['venues'] = [
      {
        'id': v.id,
        'network': v.network,
        'kind': v.kind,
        'put': acc.accepts_put(v),
        'connector': None if have is None else v.family in have,
      }
      for v in acc.VENUES.values()
    ]
    return JSONResponse(manifest)

  def flag(request: Request, name: str) -> bool:
    value = request.query_params.get(name, 'false').lower()
    if value not in ('true', 'false', '1', '0'):
      raise Invalid(400, f'{name}: true or false')
    return value in ('true', '1')

  def wants_apply(request: Request) -> bool:
    return flag(request, 'apply')

  def pending_count() -> int | None:
    m = ctl.manifest()
    return None if m is None else m.get('pending_count')

  async def apply_now() -> tuple[int, dict[str, Any]]:
    """Apply every staged change: 200 when applied, 502 when rolled back."""
    status, data = await ctl.call('apply', timeout=config.restart_timeout)
    if status != 200:
      return status, data
    data['pending_count'] = pending_count()
    return (200 if data.get('result') == 'applied' else 502), data

  async def staged(data: dict[str, Any], apply: bool) -> Response:
    """The answer to a staged change, applied first when asked."""
    status = 200
    if apply:
      status, data['apply'] = await apply_now()
    data['pending_count'] = pending_count()
    data['restart_needed'] = bool(data['pending_count'])
    return JSONResponse(data, status_code=status)

  async def generate(request: Request) -> Response:
    try:
      venue = acc.venue_of(request.path_params['venue'])
      apply = wants_apply(request)
      body = await _json_body(request, required=True)
      acc.parse_generate(venue, body)  # fail fast; tn-ctl checks again
    except Invalid as e:
      return _err(e.status, e.reason)
    status, data = await ctl.call(
      'generate', timeout=config.ctl_timeout, venue=venue.id, body=body
    )
    if status != 200:
      return JSONResponse(data, status_code=status)
    a = data['account']
    data['approval'] = acc.approval(
      venue,
      owner=a['owner'],
      agent_address=a['agent_address'],
      name=a['agent_name'],
      expires_ms=a['expires_at_ms'],
    )
    return await staged(data, apply)

  async def preflight(venue: acc.Venue, label: str) -> dict[str, Any]:
    """What ``?dry_run=true`` answers: would tn-ctl stage this account? From the public
    account list, without queueing anything for tn-ctl.

    Raises:
      Invalid: the label is taken (by hand, or by another venue), or no connector.
    """
    manifest = ctl.manifest()
    if manifest is None:
      status, payload = await ctl.call('refresh', timeout=min(config.ctl_timeout, 10.0))
      if (manifest := ctl.manifest()) is None:
        raise Invalid(
          status if status != 200 else 503, payload.get('error', 'no account list yet')
        )
    if label in {r.get('label') for r in manifest.get('by_hand', [])}:
      raise Invalid(409, f'engine.toml already defines account {label} by hand')
    row = next(
      (
        r
        for r in manifest.get('accounts', [])
        if r.get('label') == label and r.get('state') != 'removed'
      ),
      None,
    )
    if row is not None and row.get('venue') != venue.id:
      raise Invalid(409, f'label {label} is already used for {row.get("venue")}')
    have = manifest.get('connectors')
    if have is not None and venue.family not in have:
      raise Invalid(409, f'the engine on this node has no {venue.family} connector')
    return {
      'dry_run': True,
      'ok': True,
      'venue': venue.id,
      'label': label,
      'replaces': row is not None,
    }

  async def put_account(request: Request) -> Response:
    try:
      venue = acc.venue_of(request.path_params['venue'])
      label = acc.check_label(request.path_params['label'])
      apply = wants_apply(request)
      dry_run = flag(request, 'dry_run')
      body = await _json_body(request, required=not dry_run)
      if not acc.accepts_put(venue):
        raise Invalid(
          400, f'{venue.id} uses a key made on the node; use POST .../generate'
        )
      if dry_run:
        acc.parse_put(venue, body, None, preview=True)
        return JSONResponse(await preflight(venue, label))
      if venue.family == 'hyperliquid':
        acc.parse_put(venue, body, None)  # fail fast; tn-ctl checks again
    except Invalid as e:
      return _err(e.status, e.reason)
    status, data = await ctl.call(
      'put', timeout=config.ctl_timeout, venue=venue.id, label=label, body=body
    )
    del body
    if status != 200:
      return JSONResponse(data, status_code=status)
    return await staged(data, apply)

  async def delete_account(request: Request) -> Response:
    try:
      venue = acc.venue_of(request.path_params['venue'])
      label = acc.check_label(request.path_params['label'])
      apply = wants_apply(request)
      await _json_body(request, required=False)
    except Invalid as e:
      return _err(e.status, e.reason)
    status, data = await ctl.call(
      'delete', timeout=config.ctl_timeout, venue=venue.id, label=label
    )
    if status != 200:
      return JSONResponse(data, status_code=status)
    return await staged(data, apply)

  async def empty_post(request: Request, what: str) -> None:
    body = await _json_body(request, required=False)
    if body:
      raise Invalid(400, f'{what} takes an empty JSON object')

  async def apply_staged(request: Request) -> Response:
    try:
      await empty_post(request, 'apply')
    except Invalid as e:
      return _err(e.status, e.reason)
    status, data = await apply_now()
    return JSONResponse(data, status_code=status)

  async def discard_staged(request: Request) -> Response:
    try:
      await empty_post(request, 'discard')
    except Invalid as e:
      return _err(e.status, e.reason)
    status, data = await ctl.call('discard', timeout=config.ctl_timeout)
    if status == 200:
      data['pending_count'] = pending_count()
    return JSONResponse(data, status_code=status)

  async def restart_engine(request: Request) -> Response:
    try:
      await empty_post(request, 'restart')
    except Invalid as e:
      return _err(e.status, e.reason)
    status, data = await ctl.call('restart', timeout=config.restart_timeout)
    if status != 200 and (m := ctl.manifest()) is not None:
      data['last_restart'] = m.get('last_restart')
    return JSONResponse(data, status_code=status)

  routes = [
    Route(prefix, list_accounts, methods=['GET']),
    Route(prefix + '/apply', apply_staged, methods=['POST']),
    Route(prefix + '/discard', discard_staged, methods=['POST']),
    Route(prefix + '/{venue}/generate', generate, methods=['POST']),
    Route(prefix + '/{venue}/{label}', put_account, methods=['PUT']),
    Route(prefix + '/{venue}/{label}', delete_account, methods=['DELETE']),
  ]
  if restart:
    routes.append(Route('/node/engine/restart', restart_engine, methods=['POST']))
  return routes
