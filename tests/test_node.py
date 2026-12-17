import asyncio
import json

import httpx
import pytest
from door_fakes import PEER_IP, serve_app
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tribulnation.node.config import Config

ALLOWED = 'https://app.tribulnation.com'
OWNER_LOGIN = 'owner@example.com'
OWNER_HEADERS = {
  'origin': ALLOWED,
  'tailscale-user-login': OWNER_LOGIN,
  'x-forwarded-for': PEER_IP,
}
"""The owner's browser through `tailscale serve`: an allowed Origin and the owner's login."""


class FakeEngine:
  """Answers everything with 200 and records what reached it."""

  def __init__(self):
    self.seen: list[dict] = []

    async def any_route(request: Request):
      body = await request.body()
      self.seen.append(
        {
          'method': request.method,
          'path': request.url.path,
          'query': list(request.query_params.multi_items()),
          'body': body,
        }
      )
      if request.url.path == '/api/health':
        return JSONResponse({'status': 'ok', 'processes': [], 'tasks': 0})
      return JSONResponse({'ok': True})

    self.app = Starlette(
      routes=[
        Route('/{p:path}', any_route, methods=['GET', 'PUT', 'POST', 'DELETE', 'PATCH'])
      ]
    )


@pytest.fixture
def engine():
  return FakeEngine()


@pytest.fixture
def client(engine, tmp_path):
  """The owner: Terminal in the browser (an allowed Origin and the owner's Tailscale
  login on every request)."""
  cfg = Config(
    owner_login=OWNER_LOGIN,
    engine_version='0.13.0',
    tailscale_socket='/nonexistent',
    tokens_path=str(tmp_path / 'tokens.json'),
  )
  app = serve_app(cfg, transport=httpx.ASGITransport(app=engine.app))
  with TestClient(app, headers=OWNER_HEADERS) as c:
    yield c


def test_status(client):
  r = client.get('/status')
  assert r.status_code == 200
  data = r.json()
  assert data['engine'] == {
    'version': '0.13.0',
    'healthy': True,
    'health': {'status': 'ok', 'processes': [], 'tasks': 0},
  }
  assert data['tailscale'] == {'dns_name': None}


def test_status_engine_down():
  app = serve_app(Config(engine_url='http://127.0.0.1:9', tailscale_socket='/x'))
  with TestClient(app) as c:
    data = c.get('/status').json()
  assert data['engine']['healthy'] is False


class FakeTailscaled:
  """A tailscaled LocalAPI on a Unix socket that answers /localapi/v0/status."""

  def __init__(self, path: str):
    import http.server
    import socketserver
    import threading

    self.path = path
    self.dns: str | None = None
    self.ips: list[str] = ['100.64.0.1', 'fd7a:115c:a1e0::1']
    self.asked = 0
    fake = self

    class Handler(http.server.BaseHTTPRequestHandler):
      def address_string(self) -> str:
        return 'uds'

      def log_message(self, format: str, *args: object) -> None:
        pass

      def do_GET(self) -> None:
        fake.asked += 1
        if fake.dns is None:  # not logged in yet: no Self.DNSName, no Tailscale IPs
          body = json.dumps({'BackendState': 'NeedsLogin', 'Self': {'DNSName': ''}})
        else:
          body = json.dumps(
            {
              'BackendState': 'Running',
              'Self': {'DNSName': fake.dns + '.', 'TailscaleIPs': fake.ips},
            }
          )
        self.send_response(200)
        self.send_header('content-type', 'application/json')
        self.send_header('content-length', str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
      daemon_threads = True

    self.server = Server(path, Handler)
    threading.Thread(target=self.server.serve_forever, daemon=True).start()

  def close(self) -> None:
    self.server.shutdown()
    self.server.server_close()


@pytest.fixture
def tailscaled(tmp_path):
  t = FakeTailscaled(str(tmp_path / 'ts.sock'))
  yield t
  t.close()


def test_status_dns_name_from_tailscaled(tailscaled):
  tailscaled.dns = 'tn-node.example.ts.net'
  app = serve_app(
    Config(engine_url='http://127.0.0.1:9', tailscale_socket=tailscaled.path)
  )
  with TestClient(app) as c:
    assert c.get('/status').json()['tailscale'] == {
      'dns_name': 'tn-node.example.ts.net'
    }


def test_status_dns_name_not_stuck_on_a_miss(tailscaled, monkeypatch):
  """The install asks /status before the machine joins the tailnet: that miss must not stick."""
  from tribulnation.node import app as app_mod

  monkeypatch.setattr(app_mod._TailscaleName, 'TTL_MISS', 0.0)
  app = serve_app(
    Config(engine_url='http://127.0.0.1:9', tailscale_socket=tailscaled.path)
  )
  with TestClient(app) as c:
    assert c.get('/status').json()['tailscale'] == {'dns_name': None}
    tailscaled.dns = 'tn-node-1.example.ts.net'
    assert c.get('/status').json()['tailscale'] == {
      'dns_name': 'tn-node-1.example.ts.net'
    }


def test_status_dns_name_fallback_from_config(tailscaled):
  """No answer from tailscaled: the name install.sh wrote into node.toml."""
  cfg = Config(
    engine_url='http://127.0.0.1:9',
    tailscale_socket='/nonexistent',
    tailscale_dns_name='tn-node.example.ts.net.',
  )
  with TestClient(serve_app(cfg)) as c:
    assert c.get('/status').json()['tailscale'] == {
      'dns_name': 'tn-node.example.ts.net'
    }
  # tailscaled wins when it answers (the machine may have been renamed since).
  tailscaled.dns = 'renamed.example.ts.net'
  cfg = Config(
    engine_url='http://127.0.0.1:9',
    tailscale_socket=tailscaled.path,
    tailscale_dns_name='tn-node.example.ts.net',
  )
  with TestClient(serve_app(cfg)) as c:
    assert c.get('/status').json()['tailscale'] == {
      'dns_name': 'renamed.example.ts.net'
    }


def test_config_tailscale_dns_name(tmp_path):
  p = tmp_path / 'node.toml'
  p.write_text('tailscale_dns_name = "tn-node.example.ts.net"\n')
  assert Config.load(p).tailscale_dns_name == 'tn-node.example.ts.net'


@pytest.mark.parametrize(
  'path',
  [
    '/api/health',
    '/api/tasks',
    '/api/tasks/history',
    '/api/task/maker/m1',
    '/api/task/maker/m1/logs',
    '/api/stacks',
    '/api/stacks/s1',
    '/api/stack-kinds',
    '/api/processes',
    '/api/markets',
  ],
)
def test_allowed_gets(client, engine, path):
  assert client.get(path).status_code == 200
  assert engine.seen[-1]['path'] == path


@pytest.mark.parametrize(
  'method,path',
  [
    ('POST', '/api/processes'),
    ('GET', '/api/debug/memory'),
    ('GET', '/api/sim/state'),
    ('POST', '/api/sim/reset'),
    ('DELETE', '/api/task/maker/m1'),
    ('DELETE', '/api/task/maker/m1/logs'),
    ('POST', '/api/task/maker/m1'),
    ('GET', '/api/metrics'),
    ('GET', '/api/streams'),
    ('GET', '/'),
    ('GET', '/index.html'),
    ('GET', '/engine/index.html'),
    ('PUT', '/api/processes/x'),
    ('DELETE', '/api/tasks'),
    ('POST', '/api/tasks/purge'),
  ],
)
def test_refused(client, engine, method, path):
  """The deny list, for the owner (tokens: see test_door.py)."""
  r = client.request(method, path)
  assert r.status_code == 403
  assert engine.seen == []


@pytest.mark.parametrize(
  'method,path',
  [
    ('GET', '/api/stacks/s1/audit'),
    ('GET', '/api/markets/acc'),
    ('PATCH', '/api/stacks/s1'),
    ('HEAD', '/api/health'),
  ],
)
def test_passed_unchanged_now(client, engine, method, path):
  """Not in the deny list: passed on as it is (refused by the old allowlist)."""
  assert client.request(method, path).status_code == 200
  assert engine.seen[-1]['path'] == path


def test_put_stack_needs_kind(client, engine):
  ok = client.put('/api/stacks/s1', json={'kind': 'maker', 'params': {'x': 1}})
  assert ok.status_code == 200
  assert json.loads(engine.seen[-1]['body']) == {'kind': 'maker', 'params': {'x': 1}}
  for body in (
    {'tasks': []},
    {'kind': 'maker', 'params': {}, 'tasks': [{}]},
    {},
    {'kind': ''},
  ):
    assert client.put('/api/stacks/s1', json=body).status_code == 403
  assert client.put('/api/stacks/s1', content=b'nope').status_code == 400
  assert client.put('/api/stacks/s1', json=[1]).status_code == 400
  assert len(engine.seen) == 1


def test_put_too_large(client, engine):
  r = client.put('/api/stacks/s1', content=b'{"kind": "' + b'a' * 1_100_000 + b'"}')
  assert r.status_code == 413
  assert engine.seen == []


def test_restart_body(client, engine):
  assert client.post('/api/task/maker/m1/restart').status_code == 200
  assert client.post('/api/task/maker/m1/restart', json={}).status_code == 200
  assert engine.seen[-1]['body'] == b''
  r = client.post('/api/task/maker/m1/restart', json={'params': {'size': 99}})
  assert r.status_code == 403
  assert len(engine.seen) == 2


def test_stack_actions(client, engine):
  for path in (
    '/api/stacks/s1/pause',
    '/api/stacks/s1/resume',
    '/api/stacks/pause-all',
    '/api/stacks/resume-all',
  ):
    assert client.post(path, params={'confirm': 'abc'}).status_code == 200
    assert ('confirm', 'abc') in engine.seen[-1]['query']
  assert client.delete('/api/stacks/s1').status_code == 200
  assert client.delete('/api/stacks/s1', params={'release': 'true'}).status_code == 403
  assert client.delete('/api/stacks/s1', params={'release': 'false'}).status_code == 403


def test_actor_is_replaced(client, engine):
  client.post('/api/stacks/s1/pause', params=[('actor', 'mallory'), ('actor', 'x')])
  query = engine.seen[-1]['query']
  assert [v for k, v in query if k == 'actor'] == ['tn-node']


@pytest.mark.parametrize(
  'path',
  [
    '/api/stacks/..%2Fprocesses',
    '/api/stacks/a%2fb',
    '/api/stacks/%2e%2e',
    '/api/task/a%5Cb/c',
    '/api/stacks/a%00',
    '/api//stacks',
  ],
)
def test_path_normalisation(client, engine, path):
  r = client.get(path)
  assert r.status_code in (400, 403)
  assert engine.seen == []


async def test_dot_segments_refused(engine):
  # httpx would normalise '..' itself, so send the raw ASGI request.
  from tribulnation.node.rules import Refused, check_path

  for raw in ('/api/stacks/../processes', '/api/./health', '/api/stacks/x/..'):
    with pytest.raises(Refused):
      check_path(raw, raw)


def test_origin(client, engine):
  assert client.get('/api/health', headers={'origin': ALLOWED}).status_code == 200
  r = client.get('/api/health', headers={'origin': 'https://evil.example'})
  assert r.status_code == 403
  assert client.get('/status', headers={'origin': 'null'}).status_code == 403
  assert len(engine.seen) == 1


def test_cors_headers_and_preflight(client):
  r = client.get('/status', headers={'origin': ALLOWED})
  assert r.headers['access-control-allow-origin'] == ALLOWED
  pre = client.options(
    '/api/stacks/s1',
    headers={
      'origin': ALLOWED,
      'access-control-request-method': 'PUT',
      'access-control-request-private-network': 'true',
    },
  )
  assert pre.status_code == 204
  assert 'PUT' in pre.headers['access-control-allow-methods']
  assert pre.headers['access-control-allow-private-network'] == 'true'
  bad = client.options(
    '/api/stacks/s1',
    headers={
      'origin': 'https://evil.example',
      'access-control-request-method': 'PUT',
    },
  )
  assert bad.status_code == 403
  assert 'access-control-allow-origin' not in bad.headers


class FakeUpstream:
  def __init__(self):
    self.sent: list[str] = []
    self.queue: asyncio.Queue = asyncio.Queue()
    self.queue.put_nowait('{"t": "snapshot"}')

  async def send(self, msg):
    self.sent.append(msg)
    self.queue.put_nowait('pong')
    self.queue.put_nowait(None)  # then the engine goes away

  async def recv(self):
    msg = await self.queue.get()
    if msg is None:
      raise ConnectionError('engine closed')
    return msg

  async def close(self):
    pass


def test_websocket_forwarded():
  upstream = FakeUpstream()
  urls: list[str] = []

  async def connect(url):
    urls.append(url)
    return upstream

  app = serve_app(
    Config(tailscale_socket='/x', owner_login=OWNER_LOGIN), ws_connect=connect
  )
  with (
    TestClient(app) as c,
    c.websocket_connect('/api/ws?streams=a&actor=bob', headers=OWNER_HEADERS) as ws,
  ):
    assert ws.receive_text() == '{"t": "snapshot"}'
    ws.send_text('ping')
    assert ws.receive_text() == 'pong'
    with pytest.raises(WebSocketDisconnect):
      ws.receive_text()
  assert upstream.sent == ['ping']
  assert urls == ['ws://127.0.0.1:312/api/ws?streams=a&actor=tn-node']


def test_websocket_foreign_origin():
  async def connect(url):
    raise AssertionError('must not connect')

  app = serve_app(Config(tailscale_socket='/x'), ws_connect=connect)
  with (
    TestClient(app) as c,
    pytest.raises(WebSocketDisconnect),
    c.websocket_connect('/api/ws', headers={'origin': 'https://evil.example'}),
  ):
    pass


def test_config_load(tmp_path):
  p = tmp_path / 'node.toml'
  p.write_text('port = 9000\nallowed_origins = ["https://a.example/"]\nunknown = 1\n')
  cfg = Config.load(p)
  assert cfg.port == 9000
  assert cfg.allowed_origins == ('https://a.example',)


def test_default_origins_public_only():
  assert Config().allowed_origins == ('https://app.tribulnation.com',)
