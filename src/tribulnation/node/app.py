"""The tn-node HTTP app: the node's front door.

``/engine/api/*`` (and its WebSocket ``/engine/api/ws``) goes to the engine unchanged apart
from the deny list; ``/node/*`` is tn-node's own: status, exchange accounts, tokens. Callers
and scopes: see :class:`Door`. Today's unprefixed paths (``/api/*``, ``/api/node/*``,
``/status``) still work as deprecated aliases until Terminal moves to the prefixes.
"""

import asyncio
import contextlib
import ipaddress
import json
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing_extensions import Any
from urllib.parse import parse_qsl, urlencode

import httpx
from starlette.applications import Starlette
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocket

from . import __version__
from .accounts_api import CtlClient, account_routes
from .config import Config, is_loopback
from .listeners import DOOR_SOCKET, LISTENER_KEY, check_door_socket_path
from .rules import (
  ENGINE_PREFIX,
  ENGINE_WS_PATH,
  MAX_BODY,
  OWNER_CALLER,
  PUBLIC_PATHS,
  WS_PATH,
  Caller,
  Refused,
  allowed,
  canonical,
  check_path,
  clean_query,
  decide,
  needed_scopes,
)
from .tokens import TokenStore, token_routes

_METHODS = ['GET', 'PUT', 'POST', 'DELETE', 'PATCH', 'HEAD', 'OPTIONS']
_PASS_HEADERS = ('content-type',)
log = logging.getLogger('tribulnation.node')
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
SelfAddresses = Callable[[], Awaitable[frozenset[IPAddress] | None]]
"""Returns this machine's own Tailscale IPs, or ``None`` when unknown."""

WsConnect = Callable[[str], Awaitable[Any]]
"""Opens the engine WebSocket; returns an object with ``send``, ``recv`` and ``close``."""


async def _default_ws_connect(url: str) -> Any:
  from websockets.asyncio.client import connect

  return await connect(url, max_size=16 * 2**20, open_timeout=5)


class Door:
  """The front door: who is calling, may they send this, and which route serves it.

  - A foreign ``Origin`` gets 403 (a WebSocket is closed with 1008), as before.
  - ``Authorization: Bearer tn_tok_...`` is checked against the token store: a bad, revoked
    or expired token gets 401, a good one gives the token's scopes (with or without an
    allowed Origin).
  - No token, an allowed ``Origin`` and ``Tailscale-User-Login`` equal to the configured
    ``owner_login``, on a request that came in on the door socket: the owner (Terminal in
    the browser), all scopes. `tailscale serve` sets that header for requests from a
    tailnet user's device and removes any copy the client sent, and only root's tailscaled
    can connect to the door socket (see ``listeners.py``). On loopback TCP, which every
    local process can reach, the ``Tailscale-*`` headers are dropped before anything reads
    them: only tokens work there. The Origin alone is never enough (any tailnet peer can
    send one).
    tailscaled also serves on this machine's own Tailscale IPs for local programs, and it
    gives a connection from the machine itself the identity of the user who logged the
    machine in, i.e. the owner. So the owner path also needs ``X-Forwarded-For`` (which
    tailscaled always sets to the connection's source, replacing a client's copy) to be
    one peer address that is not one of this machine's own (``self_addresses``, from
    tailscaled's LocalAPI); unknown own addresses mean no owner (fail closed).
  - Otherwise: 401, except for the public ``/status``.
  - Then the scope check (403), and the deprecated unprefixed paths are rewritten to their
    prefixed form (``/api/*`` -> ``/engine/api/*``, ``/api/node/*`` -> ``/node/*``).

  The caller goes into ``scope['tn.caller']`` for the routes. Allowed origins get CORS
  headers and preflights.
  """

  def __init__(
    self,
    app: ASGIApp,
    allowed: tuple[str, ...],
    tokens: TokenStore,
    owner_login: str | None = None,
    self_addresses: SelfAddresses | None = None,
  ):
    self.app = app
    self.allowed = set(allowed)
    self.tokens = tokens
    self.owner_login = (owner_login or '').strip().lower() or None
    self.self_addresses = self_addresses

  def is_owner(self, headers: Headers) -> bool:
    """The request is from the owner's Tailscale login (header set by `tailscale serve`).
    Only for requests from the door socket: the caller checks that first."""
    login = _ts_login(headers.get(TS_LOGIN_HEADER))
    return self.owner_login is not None and login == self.owner_login

  async def from_peer(self, headers: Headers) -> bool:
    """tailscaled proxied this request for another tailnet device, not for a program on
    this machine that dialled the machine's own Tailscale IP (tailscaled would give that
    one the owner's login too). ``X-Forwarded-For`` is tailscaled's: it replaces any copy
    the client sent with the connection's source address. Fails closed."""
    values = headers.getlist('x-forwarded-for')
    if len(values) != 1 or self.self_addresses is None:
      return False
    ip = _plain_address(values[0])
    if ip is None or ip.is_loopback or ip.is_unspecified:
      return False
    own = await self.self_addresses()
    if not own:
      log.warning("owner request refused: this machine's Tailscale IPs are unknown")
      return False
    if ip in own:
      log.warning(
        'owner request refused: it came from this machine itself (%s), not from a device',
        ip,
      )
      return False
    return True

  async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
    if scope['type'] not in ('http', 'websocket'):
      return await self.app(scope, receive, send)
    via_serve = scope.get(LISTENER_KEY) == DOOR_SOCKET
    if not via_serve:
      scope = {**scope, 'headers': _without_tailscale_headers(scope['headers'])}
    ws = scope['type'] == 'websocket'
    headers = Headers(scope=scope)
    origin = headers.get('origin')

    async def refuse(status: int, reason: str, **extra: Any) -> None:
      if ws:
        await send({'type': 'websocket.close', 'code': 1008})
        return
      h = {'www-authenticate': 'Bearer realm="tn-node"'} if status == 401 else None
      body = {'error': reason, **extra}
      await JSONResponse(body, status_code=status, headers=h)(scope, receive, out)

    out = send
    if origin is not None:
      if origin.rstrip('/') not in self.allowed:
        return await refuse(403, 'origin not allowed')
      cors = {'access-control-allow-origin': origin, 'vary': 'Origin'}
      preflight = not ws and scope['method'] == 'OPTIONS'
      if preflight and 'access-control-request-method' in headers:
        cors |= {
          'access-control-allow-methods': 'GET, PUT, POST, DELETE',
          'access-control-allow-headers': 'content-type, authorization',
          'access-control-max-age': '600',
        }
        if headers.get('access-control-request-private-network') == 'true':
          cors['access-control-allow-private-network'] = 'true'
        return await Response(status_code=204, headers=cors)(scope, receive, send)

      async def send_cors(message: Message) -> None:
        if message['type'] == 'http.response.start':
          h = MutableHeaders(scope=message)
          for k, v in cors.items():
            h[k] = v
        await send(message)

      out = send_cors

    method = 'GET' if ws else scope['method']
    path = scope['path']
    raw_path = (
      (scope.get('raw_path') or path.encode()).decode('latin-1').split('?', 1)[0]
    )
    try:
      check_path(raw_path, path)
    except Refused as r:
      return await refuse(r.status, r.reason)
    path = canonical(path)

    auth = headers.get('authorization')
    caller: Caller | None
    if auth is not None:
      kind, _, token = auth.partition(' ')
      rec = self.tokens.verify(token.strip()) if kind.lower() == 'bearer' else None
      if rec is None:
        return await refuse(401, 'invalid, revoked or expired token')
      caller = Caller('token', frozenset(rec.scopes), rec.id, rec.name)
    elif (
      via_serve
      and origin is not None
      and self.is_owner(headers)
      and await self.from_peer(headers)
    ):
      caller = OWNER_CALLER
    elif path in PUBLIC_PATHS:
      caller = None
    elif origin is not None:
      return await refuse(
        401,
        'not the node owner: open the Terminal from a device logged in to Tailscale as '
        'the owner, or send Authorization: Bearer tn_tok_...',
      )
    else:
      return await refuse(
        401,
        'send Authorization: Bearer tn_tok_... (make one in the Terminal or with tn node token create)',
      )

    if caller is not None and not allowed(caller.scopes, method, path):
      need = sorted(needed_scopes(method, path))
      return await refuse(
        403,
        f'this token cannot {method} {path} (needs scope: {" or ".join(need)})',
        needs=need,
      )

    if path != scope['path']:
      scope = {**scope, 'path': path, 'raw_path': path.encode('latin-1')}
    scope = {**scope, 'tn.caller': caller}
    await self.app(scope, receive, out)


_NAT64 = ipaddress.ip_network('64:ff9b::/96')
_V4_COMPAT = ipaddress.ip_network('::/96')


def _plain_address(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
  """``value`` as one plain address, with an IPv4 address written in IPv6 form (v4-mapped,
  NAT64, v4-compatible, 6to4, Teredo) turned back into IPv4, so the node's own addresses
  can't be spelled another way. None (refuse) for anything else, an IPv6 zone ID included:
  tailscaled never sends one."""
  try:
    ip = ipaddress.ip_address(value.strip())
  except ValueError:
    return None
  if not isinstance(ip, ipaddress.IPv6Address):
    return ip
  if ip.scope_id is not None:
    return None
  if ip.ipv4_mapped is not None:
    return ip.ipv4_mapped
  if ip in _NAT64 or (ip in _V4_COMPAT and int(ip) > 1):
    return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
  if ip.sixtofour is not None:
    return ip.sixtofour
  if ip.teredo is not None:
    return ip.teredo[1]
  return ip


TS_LOGIN_HEADER = 'tailscale-user-login'


def _without_tailscale_headers(headers: Any) -> list[tuple[bytes, bytes]]:
  """``headers`` (ASGI) without any ``Tailscale-*`` header: off the door socket, they are
  whatever a local process chose to send."""
  return [(k, v) for k, v in headers if not k.lower().startswith(b'tailscale-')]


def _ts_login(value: str | None) -> str | None:
  """The login in a ``Tailscale-User-Login`` header, lower-cased. Tailscale encodes a
  non-ASCII value as an RFC 2047 encoded-word (``=?utf-8?q?...?=``)."""
  if not value:
    return None
  value = value.strip()
  if value.startswith('=?'):
    from email.header import decode_header, make_header

    try:
      value = str(make_header(decode_header(value)))
    except Exception:  # noqa: BLE001 - a malformed header is no login
      return None
  return value.strip().lower() or None


def _error(status: int, reason: str) -> JSONResponse:
  return JSONResponse({'error': reason}, status_code=status)


def create_app(
  config: Config,
  *,
  transport: httpx.AsyncBaseTransport | None = None,
  ws_connect: WsConnect = _default_ws_connect,
  ctl: CtlClient | None = None,
  tokens: TokenStore | None = None,
  self_addresses: SelfAddresses | None = None,
) -> ASGIApp:
  """Build the app. ``transport``, ``ws_connect``, ``ctl``, ``tokens`` and
  ``self_addresses`` (this machine's Tailscale IPs, by default from tailscaled's LocalAPI)
  are swapped in by the tests. Refuses a non-loopback ``host``: `tailscale serve` is the
  only way in from the tailnet.

  The app honours the owner's identity header only on requests marked as from the door
  socket (:class:`~.listeners.Listener`); ``tn node serve`` wraps it once per listener."""
  if not is_loopback(config.host):
    raise ValueError(
      f'tn-node must listen on loopback only (127.0.0.1 or ::1), not {config.host!r}: '
      'tailscale serve is the only way in from the tailnet'
    )
  if config.door_socket is not None:
    check_door_socket_path(config.door_socket)
  started = time.monotonic()
  engine = httpx.AsyncClient(
    base_url=config.engine_url, transport=transport, timeout=30.0
  )
  tailscale = _TailscaleName(config.tailscale_socket, config.tailscale_dns_name)
  ctl = ctl or CtlClient(Path(config.ctl_requests), Path(config.ctl_state))
  tokens = tokens or TokenStore(config.tokens_path)

  async def status(_: Request) -> Response:
    try:
      r = await engine.get('/api/health', timeout=3.0)
      health: Any = r.json() if r.status_code == 200 else {'http_status': r.status_code}
      healthy = r.status_code == 200 and health.get('status') == 'ok'
    except (httpx.HTTPError, ValueError) as exc:
      health, healthy = {'error': type(exc).__name__}, False
    return JSONResponse(
      {
        'node': {
          'version': __version__,
          'uptime_s': round(time.monotonic() - started),
        },
        'engine': {
          'version': config.engine_version,
          'healthy': healthy,
          'health': health,
        },
        'tailscale': {'dns_name': await tailscale.get()},
      }
    )

  async def proxy(request: Request) -> Response:
    scope = request.scope
    query = parse_qsl(scope.get('query_string', b'').decode('latin-1'), True)
    try:
      body = await _read_body(request)
      fwd = decide(request.method, scope['path'][len(ENGINE_PREFIX) :], query, body)
    except Refused as r:
      return _error(r.status, r.reason)
    headers = {}
    if fwd.body:
      headers['content-type'] = request.headers.get('content-type', 'application/json')
    try:
      r = await engine.request(
        fwd.method, fwd.path, params=fwd.query, content=fwd.body, headers=headers
      )
    except httpx.HTTPError as exc:
      return _error(502, f'engine unreachable ({type(exc).__name__})')
    keep = {k: v for k, v in r.headers.items() if k.lower() in _PASS_HEADERS}
    return Response(r.content, status_code=r.status_code, headers=keep)

  async def ws_proxy(ws: WebSocket) -> None:
    query = parse_qsl(ws.scope.get('query_string', b'').decode('latin-1'), True)
    url = config.engine_url.replace('http', 'ws', 1) + ENGINE_WS_PATH
    url += '?' + urlencode(clean_query(query))
    try:
      upstream = await ws_connect(url)
    except Exception:  # noqa: BLE001 - any failure means the engine is not there
      await ws.close(code=1011)
      return
    await ws.accept()

    async def client_to_engine() -> None:
      while True:
        msg = await ws.receive()
        if msg['type'] == 'websocket.disconnect':
          return
        if msg.get('text') is not None:
          await upstream.send(msg['text'])

    async def engine_to_client() -> None:
      while True:
        msg = await upstream.recv()
        await (ws.send_text(msg) if isinstance(msg, str) else ws.send_bytes(msg))

    tasks = [asyncio.ensure_future(t()) for t in (client_to_engine, engine_to_client)]
    try:
      await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
      for t in tasks:
        t.cancel()
      await asyncio.gather(*tasks, return_exceptions=True)
      with contextlib.suppress(Exception):
        await upstream.close()
      with contextlib.suppress(Exception):
        await ws.close()

  @contextlib.asynccontextmanager
  async def lifespan(_: Starlette):
    ctl.ensure_dir()
    yield
    await engine.aclose()

  app = Starlette(
    routes=[
      Route('/node/status', status, methods=['GET']),
      Route('/status', status, methods=['GET']),  # deprecated alias, public
      *account_routes(config, engine, ctl, prefix='/node/accounts'),
      *account_routes(config, engine, ctl, prefix='/node/credentials', restart=False),
      *token_routes(tokens),
      WebSocketRoute(WS_PATH, ws_proxy),
      Route(ENGINE_PREFIX + '/{path:path}', proxy, methods=_METHODS),
    ],
    lifespan=lifespan,
  )
  own = self_addresses or _TailnetSelf(config.tailscale_socket).get
  return Door(
    app, config.allowed_origins, tokens, config.owner_login, self_addresses=own
  )


async def _read_body(request: Request) -> bytes:
  """The body, refusing early once it passes the size limit."""
  chunks: list[bytes] = []
  size = 0
  async for chunk in request.stream():
    size += len(chunk)
    if size > MAX_BODY:
      raise Refused(413, 'body too large')
    chunks.append(chunk)
  return b''.join(chunks)


async def _localapi_status(socket: str) -> dict[str, Any]:
  """``/localapi/v0/status`` from the local tailscaled (any user may read it)."""
  transport = httpx.AsyncHTTPTransport(uds=socket)
  async with httpx.AsyncClient(transport=transport, timeout=2.0) as c:
    r = await c.get('http://local-tailscaled.sock/localapi/v0/status')
  r.raise_for_status()
  return json.loads(r.content)


class _TailnetSelf:
  """This machine's own Tailscale IPs, from the local tailscaled API, for
  :meth:`Door.from_peer`. Cached for a few seconds; a miss (tailscaled down or not logged
  in) is ``None``, which refuses the owner path, and is retried soon."""

  TTL_HIT = 10.0
  TTL_MISS = 1.0

  def __init__(self, socket: str):
    self.socket = socket
    self.value: frozenset[IPAddress] | None = None
    self.until = 0.0

  async def get(self) -> frozenset[IPAddress] | None:
    now = time.monotonic()
    if now < self.until:
      return self.value
    try:
      ips = (await _localapi_status(self.socket))['Self']['TailscaleIPs']
      self.value = frozenset(ipaddress.ip_address(str(ip)) for ip in ips) or None
    except Exception:  # noqa: BLE001 - tailscale missing, not logged in, odd answer
      self.value = None
    self.until = now + (self.TTL_HIT if self.value else self.TTL_MISS)
    return self.value


class _TailscaleName:
  """This machine's tailnet DNS name, from the local tailscaled API.

  A name is cached for a minute. A miss (tailscaled not running or not logged in yet, as
  during the install) is retried after a few seconds, so it is never stuck on ``None`` once
  the machine has joined; meanwhile the name install.sh wrote into node.toml is used.
  """

  TTL_HIT = 60.0
  TTL_MISS = 5.0

  def __init__(self, socket: str, fallback: str | None = None):
    self.socket = socket
    self.fallback = (fallback or '').rstrip('.') or None
    self.value: str | None = None
    self.until = 0.0

  async def get(self) -> str | None:
    now = time.monotonic()
    if now < self.until:
      return self.value or self.fallback
    try:
      status = await _localapi_status(self.socket)
      self.value = (status['Self']['DNSName'] or '').rstrip('.') or None
    except Exception:  # noqa: BLE001 - tailscale missing or not logged in
      self.value = None
    self.until = now + (self.TTL_HIT if self.value else self.TTL_MISS)
    return self.value or self.fallback
