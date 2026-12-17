"""The front door: prefixed routes, callers (owner Origin or token), scopes, the deny list,
and the token store (API and CLI)."""

import json
import logging
import os
import stat

import httpx
import pytest
from click.testing import CliRunner
from door_fakes import PEER_IP, serve_app
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_node import ALLOWED, OWNER_HEADERS, OWNER_LOGIN, FakeEngine, FakeUpstream

from tribulnation.node import tokens as tok_mod
from tribulnation.node.cli import app as cli
from tribulnation.node.config import Config, owner_login_from_status
from tribulnation.node.tokens import TokenError, TokenStore


class FakeCtl:
  """Stands in for tn-ctl: every request succeeds at once."""

  def __init__(self):
    self.calls: list[tuple[str, str | None, str | None]] = []

  def ensure_dir(self) -> None:
    pass

  async def call(self, op, *, timeout, venue=None, label=None, body=None):
    self.calls.append((op, venue, label))
    if op == 'generate':
      return 200, {
        'account': {
          'owner': '0x' + '11' * 20,
          'agent_address': '0x' + '22' * 20,
          'agent_name': 'x',
          'expires_at_ms': 1,
        }
      }
    return 200, {'ok': True}

  def manifest(self):
    return {'accounts': [], 'by_hand': [], 'connectors': None}


@pytest.fixture
def engine():
  return FakeEngine()


@pytest.fixture
def ctl():
  return FakeCtl()


@pytest.fixture
def store(tmp_path):
  return TokenStore(tmp_path / 'tokens.json')


@pytest.fixture
def client(engine, ctl, store, tmp_path):
  """No default headers: each test says who it is."""
  cfg = Config(
    engine_version='0.13.0',
    tailscale_socket='/nonexistent',
    tokens_path=str(store.path),
    owner_login=OWNER_LOGIN,
  )
  app = serve_app(
    cfg, transport=httpx.ASGITransport(app=engine.app), ctl=ctl, tokens=store
  )
  with TestClient(app) as c:
    yield c


@pytest.fixture
def toks(store):
  """One token per scope set, by name."""
  out = {}
  for name, scopes in {
    'read': ['read'],
    'trade': ['trade'],
    'accounts': ['accounts'],
    'all': ['read', 'trade', 'accounts'],
  }.items():
    _, out[name] = store.create(name, scopes)
  return out


def bearer(token: str) -> dict[str, str]:
  return {'authorization': f'Bearer {token}'}


OWNER = OWNER_HEADERS
STACK = {'kind': 'maker', 'params': {'x': 1}}
CRED = {'api_key': 'dummy-key-0123456789'}

# (method, path, json body): one of each kind of route, prefixed.
ENGINE_GET = ('GET', '/engine/api/tasks', None)
ENGINE_PUT = ('PUT', '/engine/api/stacks/s1', STACK)
ENGINE_POST = ('POST', '/engine/api/stacks/s1/pause?confirm=abc', None)
ENGINE_DELETE = ('DELETE', '/engine/api/stacks/s1', None)
NODE_STATUS = ('GET', '/node/status', None)
NODE_LIST = ('GET', '/node/accounts', None)
NODE_PUT = ('PUT', '/node/accounts/evedex/ev', CRED)
NODE_DELETE = ('DELETE', '/node/accounts/evedex/ev', None)
NODE_CRED_PUT = ('PUT', '/node/credentials/evedex/ev', CRED)
NODE_RESTART = ('POST', '/node/engine/restart', {})
TOKENS_GET = ('GET', '/node/tokens', None)
TOKENS_POST = ('POST', '/node/tokens', {'name': 'x', 'scopes': ['read']})

ROUTES = {
  'engine GET': ENGINE_GET,
  'engine PUT': ENGINE_PUT,
  'engine POST': ENGINE_POST,
  'engine DELETE': ENGINE_DELETE,
  'node status': NODE_STATUS,
  'node accounts GET': NODE_LIST,
  'node accounts PUT': NODE_PUT,
  'node accounts DELETE': NODE_DELETE,
  'node credentials PUT': NODE_CRED_PUT,
  'node restart': NODE_RESTART,
  'tokens GET': TOKENS_GET,
  'tokens POST': TOKENS_POST,
}

# Who may do what: True = passed (2xx), False = 403.
MATRIX = {
  'read': {
    'engine GET',
    'node status',
    'node accounts GET',
  },
  'trade': {
    'engine GET',
    'engine PUT',
    'engine POST',
    'engine DELETE',
    'node status',
  },
  'accounts': {
    'node status',
    'node accounts GET',
    'node accounts PUT',
    'node accounts DELETE',
    'node credentials PUT',
    'node restart',
  },
  'all': set(ROUTES) - {'tokens GET', 'tokens POST'},
  'owner': set(ROUTES),
}


def send(c: TestClient, route: tuple, headers: dict[str, str]):
  method, path, body = route
  return c.request(method, path, json=body, headers=headers)


@pytest.mark.parametrize('who', list(MATRIX))
@pytest.mark.parametrize('name', list(ROUTES))
def test_scope_matrix(client, toks, who, name):
  headers = OWNER if who == 'owner' else bearer(toks[who])
  r = send(client, ROUTES[name], headers)
  if name in MATRIX[who]:
    assert 200 <= r.status_code < 300, (who, name, r.status_code, r.text)
  else:
    assert r.status_code == 403, (who, name, r.status_code, r.text)
    body = r.json()
    assert set(body) == {'error', 'needs'} and body['needs']


def test_read_token_sends_no_writes(client, engine, toks):
  for method in ('PUT', 'POST', 'DELETE', 'PATCH'):
    for path in (
      '/engine/api/stacks/s1',
      '/api/stacks/s1',
      '/engine/api/stacks/pause-all',
      '/engine/api/task/maker/m1/restart',
      '/engine/api/whatever',
    ):
      r = client.request(method, path, json=STACK, headers=bearer(toks['read']))
      assert r.status_code == 403, (method, path)
  assert engine.seen == []


def test_token_plus_origin_gets_the_tokens_scopes(client, engine, toks):
  h = OWNER | bearer(toks['read'])
  assert client.get('/engine/api/tasks', headers=h).status_code == 200
  r = client.put('/engine/api/stacks/s1', json=STACK, headers=h)
  assert r.status_code == 403
  assert r.headers['access-control-allow-origin'] == ALLOWED
  assert client.get('/node/tokens', headers=h).status_code == 403


def test_trade_put_passes_unchanged(client, engine, toks):
  r = client.put(
    '/engine/api/stacks/s1?confirm=c0de', json=STACK, headers=bearer(toks['trade'])
  )
  assert r.status_code == 200
  seen = engine.seen[-1]
  assert seen['method'] == 'PUT' and seen['path'] == '/api/stacks/s1'
  assert json.loads(seen['body']) == STACK
  assert ('confirm', 'c0de') in seen['query']


DENIED = [
  ('POST', '/engine/api/processes', {'code': 'x'}),
  ('PUT', '/engine/api/stacks/s1', {'kind': 'maker', 'tasks': [{}]}),
  ('PUT', '/engine/api/stacks/s1', {'tasks': []}),
  ('GET', '/engine/api/debug/memory', None),
  ('GET', '/engine/api/sim/state', None),
  ('POST', '/engine/api/sim/reset', None),
  ('GET', '/engine/api/metrics', None),
  ('GET', '/engine/api/streams', None),
  ('GET', '/engine/index.html', None),
  ('DELETE', '/engine/api/task/maker/m1', None),
  ('DELETE', '/engine/api/task/maker/m1/logs', None),
  ('POST', '/engine/api/task/maker/m1', None),
  ('POST', '/engine/api/task/maker/m1/restart', {'params': {'size': 99}}),
  ('DELETE', '/engine/api/stacks/s1?release=true', None),
  ('DELETE', '/engine/api/stacks/s1?release=false', None),
  # and the same through the old aliases
  ('POST', '/api/processes', {}),
  ('GET', '/', None),
  ('GET', '/api/debug/memory', None),
]


@pytest.mark.parametrize('who', ['read', 'trade', 'accounts', 'all', 'owner'])
@pytest.mark.parametrize('route', DENIED, ids=lambda r: f'{r[0]} {r[1]}')
def test_deny_list_for_everyone(client, engine, toks, who, route):
  headers = OWNER if who == 'owner' else bearer(toks[who])
  r = send(client, route, headers)
  assert r.status_code == 403
  assert 'error' in r.json()
  assert engine.seen == []


@pytest.mark.parametrize(
  'path',
  [
    '/engine/api/stacks/..%2Fprocesses',
    '/engine/api/stacks/a%2fb',
    '/engine//api',
    '/node/accounts/%2e%2e',
    '/api/stacks/a%5Cb',
  ],
)
def test_path_normalisation(client, engine, toks, path):
  assert client.get(path, headers=bearer(toks['all'])).status_code == 400
  assert client.get(path, headers=OWNER).status_code == 400
  assert engine.seen == []


@pytest.mark.parametrize(
  'method,path,body',
  [
    ('POST', '/engine/api/processes%3F', b'{}'),
    ('POST', '/engine/api/processes%23x', b'{}'),
    ('PUT', '/engine/api/stacks/x%3Fa=1', b'{"kind":"k","tasks":[{}]}'),
    ('DELETE', '/engine/api/stacks/x%3Frelease=1', b''),
    ('GET', '/engine/api/debug%3F', b''),
    ('POST', '/engine/api/tasks%3F', b''),
    ('POST', '/api/processes%253F', b'{}'),
    ('GET', '/engine/api/stacks/a%20b', b''),
  ],
)
def test_encoded_query_or_fragment_in_path(client, engine, toks, method, path, body):
  """A decoded ? or # would cut the path when it is sent on and slip past the deny list."""
  for headers in (OWNER, bearer(toks['all'])):
    r = client.request(method, path, content=body, headers=headers)
    assert r.status_code == 400, (path, r.status_code)
  assert engine.seen == []


# --- 401 and its shape ------------------------------------------------------------------


@pytest.mark.parametrize(
  'route',
  [
    ENGINE_GET,
    ENGINE_PUT,
    NODE_STATUS,
    NODE_LIST,
    NODE_PUT,
    TOKENS_GET,
    TOKENS_POST,
    ('GET', '/api/tasks', None),
    ('POST', '/api/processes', {}),
    ('GET', '/', None),
  ],
  ids=lambda r: f'{r[0]} {r[1]}',
)
def test_no_token_no_origin_is_401(client, engine, ctl, route):
  r = send(client, route, {})
  assert r.status_code == 401
  assert r.headers['www-authenticate'].startswith('Bearer')
  assert set(r.json()) == {'error'}
  assert engine.seen == [] and ctl.calls == []


@pytest.mark.parametrize(
  'auth',
  [
    'Bearer nope',
    'Bearer tn_tok_000000000000_' + 'a' * 43,
    'Basic Zm9vOmJhcg==',
    'Bearer',
    '',
  ],
)
def test_bad_token_is_401(client, engine, toks, auth):
  r = client.get('/engine/api/tasks', headers={'authorization': auth})
  assert r.status_code == 401 and 'error' in r.json()
  r = client.get('/engine/api/tasks', headers=OWNER | {'authorization': auth})
  assert r.status_code == 401  # a bad token is not upgraded to the owner by the Origin
  assert engine.seen == []


def test_tampered_token_is_401(client, toks):
  t = toks['all']
  bad = t[:-1] + ('A' if t[-1] != 'A' else 'B')
  assert client.get('/node/status', headers=bearer(bad)).status_code == 401


def test_foreign_origin_still_403(client, toks):
  r = client.get(
    '/engine/api/tasks',
    headers={'origin': 'https://evil.example'} | bearer(toks['all']),
  )
  assert r.status_code == 403


def test_status_alias_is_public(client):
  r = client.get('/status')
  assert r.status_code == 200 and r.json()['engine']['healthy'] is True
  assert client.get('/node/status').status_code == 401


def test_preflight_allows_authorization(client):
  r = client.options(
    '/engine/api/stacks/s1',
    headers=OWNER
    | {
      'access-control-request-method': 'PUT',
      'access-control-request-headers': 'authorization, content-type',
    },
  )
  assert r.status_code == 204
  assert 'authorization' in r.headers['access-control-allow-headers']


# --- aliases --------------------------------------------------------------------------------


def test_aliases_still_work(client, engine, ctl, toks):
  assert client.get('/api/tasks', headers=OWNER).status_code == 200
  assert engine.seen[-1]['path'] == '/api/tasks'
  assert client.get('/api/tasks', headers=bearer(toks['read'])).status_code == 200
  assert (
    client.put('/api/stacks/s1', json=STACK, headers=bearer(toks['read'])).status_code
    == 403
  )
  assert (
    client.put('/api/stacks/s1', json=STACK, headers=bearer(toks['trade'])).status_code
    == 200
  )
  assert client.get('/api/node/accounts', headers=OWNER).status_code == 200
  assert (
    client.put('/api/node/accounts/evedex/ev', json=CRED, headers=OWNER).status_code
    == 200
  )
  assert (
    client.put(
      '/api/node/accounts/evedex/ev', json=CRED, headers=bearer(toks['trade'])
    ).status_code
    == 403
  )
  assert (
    client.post('/api/node/engine/restart', json={}, headers=OWNER).status_code == 200
  )
  assert [c[0] for c in ctl.calls] == ['put', 'restart']


def test_accounts_token_needs_no_origin_but_json(client, ctl, toks):
  h = bearer(toks['accounts'])
  r = client.put(
    '/node/credentials/evedex/ev',
    content=json.dumps(CRED),
    headers=h | {'content-type': 'text/plain'},
  )
  assert r.status_code == 415
  assert (
    client.put('/node/credentials/evedex/ev', json=CRED, headers=h).status_code == 200
  )
  assert ctl.calls == [('put', 'evedex', 'ev')]


def test_websocket_scopes(store, toks):
  urls: list[str] = []

  async def connect(url):
    urls.append(url)
    return FakeUpstream()

  app = serve_app(
    Config(tailscale_socket='/x', owner_login=OWNER_LOGIN),
    ws_connect=connect,
    tokens=store,
  )
  with TestClient(app) as c:
    for path in ('/engine/api/ws', '/api/ws'):
      for headers in (bearer(toks['read']), OWNER):
        with c.websocket_connect(path + '?streams=a', headers=headers) as ws:
          assert ws.receive_text() == '{"t": "snapshot"}'
          ws.send_text('ping')
          assert ws.receive_text() == 'pong'
          with pytest.raises(WebSocketDisconnect):  # the fake engine goes away
            ws.receive_text()
    for headers in ({}, bearer(toks['accounts']), bearer('tn_tok_bad')):
      with (
        pytest.raises(WebSocketDisconnect),
        c.websocket_connect('/engine/api/ws', headers=headers),
      ):
        pass
  assert len(urls) == 4
  assert urls[0] == 'ws://127.0.0.1:312/api/ws?streams=a&actor=tn-node'


# --- tokens: API ----------------------------------------------------------------------------


def test_token_lifecycle_over_http(client, engine, store, caplog):
  caplog.set_level(logging.DEBUG)
  r = client.post(
    '/node/tokens',
    json={'name': 'claude', 'scopes': ['read', 'trade'], 'expires_days': 30},
    headers=OWNER,
  )
  assert r.status_code == 201
  made = r.json()
  token = made['token']
  assert token.startswith('tn_tok_') and made['scopes'] == ['read', 'trade']
  assert made['expires'] is not None and made['last_used'] is None
  assert r.headers['cache-control'] == 'no-store'

  listed = client.get('/node/tokens', headers=OWNER).json()['tokens']
  assert [t['name'] for t in listed] == ['claude']
  assert set(listed[0]) == {'id', 'name', 'scopes', 'created', 'last_used', 'expires'}
  assert token not in json.dumps(listed)

  assert (
    client.put('/engine/api/stacks/s1', json=STACK, headers=bearer(token)).status_code
    == 200
  )
  listed = client.get('/node/tokens', headers=OWNER).json()['tokens']
  assert listed[0]['last_used'] is not None

  # tokens cannot mint, list or revoke tokens
  for route in (
    TOKENS_GET,
    TOKENS_POST,
    ('DELETE', f'/node/tokens/{made["id"]}', None),
  ):
    assert send(client, route, bearer(token)).status_code == 403

  assert client.delete(f'/node/tokens/{made["id"]}', headers=OWNER).status_code == 200
  assert client.delete(f'/node/tokens/{made["id"]}', headers=OWNER).status_code == 404
  assert client.get('/engine/api/tasks', headers=bearer(token)).status_code == 401
  assert token not in caplog.text
  assert token.split('_')[-1] not in caplog.text


@pytest.mark.parametrize(
  'body,status',
  [
    ({'name': '', 'scopes': ['read']}, 400),
    ({'name': 'a', 'scopes': []}, 400),
    ({'name': 'a', 'scopes': ['admin']}, 400),
    ({'name': 'a', 'scopes': ['owner']}, 400),
    ({'name': 'a', 'scopes': ['read'], 'expires_days': 0}, 400),
    ({'name': 'a', 'scopes': ['read'], 'expires_days': True}, 400),
    ({'name': 'a', 'scopes': ['read'], 'token': 'mine'}, 400),
    ({'name': 'a\nb', 'scopes': ['read']}, 400),
  ],
)
def test_token_create_validation(client, body, status):
  assert client.post('/node/tokens', json=body, headers=OWNER).status_code == status


def test_token_create_needs_json_and_unique_name(client):
  r = client.post(
    '/node/tokens',
    content='{"name":"a","scopes":["read"]}',
    headers=OWNER | {'content-type': 'text/plain'},
  )
  assert r.status_code == 415
  assert (
    client.post(
      '/node/tokens', json={'name': 'a', 'scopes': ['read']}, headers=OWNER
    ).status_code
    == 201
  )
  assert (
    client.post(
      '/node/tokens', json={'name': 'a', 'scopes': ['read']}, headers=OWNER
    ).status_code
    == 409
  )


# --- tokens: store ----------------------------------------------------------------------------


def test_hashed_at_rest_and_0600(store):
  _, token = store.create('t', ['read'])
  raw = store.path.read_text()
  assert token not in raw and token.split('_')[-1] not in raw
  assert tok_mod._hash(token) in raw
  assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
  assert not [p for p in store.path.parent.iterdir() if p.name.endswith('.tmp')]


def test_expiry(store):
  _, token = store.create('t', ['read'], 30, now=1_000_000)
  assert store.verify(token, now=1_000_000 + 29 * 86400) is not None
  assert store.verify(token, now=1_000_000 + 30 * 86400) is None
  _, forever = store.create('f', ['read'], now=1_000_000)
  assert store.verify(forever, now=1_000_000 + 10 * 365 * 86400) is not None


def test_last_used_throttled(store):
  _, token = store.create('t', ['read'], now=1000)
  store.verify(token, now=2000)
  first = store.path.stat().st_mtime_ns
  disk = json.loads(store.path.read_text())['tokens'][0]['last_used']
  assert disk == 2000
  store.verify(token, now=2030)  # within a minute: not written
  assert store.path.stat().st_mtime_ns == first
  assert json.loads(store.path.read_text())['tokens'][0]['last_used'] == 2000
  assert store.list()[0].last_used == 2030  # but shown
  store.verify(token, now=2061)
  assert json.loads(store.path.read_text())['tokens'][0]['last_used'] == 2061


def test_other_process_sees_changes(store):
  """The CLI writes the same file; the server's store picks it up (revoke is immediate)."""
  other = TokenStore(store.path)
  rec, token = other.create('t', ['read'])
  assert store.verify(token) is not None
  other.revoke(rec.id)
  assert store.verify(token) is None


def test_store_errors(store):
  with pytest.raises(TokenError):
    store.create('t', 'read,bogus')
  store.create('t', 'read, trade')
  assert store.list()[0].scopes == ('read', 'trade')


# --- tokens: CLI ------------------------------------------------------------------------------


def test_cli_lifecycle(tmp_path, monkeypatch):
  cfg = tmp_path / 'node.toml'
  cfg.write_text(f'tokens_path = "{tmp_path / "tokens.json"}"\n')
  run = CliRunner()
  r = run.invoke(
    cli,
    [
      'token',
      'create',
      '--name',
      'agent',
      '--scope',
      'read,trade',
      '--config',
      str(cfg),
    ],
  )
  assert r.exit_code == 0, r.output
  token = r.stdout.strip().splitlines()[-1]
  assert token.startswith('tn_tok_')
  store = TokenStore(tmp_path / 'tokens.json')
  verified = store.verify(token)
  assert verified is not None and verified.scopes == ('read', 'trade')

  r = run.invoke(cli, ['token', 'list', '--config', str(cfg)])
  assert r.exit_code == 0 and 'agent' in r.output and 'read,trade' in r.output
  assert token not in r.output
  r = run.invoke(cli, ['token', 'list', '--json', '--config', str(cfg)])
  assert json.loads(r.output)['tokens'][0]['name'] == 'agent'

  r = run.invoke(
    cli, ['token', 'create', '--name', 'x', '--scope', 'root', '--config', str(cfg)]
  )
  assert r.exit_code == 1 and 'unknown scope' in r.output

  r = run.invoke(cli, ['token', 'revoke', 'agent', '--config', str(cfg)])
  assert r.exit_code == 0, r.output
  assert store.verify(token) is None
  r = run.invoke(cli, ['token', 'revoke', 'agent', '--config', str(cfg)])
  assert r.exit_code == 1


# --- the owner: allowed Origin + the owner's Tailscale login ---------------------------------

P = {'x-forwarded-for': PEER_IP}
"""From a tailnet device (tailscaled sets it); the cases below differ only in what they name."""
NOT_OWNER = {
  'origin only (spoofed from a tagged device, or not via serve)': {
    'origin': ALLOWED,
    **P,
  },
  'another login': {
    'origin': ALLOWED,
    'tailscale-user-login': 'mallory@example.com',
    **P,
  },
  'empty login': {'origin': ALLOWED, 'tailscale-user-login': '', **P},
  'login, no origin': {'tailscale-user-login': OWNER_LOGIN, **P},
  'login as a prefix': {
    'origin': ALLOWED,
    'tailscale-user-login': OWNER_LOGIN + '.evil',
    **P,
  },
  'name instead of login': {'origin': ALLOWED, 'tailscale-user-name': OWNER_LOGIN, **P},
}


@pytest.mark.parametrize('headers', list(NOT_OWNER.values()), ids=list(NOT_OWNER))
@pytest.mark.parametrize(
  'route',
  [ENGINE_GET, ENGINE_PUT, NODE_PUT, TOKENS_GET, TOKENS_POST],
  ids=lambda r: r[1],
)
def test_not_the_owner_is_401(client, engine, ctl, store, headers, route):
  r = send(client, route, headers)
  assert r.status_code == 401, r.text
  assert engine.seen == [] and ctl.calls == [] and store.list() == []


def test_owner_login_is_case_insensitive_and_rfc2047(client):
  for login in (
    OWNER_LOGIN.upper(),
    f' {OWNER_LOGIN} ',
    '=?utf-8?q?owner=40example.com?=',
  ):
    r = client.get(
      '/node/tokens', headers={'origin': ALLOWED, 'tailscale-user-login': login, **P}
    )
    assert r.status_code == 200, login


def test_spoofed_origin_cannot_mint(client, store):
  """The verifier's attack: a tailnet peer with an allowed Origin and no token."""
  r = client.post(
    '/node/tokens', json={'name': 'x', 'scopes': ['read']}, headers={'origin': ALLOWED}
  )
  assert r.status_code == 401
  assert 'owner' in r.json()['error']
  assert store.list() == []


def test_public_status_without_owner_keeps_cors(client):
  r = client.get('/node/status', headers={'origin': ALLOWED})
  assert r.status_code == 401
  r = client.get('/status', headers={'origin': ALLOWED})
  assert r.status_code == 200 and r.headers['access-control-allow-origin'] == ALLOWED


def test_no_owner_login_means_tokens_only(engine, store, toks):
  cfg = Config(tailscale_socket='/x', tokens_path=str(store.path))
  app = serve_app(cfg, transport=httpx.ASGITransport(app=engine.app), tokens=store)
  with TestClient(app) as c:
    assert c.get('/engine/api/tasks', headers=OWNER).status_code == 401
    assert c.get('/engine/api/tasks', headers=bearer(toks['read'])).status_code == 200


def test_websocket_needs_the_owner_login(store):
  async def connect(url):
    raise AssertionError('must not connect')

  app = serve_app(
    Config(tailscale_socket='/x', owner_login=OWNER_LOGIN),
    ws_connect=connect,
    tokens=store,
  )
  with TestClient(app) as c:
    for headers in ({'origin': ALLOWED}, NOT_OWNER['another login']):
      with (
        pytest.raises(WebSocketDisconnect),
        c.websocket_connect('/engine/api/ws', headers=headers),
      ):
        pass


@pytest.mark.parametrize(
  'host', ['0.0.0.0', '192.0.2.1', '::', 'tn-node', '192.168.1.2']
)
def test_refuses_a_non_loopback_address(host):
  with pytest.raises(ValueError, match='loopback'):
    serve_app(Config(host=host, tailscale_socket='/x'))


@pytest.mark.parametrize(
  'host', ['127.0.0.1', '127.0.0.2', '::1', '[::1]', 'localhost']
)
def test_loopback_addresses_are_fine(host):
  serve_app(Config(host=host, tailscale_socket='/x'))


def test_serve_refuses_a_non_loopback_config(tmp_path):
  p = tmp_path / 'node.toml'
  p.write_text('host = "0.0.0.0"\n')
  r = CliRunner().invoke(cli, ['serve', '--config', str(p)])
  assert r.exit_code == 1 and 'loopback' in r.output


def test_config_owner_login(tmp_path):
  p = tmp_path / 'node.toml'
  p.write_text('owner_login = " you@example.com "\n')
  assert Config.load(p).owner_login == 'you@example.com'
  p.write_text('owner_login = ""\n')
  assert Config.load(p).owner_login is None
  assert Config().owner_login is None


STATUS_USER = {
  'Self': {'UserID': 123, 'Tags': None},
  'User': {'123': {'ID': 123, 'LoginName': 'you@example.com'}},
}


@pytest.mark.parametrize(
  ('status', 'want'),
  [
    (STATUS_USER, 'you@example.com'),
    ({**STATUS_USER, 'Self': {'UserID': 123, 'Tags': ['tag:node']}}, None),
    ({**STATUS_USER, 'Self': {'UserID': 9}}, None),
    ({}, None),
  ],
  ids=['user device', 'tagged', 'unknown user', 'empty'],
)
def test_owner_login_from_status(status, want):
  assert owner_login_from_status(status) == want
