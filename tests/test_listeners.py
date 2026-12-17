"""The owner's identity header counts only on the door socket.

tn-node listens on loopback TCP (any local process can connect) and on a unix socket only
root's tailscaled can reach. ``Tailscale-User-Login`` is the owner only on the socket; on
TCP every ``Tailscale-*`` header is dropped and only tokens work.
"""

import asyncio
import contextlib
import os
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from door_fakes import PEER_IP, self_ips
from starlette.responses import JSONResponse
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_door import FakeCtl
from test_node import ALLOWED, OWNER_HEADERS, OWNER_LOGIN, FakeEngine, FakeTailscaled

from tribulnation.node.app import Door, create_app
from tribulnation.node.config import Config
from tribulnation.node.listeners import (
  DOOR_SOCKET,
  LISTENER_KEY,
  LOOPBACK,
  Listener,
  bind_door_socket,
  serve,
)
from tribulnation.node.tokens import TokenStore

ROUTES = [
  ('GET', '/engine/api/tasks'),
  ('GET', '/node/tokens'),
  ('GET', '/node/accounts'),
  ('GET', '/api/tasks'),  # deprecated alias
]
FORGED = [
  OWNER_HEADERS,
  {**OWNER_HEADERS, 'tailscale-user-name': 'Owner', 'tailscale-headers-info': 'x'},
  {**OWNER_HEADERS, 'tn.listener': DOOR_SOCKET, 'x-tn-listener': DOOR_SOCKET},
]


@pytest.fixture
def store(tmp_path):
  return TokenStore(tmp_path / 'tokens.json')


@pytest.fixture
def parts(tmp_path, store):
  engine = FakeEngine()
  cfg = Config(
    owner_login=OWNER_LOGIN,
    tailscale_socket='/nonexistent',
    tokens_path=str(store.path),
  )
  app = create_app(
    cfg,
    transport=httpx.ASGITransport(app=engine.app),
    ctl=FakeCtl(),  # pyright: ignore[reportArgumentType]
    tokens=store,
    self_addresses=self_ips,
  )
  return app, engine


@pytest.mark.parametrize('method,path', ROUTES)
@pytest.mark.parametrize('headers', FORGED)
@pytest.mark.parametrize('listener', [None, LOOPBACK])
def test_owner_headers_over_tcp_are_refused(parts, listener, headers, method, path):
  """A local process on 127.0.0.1:8795 sending the owner's headers gets 401; nothing
  reaches the engine. ``None``: no listener mark at all (fails closed)."""
  app, engine = parts
  app = app if listener is None else Listener(app, listener)
  with TestClient(app) as c:
    r = c.request(method, path, headers=headers)
  assert r.status_code == 401, r.text
  assert 'not the node owner' in r.json()['error']
  assert [s for s in engine.seen if s['path'] != '/api/health'] == []


@pytest.mark.parametrize('method,path', ROUTES)
def test_owner_headers_over_the_door_socket_are_the_owner(parts, method, path):
  app, _ = parts
  with TestClient(Listener(app, DOOR_SOCKET)) as c:
    r = c.request(method, path, headers=OWNER_HEADERS)
  assert r.status_code == 200, r.text


def test_owner_headers_over_the_door_socket_still_need_the_login(parts):
  app, _ = parts
  with TestClient(Listener(app, DOOR_SOCKET)) as c:
    assert c.get('/node/tokens', headers={'origin': ALLOWED}).status_code == 401
    other = {'origin': ALLOWED, 'tailscale-user-login': 'someone@example.com'}
    assert c.get('/node/tokens', headers=other).status_code == 401


@pytest.mark.parametrize('listener', [LOOPBACK, DOOR_SOCKET])
def test_tokens_work_on_both_listeners(parts, store, listener):
  app, _ = parts
  _, tok = store.create('r', ['read'])
  with TestClient(Listener(app, listener)) as c:
    r = c.get('/engine/api/tasks', headers={'authorization': f'Bearer {tok}'})
    assert r.status_code == 200, r.text
    # A token with the owner's headers over TCP is still just the token (403 here).
    r = c.get(
      '/node/tokens', headers={**OWNER_HEADERS, 'authorization': f'Bearer {tok}'}
    )
    assert r.status_code == 403


def test_public_status_on_tcp(parts):
  app, _ = parts
  with TestClient(Listener(app, LOOPBACK)) as c:
    assert c.get('/status', headers=OWNER_HEADERS).status_code == 200


def test_websocket_owner_over_tcp_is_closed(parts):
  app, _ = parts
  with TestClient(Listener(app, LOOPBACK)) as c:
    with (
      pytest.raises(WebSocketDisconnect) as e,
      c.websocket_connect('/engine/api/ws', headers=OWNER_HEADERS) as ws,
    ):
      ws.receive_text()
    assert e.value.code == 1008


async def test_tailscale_headers_dropped_off_the_socket(store):
  """Off the door socket nothing behind the door sees a ``Tailscale-*`` header."""
  seen: list[list] = []

  async def inner(scope, receive, send):
    seen.append([(k, v) for k, v in scope['headers'] if k.startswith(b'tailscale-')])
    await JSONResponse({})(scope, receive, send)

  _, tok = store.create('r', ['read'])
  door = Door(inner, (ALLOWED,), store, OWNER_LOGIN)
  headers = {
    **OWNER_HEADERS,
    'Tailscale-User-Name': 'x',
    'authorization': f'Bearer {tok}',
  }
  for listener, kept in ((LOOPBACK, False), (DOOR_SOCKET, True)):
    t = httpx.ASGITransport(app=Listener(door, listener))
    async with httpx.AsyncClient(transport=t, base_url='http://t') as c:
      assert (await c.get('/node/status', headers=headers)).status_code == 200
    assert bool(seen[-1]) is kept


async def test_listener_marks_only_http_and_websocket():
  got = []

  async def inner(scope, receive, send):
    got.append(scope.get(LISTENER_KEY))

  await Listener(inner, DOOR_SOCKET)({'type': 'lifespan'}, None, None)  # pyright: ignore[reportArgumentType]
  await Listener(inner, DOOR_SOCKET)({'type': 'http', LISTENER_KEY: 'x'}, None, None)  # pyright: ignore[reportArgumentType]
  assert got == [None, DOOR_SOCKET]


# --- the socket itself -------------------------------------------------------------------


@pytest.fixture
def rundir(tmp_path):
  d = tmp_path / 'run'
  d.mkdir(mode=0o700)
  d.chmod(0o700)
  return d


def test_bind_door_socket_is_0600(rundir):
  path = rundir / 'door.sock'
  s = bind_door_socket(str(path))
  try:
    st = path.stat()
    assert stat.S_ISSOCK(st.st_mode)
    assert stat.S_IMODE(st.st_mode) == 0o600
  finally:
    s.close()
  # a stale socket from an earlier run is replaced
  bind_door_socket(str(path)).close()


def test_bind_door_socket_refuses(rundir, tmp_path):
  open_dir = tmp_path / 'open'
  open_dir.mkdir()
  open_dir.chmod(0o755)
  with pytest.raises(ValueError, match='closed to everyone else'):
    bind_door_socket(str(open_dir / 'door.sock'))
  (rundir / 'file').write_text('x')
  with pytest.raises(ValueError, match='not a socket'):
    bind_door_socket(str(rundir / 'file'))
  with pytest.raises(ValueError, match='absolute'):
    bind_door_socket('door.sock')


def test_create_app_checks_the_socket_path(store):
  with pytest.raises(ValueError, match='absolute'):
    create_app(Config(door_socket='run/door.sock', tailscale_socket='/x'), tokens=store)


def _free_port() -> int:
  with socket.socket() as s:
    s.bind(('127.0.0.1', 0))
    return s.getsockname()[1]


async def test_real_servers_tcp_and_socket(parts, rundir):
  """Both uvicorn servers on one loop: the owner over the socket, 401 over TCP, the
  lifespan once, and the socket gone after a stop."""
  app, _ = parts
  started: list[str] = []

  async def lifespan_probe(scope, receive, send):
    if scope['type'] == 'lifespan':
      started.append('lifespan')
    await app(scope, receive, send)

  port = _free_port()
  sock_path = str(rundir / 'door.sock')
  task = asyncio.create_task(
    serve(
      lifespan_probe,
      host='127.0.0.1',
      port=port,
      door_socket=sock_path,
      log_config=None,
      access_log=False,
    )
  )
  try:
    for _ in range(100):
      if os.path.exists(sock_path):
        with contextlib.suppress(httpx.HTTPError):
          async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=sock_path)
          ) as c:
            await c.get('http://localhost/status')
            break
      await asyncio.sleep(0.05)
    async with httpx.AsyncClient(
      transport=httpx.AsyncHTTPTransport(uds=sock_path), base_url='http://localhost'
    ) as c:
      r = await c.get('/node/tokens', headers=OWNER_HEADERS)
      assert r.status_code == 200, r.text
    async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}') as c:
      r = await c.get('/node/tokens', headers=OWNER_HEADERS)
      assert r.status_code == 401
      assert (await c.get('/status')).status_code == 200
    assert stat.S_IMODE(os.stat(sock_path).st_mode) == 0o600
    assert started == ['lifespan']
  finally:
    if not task.done():  # serve's own handler is installed: stop it like systemd does
      os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, 10)
  assert not os.path.exists(sock_path)


def test_tn_node_serve_both_and_stop(tmp_path, rundir):
  """``tn-node serve`` as systemd runs it: config with ``door_socket``, SIGTERM, exit 0.
  Its own Tailscale IPs come from (a fake) tailscaled: owner headers from one of them are
  refused even on the socket."""
  port = _free_port()
  sock_path = rundir / 'door.sock'
  ts = FakeTailscaled(str(tmp_path / 'ts.sock'))
  ts.dns = 'n.example.ts.net'
  cfg = tmp_path / 'node.toml'
  cfg.write_text(
    f'port = {port}\nowner_login = "{OWNER_LOGIN}"\ndoor_socket = "{sock_path}"\n'
    f'tokens_path = "{tmp_path / "tokens.json"}"\nengine_url = "http://127.0.0.1:9"\n'
    f'ctl_requests = "{tmp_path / "req"}"\nctl_state = "{tmp_path / "ctl"}"\n'
    f'tailscale_socket = "{ts.path}"\n'
  )
  proc = subprocess.Popen(
    [str(Path(sys.executable).parent / 'tn-node'), 'serve', '--config', str(cfg)],
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
  )
  try:
    deadline = time.monotonic() + 20
    while not sock_path.exists():
      assert proc.poll() is None, proc.stdout.read().decode()  # pyright: ignore[reportOptionalMemberAccess]
      assert time.monotonic() < deadline
      time.sleep(0.1)
    with httpx.Client(transport=httpx.HTTPTransport(uds=str(sock_path))) as c:
      r = c.get('http://localhost/node/tokens', headers=OWNER_HEADERS)
      assert r.status_code == 200, r.text
      for own in ts.ips:
        h = {**OWNER_HEADERS, 'x-forwarded-for': own}
        assert c.get('http://localhost/node/tokens', headers=h).status_code == 401
    r = httpx.get(f'http://127.0.0.1:{port}/node/tokens', headers=OWNER_HEADERS)
    assert r.status_code == 401
  finally:
    proc.send_signal(signal.SIGTERM)
    out = proc.communicate(timeout=15)[0].decode()
    ts.close()
  assert proc.returncode == 0, out
  assert 'door socket' in out
  assert not sock_path.exists()


# --- a program on the node dialling its own Tailscale IP ----------------------------------
# tailscaled also serves on the node's own Tailscale IPs for local programs and gives such a
# connection the identity of the user who logged the machine in: the owner. Its
# X-Forwarded-For (set by tailscaled, never the client's) is then one of the node's own IPs.

FROM_SELF = {
  'own IPv4': {'x-forwarded-for': '100.64.0.1'},
  'own IPv6': {'x-forwarded-for': 'fd7a:115c:a1e0::1'},
  'own IPv6, other spelling': {'x-forwarded-for': 'FD7A:115C:A1E0:0:0:0:0:1'},
  'own IPv4, v4-mapped': {'x-forwarded-for': '::ffff:100.64.0.1'},
  'own IPv4, NAT64': {'x-forwarded-for': '64:ff9b::6440:1'},
  'own IPv4, v4-compatible': {'x-forwarded-for': '::100.64.0.1'},
  'own IPv4, 6to4': {'x-forwarded-for': '2002:6440:1::1'},
  'own IPv4, Teredo': {'x-forwarded-for': '2001:0:4136:e378:8000:63bf:9bbf:fffe'},
  'own IPv6, zone ID': {'x-forwarded-for': 'fd7a:115c:a1e0::1%lo'},
  'own IPv6, encoded zone ID': {'x-forwarded-for': 'fd7a:115c:a1e0::1%25lo'},
  'peer IPv6, zone ID': {'x-forwarded-for': 'fd7a:115c:a1e0::2%eth0'},
  'loopback, NAT64': {'x-forwarded-for': '64:ff9b::7f00:1'},
  'no X-Forwarded-For': {'x-forwarded-for': None},
  'loopback': {'x-forwarded-for': '127.0.0.1'},
  'two values': {'x-forwarded-for': f'{PEER_IP}, 100.64.0.1'},
  'not an address': {'x-forwarded-for': 'localhost'},
}


def _with(base: dict, extra: dict) -> list[tuple[str, str]]:
  h = {**base, **extra}
  return [(k, v) for k, v in h.items() if v is not None]


@pytest.mark.parametrize('extra', list(FROM_SELF.values()), ids=list(FROM_SELF))
@pytest.mark.parametrize('method,path', ROUTES)
def test_owner_headers_from_the_node_itself_are_refused(parts, extra, method, path):
  app, engine = parts
  with TestClient(Listener(app, DOOR_SOCKET)) as c:
    r = c.request(method, path, headers=_with(OWNER_HEADERS, extra))
  assert r.status_code == 401, r.text
  assert [s for s in engine.seen if s['path'] != '/api/health'] == []


@pytest.mark.parametrize(
  'peer',
  ['fd7a:115c:a1e0::2', 'FD7A:115C:A1E0:0:0:0:0:2', '::ffff:100.64.0.2', '100.100.1.7'],
)
def test_owner_from_another_device_in_any_spelling_is_the_owner(parts, peer):
  app, _ = parts
  h = _with(OWNER_HEADERS, {'x-forwarded-for': peer})
  with TestClient(Listener(app, DOOR_SOCKET)) as c:
    assert c.get('/node/tokens', headers=h).status_code == 200


def test_two_forwarded_for_headers_are_refused(parts):
  app, _ = parts
  h = [*_with(OWNER_HEADERS, {'x-forwarded-for': None})]
  h += [('x-forwarded-for', PEER_IP), ('x-forwarded-for', PEER_IP)]
  with TestClient(Listener(app, DOOR_SOCKET)) as c:
    assert c.get('/node/tokens', headers=h).status_code == 401
    assert c.get('/node/tokens', headers=OWNER_HEADERS).status_code == 200


@pytest.mark.parametrize('own', [None, frozenset()])
def test_unknown_own_addresses_mean_no_owner(store, own):
  async def unknown():
    return own

  app = create_app(
    Config(owner_login=OWNER_LOGIN, tailscale_socket='/x'),
    tokens=store,
    self_addresses=unknown,
  )
  with TestClient(Listener(app, DOOR_SOCKET)) as c:
    assert c.get('/node/tokens', headers=OWNER_HEADERS).status_code == 401
    _, tok = store.create('r', ['read'])
    h = {'authorization': f'Bearer {tok}'}
    assert c.get('/engine/api/health', headers=h).status_code != 401


async def test_door_without_self_addresses_has_no_owner(store):
  async def inner(scope, receive, send):
    await JSONResponse({})(scope, receive, send)

  for own, code in ((None, 401), (self_ips, 200)):
    door = Door(inner, (ALLOWED,), store, OWNER_LOGIN, self_addresses=own)
    t = httpx.ASGITransport(app=Listener(door, DOOR_SOCKET))
    async with httpx.AsyncClient(transport=t, base_url='http://t') as c:
      assert (await c.get('/node/tokens', headers=OWNER_HEADERS)).status_code == code


def test_own_addresses_from_tailscaled(tmp_path, store, monkeypatch):
  """The default: the node's Tailscale IPs from tailscaled's LocalAPI, cached; tailscaled
  down or not logged in means no owner."""
  from tribulnation.node import app as app_mod

  monkeypatch.setattr(app_mod._TailnetSelf, 'TTL_MISS', 0.0)
  monkeypatch.setattr(app_mod._TailnetSelf, 'TTL_HIT', 1.0)
  ts = FakeTailscaled(str(tmp_path / 'ts.sock'))
  try:
    app = create_app(
      Config(owner_login=OWNER_LOGIN, tailscale_socket=ts.path), tokens=store
    )
    with TestClient(Listener(app, DOOR_SOCKET)) as c:
      # not logged in: no own IPs known, no owner
      assert c.get('/node/tokens', headers=OWNER_HEADERS).status_code == 401
      ts.dns = 'n.example.ts.net'
      assert c.get('/node/tokens', headers=OWNER_HEADERS).status_code == 200
      for own in ts.ips:
        h = {**OWNER_HEADERS, 'x-forwarded-for': own}
        assert c.get('/node/tokens', headers=h).status_code == 401
      asked = ts.asked
      for _ in range(5):
        assert c.get('/node/tokens', headers=OWNER_HEADERS).status_code == 200
      assert ts.asked == asked  # cached
  finally:
    ts.close()
  time.sleep(1.1)
  with TestClient(Listener(app, DOOR_SOCKET)) as c:  # tailscaled gone
    assert c.get('/node/tokens', headers=OWNER_HEADERS).status_code == 401


# --- stopping and failing to start ----------------------------------------------------------


async def test_second_signal_stops_without_waiting(rundir):
  """One SIGTERM waits for open requests; a second one stops at once (as uvicorn does)."""
  entered = asyncio.Event()

  async def hang(scope, receive, send):
    if scope['type'] == 'lifespan':
      while (await receive())['type'] != 'lifespan.shutdown':
        await send({'type': 'lifespan.startup.complete'})
      await send({'type': 'lifespan.shutdown.complete'})
      return
    entered.set()
    await asyncio.Event().wait()  # a request that never finishes

  port = _free_port()
  sock_path = str(rundir / 'door.sock')
  task = asyncio.create_task(
    serve(hang, host='127.0.0.1', port=port, door_socket=sock_path, log_config=None)
  )
  for _ in range(200):
    if os.path.exists(sock_path):
      break
    await asyncio.sleep(0.05)
  client = httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=sock_path))
  pending = asyncio.create_task(client.get('http://localhost/x', timeout=30))
  try:
    await asyncio.wait_for(entered.wait(), 5)
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.sleep(0.5)
    assert not task.done()  # still waiting for the open request
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, 5)
  finally:
    pending.cancel()
    with contextlib.suppress(BaseException):
      await pending
    await client.aclose()
  assert not os.path.exists(sock_path)


def test_port_taken_exits_cleanly(tmp_path, rundir):
  """uvicorn cannot bind: exit 3, the door socket removed, no stray traceback."""
  sock_path = rundir / 'door.sock'
  with socket.socket() as taken:
    taken.bind(('127.0.0.1', 0))
    taken.listen()
    port = taken.getsockname()[1]
    cfg = tmp_path / 'node.toml'
    cfg.write_text(
      f'port = {port}\ndoor_socket = "{sock_path}"\n'
      f'tokens_path = "{tmp_path / "tokens.json"}"\nengine_url = "http://127.0.0.1:9"\n'
      f'ctl_requests = "{tmp_path / "req"}"\nctl_state = "{tmp_path / "ctl"}"\n'
      'tailscale_socket = "/nonexistent"\n'
    )
    p = subprocess.run(
      [str(Path(sys.executable).parent / 'tn-node'), 'serve', '--config', str(cfg)],
      capture_output=True,
      text=True,
      timeout=30,
      check=False,
    )
  out = p.stdout + p.stderr
  assert p.returncode == 3, out
  assert 'address already in use' in out
  assert 'Traceback' not in out and 'never retrieved' not in out
  assert not sock_path.exists()
