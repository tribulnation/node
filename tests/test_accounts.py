"""Account management: validation, engine config rendering, the tn-ctl helper and the HTTP API.

Only dummy keys appear here (no real exchange keys): a fixed throwaway EVM key and an
all-``ab`` Lighter key.
"""

import json
import logging
import os
import stat
import threading
import time
import tomllib
from pathlib import Path

import httpx
import pytest
from door_fakes import PEER_IP, serve_app
from eth_account import Account
from eth_account.messages import encode_typed_data
from starlette.testclient import TestClient

from tribulnation.node import accounts as acc
from tribulnation.node.accounts import Invalid, Values
from tribulnation.node.accounts_api import CtlClient
from tribulnation.node.config import Config
from tribulnation.node.ctl import Ctl

ALLOWED = 'https://app.tribulnation.com'
OWNER_LOGIN = 'owner@example.com'
OWNER_HEADERS = {
  'origin': ALLOWED,
  'tailscale-user-login': OWNER_LOGIN,
  'x-forwarded-for': PEER_IP,
}
OWNER = '0x' + '11' * 20
AGENT_KEY = '0x' + '4c' * 32  # dummy
AGENT_ADDR = Account.from_key(AGENT_KEY).address
LIGHTER_KEY = 'ab' * 40  # dummy
EVEDEX_KEY = 'dummy-evedex-api-key-0123456789'
SECRETS = (AGENT_KEY, AGENT_KEY[2:], LIGHTER_KEY, EVEDEX_KEY)

BASE_TOML = """# user config
[daemon]
host = "127.0.0.1"
port = 3121

[accounts.mine]
venue = "hyperliquid"
public = true
"""
BASE_ENV = '# Secrets\nMY_VAR=1\n'
MY_VAR_LINE = 'MY_VAR=1'


def no_secret(text: str) -> None:
  for s in SECRETS:
    assert s not in text and s.upper() not in text


# --- pure helpers -----------------------------------------------------------------------


@pytest.mark.parametrize(
  'label', ['', 'A', '1abc', 'a_b', 'a' * 25, 'a b', 'a.b', '../x']
)
def test_bad_labels(label):
  with pytest.raises(Invalid):
    acc.check_label(label)


def test_env_names_are_unique_per_label():
  assert acc.env_name('hl-main', 'private_key') == 'TN_ACCT_HL_MAIN_PRIVATE_KEY'


def test_parse_generate():
  v = acc.VENUES['hyperliquid_testnet']
  g = acc.parse_generate(v, {'label': 'hl', 'owner': OWNER, 'valid_days': 30})
  assert g.valid_days == 30
  for body in (
    {'label': 'hl'},
    {'label': 'hl', 'owner': '0x12'},
    {'label': 'hl', 'owner': OWNER, 'valid_days': 0},
    {'label': 'hl', 'owner': OWNER, 'valid_days': True},
    {'label': 'hl', 'owner': OWNER, 'private_key': AGENT_KEY},
  ):
    with pytest.raises(Invalid):
      acc.parse_generate(v, body)
  with pytest.raises(Invalid):
    acc.parse_generate(acc.VENUES['lighter'], {'label': 'x', 'owner': OWNER})


def test_parse_put_lighter_keeps_secret_and_never_echoes():
  v = acc.VENUES['lighter_testnet']
  vals = acc.parse_put(
    v, {'account_index': 7, 'api_key_index': 4, 'api_private_key': LIGHTER_KEY}, None
  )
  assert vals.public == {'account_index': 7, 'api_key_index': 4}
  assert vals.secrets == {'api_private_key': '0x' + LIGHTER_KEY}
  again = acc.parse_put(v, {'account_index': 8, 'api_key_index': 4}, vals)
  assert again.secrets == vals.secrets
  with pytest.raises(Invalid):
    acc.parse_put(v, {'account_index': 8, 'api_key_index': 4}, None)
  with pytest.raises(Invalid) as e:
    acc.parse_put(
      v,
      {'account_index': 1, 'api_key_index': 4, 'api_private_key': 'zz' + LIGHTER_KEY},
      None,
    )
  no_secret(e.value.reason)
  with pytest.raises(Invalid):
    acc.parse_put(
      v, {'account_index': -1, 'api_key_index': 4, 'api_private_key': LIGHTER_KEY}, None
    )
  with pytest.raises(Invalid):
    acc.parse_put(acc.VENUES['hyperliquid'], {}, None)


def test_parse_put_evedex():
  v = acc.VENUES['evedex']
  vals = acc.parse_put(v, {'api_key': EVEDEX_KEY}, None)
  assert vals.secrets == {'api_key': EVEDEX_KEY}
  with pytest.raises(Invalid):
    acc.parse_put(v, {'api_key': "has'quote-0123456789"}, None)
  with pytest.raises(Invalid):
    acc.parse_put(v, {}, None)
  both = acc.parse_put(v, {'private_key': AGENT_KEY}, vals)
  assert set(both.secrets) == {'api_key', 'private_key'}


def test_compose_adds_and_removes_blocks():
  hl = (
    acc.VENUES['hyperliquid_testnet'],
    Values({'owner': OWNER}, {'private_key': AGENT_KEY}),
  )
  lt = (
    acc.VENUES['lighter_testnet'],
    Values(
      {'account_index': 7, 'api_key_index': 4}, {'api_private_key': '0x' + LIGHTER_KEY}
    ),
  )
  toml, env = acc.compose(BASE_TOML, BASE_ENV, {'hl': hl, 'lt': lt})
  assert toml.startswith(BASE_TOML.rstrip('\n'))
  data = tomllib.loads(toml)
  assert data['accounts']['hl'] == {
    'venue': 'hyperliquid_testnet',
    'address': OWNER,
    'private_key': '$TN_ACCT_HL_PRIVATE_KEY',
  }
  assert data['accounts']['lt']['account_index'] == 7
  assert data['accounts']['mine']['public'] is True
  no_secret(toml)
  assert f"TN_ACCT_HL_PRIVATE_KEY='{AGENT_KEY}'" in env
  assert env.startswith(BASE_ENV)
  # idempotent, then removal brings the user's files back
  assert acc.compose(toml, env, {'hl': hl, 'lt': lt}) == (toml, env)
  assert acc.compose(toml, env, {}) == (BASE_TOML, BASE_ENV)


def test_compose_refuses_clash_and_damage():
  hl = (acc.VENUES['hyperliquid'], Values({'owner': OWNER}, {'private_key': AGENT_KEY}))
  with pytest.raises(Invalid):
    acc.compose(BASE_TOML, '', {'mine': hl})
  with pytest.raises(Invalid):
    acc.compose(BASE_TOML + acc.TOML_BEGIN + '\n', '', {'hl': hl})
  with pytest.raises(Invalid):
    acc.compose('accounts = 1\n', '', {'hl': hl})


def _sign(typed: dict, key: str) -> str:
  msg = encode_typed_data(full_message=typed)
  return Account.recover_message(
    msg, signature=Account.sign_message(msg, key).signature
  )


def test_hyperliquid_approval_is_signable():
  v = acc.VENUES['hyperliquid_testnet']
  a = acc.approval(
    v, owner=OWNER, agent_address=AGENT_ADDR, name='tn hl', expires_ms=1, now_ms=123
  )
  owner_key = '0x' + '22' * 32
  assert _sign(a['typed_data'], owner_key) == Account.from_key(owner_key).address
  action = a['submit']['body']['action']
  assert action == {
    'type': 'approveAgent',
    'signatureChainId': '0x66eee',
    'hyperliquidChain': 'Testnet',
    'agentAddress': AGENT_ADDR,
    'agentName': 'tn hl',
    'nonce': 123,
  }
  assert a['submit']['url'] == 'https://api.hyperliquid-testnet.xyz/exchange'
  assert a['typed_data']['domain']['chainId'] == 421614


def test_aster_approval_template():
  v = acc.VENUES['aster_testnet']
  a = acc.approval(
    v, owner=OWNER, agent_address=AGENT_ADDR, name='tnast', expires_ms=99
  )
  assert [k for k, _ in a['params']] == [
    'user',
    'nonce',
    'agentName',
    'agentAddress',
    'expired',
    'signatureChainId',
    'canSpotTrade',
    'canPerpTrade',
    'canWithdraw',
  ]
  assert dict(a['params'])['canWithdraw'] == 'false'
  typed = json.loads(json.dumps(a['typed_data']))
  typed['message']['msg'] = 'user=0x&nonce=1'
  _sign(typed, '0x' + '22' * 32)
  assert a['submit']['url'].startswith(
    'https://fapi.asterdex-testnet.com/fapi/v3/registerAndApproveAgent'
  )


# --- the helper -------------------------------------------------------------------------


class FakeEngine:
  def __init__(self, healthy: bool = True, connectors: set[str] | None = None):
    self.healthy = healthy
    self.restarts = 0
    self.have = connectors

  def restart(self) -> None:
    self.restarts += 1

  def wait_healthy(self):
    return None if self.healthy else 'the engine did not come up healthy within 1 s'

  def connectors(self):
    return self.have


def make_ctl(tmp_path: Path, engine: FakeEngine, old_env: str | None = None) -> Ctl:
  """A helper on a fresh node: credentials.env holds BASE_ENV and .env is empty, or,
  with ``old_env``, an older node whose secrets are still in .env."""
  home = tmp_path / 'engine'
  home.mkdir(mode=0o700)
  etc = tmp_path / 'etc'
  etc.mkdir(mode=0o750)
  (home / 'engine.toml').write_text(BASE_TOML)
  if old_env is None:
    (etc / 'credentials.env').write_text(BASE_ENV)
  else:
    (home / '.env').write_text(old_env)
  (tmp_path / 'requests').mkdir(mode=0o700)
  ctl = Ctl(
    requests_dir=tmp_path / 'requests',
    state_dir=tmp_path / 'ctl',
    engine_home=home,
    engine=engine,  # type: ignore[arg-type]
    generate_key=lambda: (AGENT_ADDR, AGENT_KEY),
    credentials_path=etc / 'credentials.env',
  )
  ctl.setup()
  return ctl


def ask(ctl: Ctl, op: str, **req) -> dict:
  req_id = os.urandom(16).hex()
  req = {'op': op, 'deadline': time.time() + 30, **req}
  (ctl.requests_dir / f'{req_id}.json').write_text(json.dumps(req))
  ctl.run()
  assert not (ctl.requests_dir / f'{req_id}.json').exists()
  return json.loads((ctl.results_dir / f'{req_id}.json').read_text())


def applied(ctl: Ctl) -> bool:
  r = ask(ctl, 'apply')
  return r['ok'] and r['data']['result'] == 'applied'


def mode(p: Path) -> int:
  return stat.S_IMODE(p.stat().st_mode)


def test_ctl_generate_put_restart_delete(tmp_path, caplog):
  caplog.set_level(logging.DEBUG)
  engine = FakeEngine()
  ctl = make_ctl(tmp_path, engine)
  r = ask(
    ctl, 'generate', venue='hyperliquid_testnet', body={'label': 'hl', 'owner': OWNER}
  )
  assert r['ok'], r
  assert r['data']['account']['agent_address'] == AGENT_ADDR
  r = ask(
    ctl,
    'put',
    venue='lighter_testnet',
    label='lt',
    body={'account_index': 7, 'api_key_index': 4, 'api_private_key': LIGHTER_KEY},
  )
  assert r['ok'], r
  manifest = json.loads((ctl.state_dir / 'accounts.json').read_text())
  assert manifest['restart_needed'] is True
  assert {a['label']: a['state'] for a in manifest['accounts']} == {
    'hl': 'added',
    'lt': 'added',
  }
  assert manifest['by_hand'][0]['label'] == 'mine'
  # nothing reaches the engine before a restart
  assert (ctl.engine_home / 'engine.toml').read_text() == BASE_TOML
  assert engine.restarts == 0

  r = ask(ctl, 'apply')
  assert r['ok'] and r['data']['result'] == 'applied', r
  assert r['data']['applied_changes'] == 2
  assert engine.restarts == 1  # two staged changes, one restart
  toml = (ctl.engine_home / 'engine.toml').read_text()
  env = ctl.credentials_path.read_text()
  assert 'TN_ACCT_LT_API_PRIVATE_KEY' in toml and LIGHTER_KEY in env
  assert mode(ctl.engine_home / 'engine.toml') == 0o600
  assert mode(ctl.credentials_path) == 0o640
  assert mode(ctl.state_dir / 'pending.json') == 0o600
  assert mode(ctl.state_dir / 'accounts.json') == 0o640
  # healthy on the new config: it is the backup now
  assert (ctl.backup_dir / 'engine.toml').read_text() == toml
  assert (ctl.backup_dir / 'credentials.env').read_text() == env
  assert mode(ctl.backup_dir / 'credentials.env') == 0o600
  manifest = json.loads((ctl.state_dir / 'accounts.json').read_text())
  assert manifest['restart_needed'] is False
  assert manifest['last_restart']['ok'] is True

  r = ask(ctl, 'delete', venue='lighter_testnet', label='lt')
  assert r['ok']
  manifest = json.loads((ctl.state_dir / 'accounts.json').read_text())
  assert {a['label']: a['state'] for a in manifest['accounts']} == {
    'hl': 'applied',
    'lt': 'removed',
  }
  assert applied(ctl)
  assert (
    'lt' not in tomllib.loads((ctl.engine_home / 'engine.toml').read_text())['accounts']
  )

  for p in [*ctl.results_dir.iterdir(), ctl.state_dir / 'accounts.json']:
    no_secret(p.read_text())
  no_secret(caplog.text)


def test_ctl_rolls_back_when_engine_fails(tmp_path):
  engine = FakeEngine(healthy=False)
  ctl = make_ctl(tmp_path, engine)
  assert ask(ctl, 'put', venue='evedex', label='ev', body={'api_key': EVEDEX_KEY})['ok']
  r = ask(ctl, 'apply')
  assert r['ok'], r
  assert r['data']['result'] == 'rolled_back'
  assert 'did not come up healthy' in r['data']['reason']
  assert engine.restarts == 2  # the new config, then the old one again
  assert (ctl.engine_home / 'engine.toml').read_text() == BASE_TOML
  assert ctl.credentials_path.read_text() == BASE_ENV
  manifest = json.loads((ctl.state_dir / 'accounts.json').read_text())
  assert manifest['last_restart']['rolled_back'] is True
  assert manifest['restart_needed'] is True  # still staged


def _tree_text(*roots: Path) -> str:
  return ''.join(
    p.read_text(errors='replace') for r in roots for p in r.rglob('*') if p.is_file()
  )


def test_ctl_delete_clears_keys_from_backup(tmp_path):
  engine = FakeEngine()
  ctl = make_ctl(tmp_path, engine)
  assert ask(ctl, 'put', venue='evedex', label='ev', body={'api_key': EVEDEX_KEY})['ok']
  body = {'account_index': 7, 'api_key_index': 4, 'api_private_key': LIGHTER_KEY}
  assert ask(ctl, 'put', venue='lighter_testnet', label='lt', body=body)['ok']
  assert applied(ctl)
  assert ask(ctl, 'delete', venue='lighter_testnet', label='lt')['ok']
  # staged only: the engine and its backup still hold the key until the restart
  assert LIGHTER_KEY in (ctl.backup_dir / 'credentials.env').read_text()
  assert applied(ctl)
  everything = _tree_text(ctl.state_dir, ctl.engine_home, ctl.credentials_path.parent)
  assert LIGHTER_KEY not in everything and LIGHTER_KEY.upper() not in everything
  assert 'TN_ACCT_LT' not in everything
  assert (
    EVEDEX_KEY in (ctl.backup_dir / 'credentials.env').read_text()
  )  # kept account stays
  assert MY_VAR_LINE in (ctl.backup_dir / 'credentials.env').read_text()

  # rollback still works: a failed restart goes back to the last good config
  good_toml = (ctl.engine_home / 'engine.toml').read_text()
  good_env = ctl.credentials_path.read_text()
  assert ask(ctl, 'delete', venue='evedex', label='ev')['ok']
  engine.healthy = False
  r = ask(ctl, 'apply')
  assert r['data']['result'] == 'rolled_back'
  assert (ctl.engine_home / 'engine.toml').read_text() == good_toml
  assert ctl.credentials_path.read_text() == good_env
  assert (ctl.backup_dir / 'credentials.env').read_text() == good_env
  # once it does come up without the account, its key is gone everywhere
  engine.healthy = True
  assert applied(ctl)
  everything = _tree_text(ctl.state_dir, ctl.engine_home, ctl.credentials_path.parent)
  no_secret(everything)
  assert (ctl.engine_home / 'engine.toml').read_text() == BASE_TOML
  assert (ctl.backup_dir / 'engine.toml').read_text() == BASE_TOML
  assert (ctl.backup_dir / 'credentials.env').read_text() == BASE_ENV


def test_ctl_replaced_key_leaves_no_old_copy(tmp_path):
  ctl = make_ctl(tmp_path, FakeEngine())
  assert ask(ctl, 'put', venue='evedex', label='ev', body={'api_key': EVEDEX_KEY})['ok']
  assert applied(ctl)
  new_key = 'dummy-evedex-api-key-replaced-000'
  assert ask(ctl, 'put', venue='evedex', label='ev', body={'api_key': new_key})['ok']
  assert applied(ctl)
  everything = _tree_text(ctl.state_dir, ctl.engine_home, ctl.credentials_path.parent)
  assert EVEDEX_KEY not in everything and new_key in everything


def test_ctl_refuses_venues_without_connector(tmp_path):
  ctl = make_ctl(tmp_path, FakeEngine(connectors={'hyperliquid'}))
  r = ask(ctl, 'put', venue='evedex', label='ev', body={'api_key': EVEDEX_KEY})
  assert r['status'] == 409 and 'connector' in r['error']
  r = ask(
    ctl, 'generate', venue='hyperliquid_testnet', body={'label': 'hl', 'owner': OWNER}
  )
  assert r['ok']
  manifest = json.loads((ctl.state_dir / 'accounts.json').read_text())
  assert manifest['connectors'] == ['hyperliquid']


def test_engine_control_waits_for_steady_health(monkeypatch):
  from tribulnation.node.ctl import EngineControl

  answers = iter([False, True, False, True, True])
  ec = EngineControl('http://x', health_timeout=10, settle=0, sleep=lambda s: None)
  monkeypatch.setattr(ec, 'healthy', lambda: next(answers))
  assert ec.wait_healthy() is None
  ec2 = EngineControl('http://x', health_timeout=0.05, settle=0, sleep=time.sleep)
  monkeypatch.setattr(ec2, 'healthy', lambda: False)
  assert 'did not come up healthy' in (ec2.wait_healthy() or '')
  assert EngineControl('http://x', engine_python='/nonexistent').connectors() is None


def test_ctl_refuses_bad_requests(tmp_path):
  ctl = make_ctl(tmp_path, FakeEngine())
  assert ask(ctl, 'nope')['status'] == 400
  assert ask(ctl, 'put', venue='binance', label='x', body={})['status'] == 404
  r = ask(ctl, 'generate', venue='hyperliquid', body={'label': 'mine', 'owner': OWNER})
  assert r['status'] == 409  # defined by hand in engine.toml
  assert ask(ctl, 'put', venue='evedex', label='ev', body={'api_key': EVEDEX_KEY})['ok']
  assert ask(ctl, 'put', venue='lighter', label='ev', body={})['status'] == 409
  assert ask(ctl, 'delete', venue='lighter', label='ev')['status'] == 404
  expired = ask(ctl, 'refresh', deadline=time.time() - 1)
  assert expired['status'] == 504
  # a link or a non-JSON file is dropped without an answer to follow
  (ctl.requests_dir / ('a' * 32 + '.json')).symlink_to('/etc/passwd')
  (ctl.requests_dir / 'b.json').write_text('{}')
  ctl.run()
  assert list(ctl.requests_dir.iterdir()) == []
  assert (
    json.loads((ctl.results_dir / ('a' * 32 + '.json')).read_text())['status'] == 400
  )


def test_trailing_newline_is_refused():
  """``re.match`` with ``$`` accepts a trailing newline; every validator must not."""
  hl, lt, ev = (
    acc.VENUES[v] for v in ('hyperliquid_testnet', 'lighter_testnet', 'evedex')
  )
  bad_calls = [
    lambda: acc.check_label('ab\n'),
    lambda: acc.parse_generate(hl, {'label': 'x', 'owner': OWNER + '\n'}),
    lambda: acc.parse_put(
      lt,
      {'account_index': 1, 'api_key_index': 1, 'api_private_key': 'ab' * 40 + '\n'},
      None,
    ),
    lambda: acc.parse_put(ev, {'api_key': 'abcdefghijklmnop\n'}, None),
  ]
  for call in bad_calls:
    with pytest.raises(acc.Invalid):
      call()


def test_ctl_ignores_a_symlinked_queue(tmp_path):
  """tn-node owns the queue's parent: a queue swapped for a link must not make root
  read or delete files elsewhere."""
  ctl = make_ctl(tmp_path, FakeEngine())
  victim = tmp_path / 'victim'
  victim.mkdir()
  (victim / 'pending.json').write_text('{}')
  (victim / ('c' * 32 + '.json')).write_text('{"op": "refresh"}')
  ctl.requests_dir.rmdir()
  ctl.requests_dir.symlink_to(victim)
  assert ctl.run() == 0
  assert sorted(p.name for p in victim.iterdir()) == [
    'c' * 32 + '.json',
    'pending.json',
  ]


# --- HTTP -------------------------------------------------------------------------------


class Health:
  """The engine as tn-node sees it: health plus the accounts it lists."""

  def __init__(self):
    self.ids: list[str] = []

  def handler(self, request: httpx.Request) -> httpx.Response:
    if request.url.path == '/api/health':
      return httpx.Response(200, json={'status': 'ok', 'processes': [], 'tasks': 2})
    if request.url.path == '/api/markets':
      return httpx.Response(200, json=[{'id': i} for i in self.ids])
    return httpx.Response(404)


@pytest.fixture
def node(tmp_path):
  engine = FakeEngine()
  ctl = make_ctl(tmp_path, engine)
  health = Health()
  stop = threading.Event()

  def path_unit():  # what tn-ctl.path does: run the helper while requests are queued
    while not stop.is_set():
      if any(p.suffix == '.json' for p in ctl.requests_dir.iterdir()):
        ctl.run()
      time.sleep(0.01)

  t = threading.Thread(target=path_unit, daemon=True)
  t.start()
  cfg = Config(
    tailscale_socket='/x', ctl_timeout=5.0, restart_timeout=5.0, owner_login=OWNER_LOGIN
  )
  client = CtlClient(ctl.requests_dir, ctl.state_dir, poll=0.01)
  app = serve_app(cfg, transport=httpx.MockTransport(health.handler), ctl=client)
  with TestClient(app) as c:
    c.headers.update(OWNER_HEADERS)
    yield c, ctl, health, engine
  stop.set()
  t.join()


def test_http_flow(node, caplog):
  caplog.set_level(logging.DEBUG)
  c, _ctl, health, _engine = node
  seen = []

  def call(method, url, **kw):
    r = c.request(method, url, **kw)
    seen.append(r.text)
    return r

  r = call(
    'POST',
    '/api/node/accounts/hyperliquid_testnet/generate',
    json={'label': 'hl', 'owner': OWNER},
  )
  assert r.status_code == 200, r.text
  data = r.json()
  assert data['account']['agent_address'] == AGENT_ADDR
  assert data['approval']['kind'] == 'hyperliquid.approveAgent'
  assert data['approval']['typed_data']['message']['agentAddress'] == AGENT_ADDR
  assert data['restart_needed'] is True
  assert 'private_key' not in data['account'] and data['account']['secrets_set'] == [
    'private_key'
  ]

  r = call(
    'PUT',
    '/api/node/accounts/lighter_testnet/lt',
    json={'account_index': 7, 'api_key_index': 4, 'api_private_key': LIGHTER_KEY},
  )
  assert r.status_code == 200, r.text
  bad = call(
    'PUT',
    '/api/node/accounts/lighter_testnet/lt',
    json={'account_index': 7, 'api_key_index': 4, 'api_private_key': 'xyz'},
  )
  assert bad.status_code == 400

  listing = call('GET', '/api/node/accounts').json()
  assert listing['restart_needed'] is True
  assert listing['engine'] == {'healthy': True, 'tasks': 2}
  rows = {a['label']: a for a in listing['accounts']}
  assert rows['hl']['engine_markets'] is False and rows['lt']['account_index'] == 7

  r = call('POST', '/api/node/engine/restart', json={})
  assert r.status_code == 200, r.text
  assert r.json()['restart']['ok'] is True
  health.ids = ['hl', 'lt', 'mine']
  listing = call('GET', '/api/node/accounts').json()
  assert listing['restart_needed'] is False
  assert all(a['engine_markets'] for a in listing['accounts'] + listing['by_hand'])

  assert call('DELETE', '/api/node/accounts/lighter_testnet/lt').status_code == 200
  assert call('DELETE', '/api/node/accounts/lighter_testnet/lt').status_code == 404
  for text in seen:
    no_secret(text)
  no_secret(caplog.text)


def test_http_write_guards(node):
  c, ctl, _, _ = node
  url = '/api/node/accounts/evedex/ev'
  body = json.dumps({'api_key': EVEDEX_KEY})
  # no Origin and no token (a script) is 401; a foreign Origin is 403
  r = c.put(
    url, content=body, headers={'origin': '', 'content-type': 'application/json'}
  )
  assert r.status_code == 403
  del c.headers['origin']
  assert (
    c.put(url, content=body, headers={'content-type': 'application/json'}).status_code
    == 401
  )
  assert c.post('/api/node/engine/restart', json={}).status_code == 401
  c.headers['origin'] = 'https://evil.example'
  assert (
    c.put(url, content=body, headers={'content-type': 'application/json'}).status_code
    == 403
  )
  c.headers['origin'] = ALLOWED
  # a "simple" (no-preflight) form or text body is refused
  for ctype in (
    'text/plain',
    'application/x-www-form-urlencoded',
    'multipart/form-data',
  ):
    assert c.put(url, content=body, headers={'content-type': ctype}).status_code == 415
  assert (
    c.put(
      url, content=b'x' * 20_000, headers={'content-type': 'application/json'}
    ).status_code
    == 413
  )
  assert c.post('/api/node/engine/restart', json={'force': True}).status_code == 400
  assert (
    c.post(
      '/api/node/accounts/lighter/generate', json={'label': 'x', 'owner': OWNER}
    ).status_code
    == 400
  )
  assert c.put('/api/node/accounts/hyperliquid/x', json={}).status_code == 400
  assert c.put('/api/node/accounts/nope/x', json={}).status_code == 404
  assert c.put('/api/node/accounts/evedex/Bad_Label', json={}).status_code == 400
  assert list(ctl.requests_dir.iterdir()) == []  # none of these reached tn-ctl
  pre = c.options(
    url,
    headers={
      'access-control-request-method': 'PUT',
      'access-control-request-headers': 'content-type',
    },
  )
  assert pre.status_code == 204 and 'PUT' in pre.headers['access-control-allow-methods']
  assert (
    c.put(url, content=body, headers={'content-type': 'application/json'}).status_code
    == 200
  )


def test_http_helper_missing(tmp_path):
  cfg = Config(tailscale_socket='/x', ctl_timeout=0.3, owner_login=OWNER_LOGIN)
  client = CtlClient(tmp_path / 'requests', tmp_path / 'ctl', poll=0.01)
  app = serve_app(
    cfg, transport=httpx.MockTransport(lambda r: httpx.Response(503)), ctl=client
  )
  with TestClient(app) as c:
    r = c.put(
      '/api/node/accounts/evedex/ev',
      json={'api_key': EVEDEX_KEY},
      headers=OWNER_HEADERS,
    )
    assert r.status_code == 504
    assert (
      list((tmp_path / 'requests').iterdir()) == []
    )  # withdrawn, secret not left behind
    assert c.get('/api/node/accounts', headers=OWNER_HEADERS).status_code in (503, 504)


# --- staging, apply once, discard, migration (credentials.env) ----------------------------


def test_http_credentials_stage_apply_once_discard(node, caplog):
  caplog.set_level(logging.DEBUG)
  c, ctl, _health, engine = node
  seen: list[str] = []

  def call(method, url, **kw):
    r = c.request(method, url, **kw)
    seen.append(r.text)
    return r

  lt = {'account_index': 7, 'api_key_index': 4, 'api_private_key': LIGHTER_KEY}
  r = call('PUT', '/node/credentials/lighter_testnet/lt', json=lt)
  assert r.status_code == 200 and r.json()['pending_count'] == 1, r.text
  r = call('PUT', '/node/credentials/evedex/ev', json={'api_key': EVEDEX_KEY})
  assert r.json()['pending_count'] == 2
  assert engine.restarts == 0  # staged only
  rows = {a['label']: a for a in call('GET', '/node/credentials').json()['accounts']}
  assert {k: (v['status'], v['pending']) for k, v in rows.items()} == {
    'lt': ('pending', 'add'),
    'ev': ('pending', 'add'),
  }
  r = call('POST', '/node/credentials/apply', json={})
  assert r.status_code == 200, r.text
  out = r.json()
  assert out['result'] == 'applied' and out['applied_changes'] == 2
  assert out['pending_count'] == 0 and engine.restarts == 1
  # nothing staged: apply does not restart
  r = call('POST', '/node/credentials/apply')
  assert r.json()['restarted'] is False and engine.restarts == 1

  # one add, one replace, one delete -> one restart
  r = call(
    'POST',
    '/node/accounts/hyperliquid_testnet/generate',
    json={'label': 'hl', 'owner': OWNER},
  )
  assert r.status_code == 200 and r.json()['pending_count'] == 1
  lt2 = {**lt, 'api_key_index': 5}
  assert (
    call('PUT', '/api/node/accounts/lighter_testnet/lt', json=lt2).status_code == 200
  )
  assert call('DELETE', '/node/credentials/evedex/ev').status_code == 200
  listing = call('GET', '/node/credentials').json()
  assert listing['pending_count'] == 3
  states = {a['label']: (a['status'], a['pending']) for a in listing['accounts']}
  assert states == {
    'hl': ('pending', 'add'),
    'lt': ('pending', 'replace'),
    'ev': ('pending', 'delete'),
  }

  # the engine fails on the new set: rolled back, changes still visible with the reason
  engine.healthy = False
  r = call('POST', '/node/credentials/apply', json={})
  assert r.status_code == 502
  out = r.json()
  assert out['result'] == 'rolled_back' and 'healthy' in out['reason']
  assert out['pending_count'] == 3 and engine.restarts == 3
  listing = call('GET', '/node/credentials').json()
  assert listing['pending_count'] == 3
  assert listing['last_apply']['result'] == 'rolled_back'
  assert 'healthy' in listing['last_apply']['reason']
  assert EVEDEX_KEY in ctl.credentials_path.read_text()  # the old set is live again

  # discard: back to what the engine runs, no restart
  r = call('POST', '/node/credentials/discard', json={})
  assert r.status_code == 200 and r.json() == {'discarded': 3, 'pending_count': 0}
  assert engine.restarts == 3
  rows = {a['label']: a for a in call('GET', '/node/credentials').json()['accounts']}
  assert set(rows) == {'lt', 'ev'} and rows['lt']['api_key_index'] == 4
  assert all(a['status'] == 'applied' for a in rows.values())
  assert ctl.pending()['ev']['secrets'] == {'api_key': EVEDEX_KEY}

  # ?apply=true stages and applies in one call
  engine.healthy = True
  r = call('DELETE', '/node/credentials/evedex/ev?apply=true')
  assert r.status_code == 200, r.text
  assert r.json()['apply']['result'] == 'applied' and r.json()['pending_count'] == 0
  assert engine.restarts == 4
  assert (
    call('PUT', '/node/credentials/evedex/ev?apply=maybe', json={}).status_code == 400
  )
  assert call('POST', '/node/credentials/apply', json={'x': 1}).status_code == 400

  for text in seen:
    no_secret(text)
  no_secret(caplog.text)
  everything = _tree_text(ctl.state_dir, ctl.engine_home, ctl.credentials_path.parent)
  assert EVEDEX_KEY not in everything  # deleted and applied: gone, backup included


def test_credentials_scope():
  from tribulnation.node.rules import allowed, needed_scopes

  for path in ('/node/credentials/apply', '/node/credentials/discard'):
    assert needed_scopes('POST', path) == {'accounts'}
    assert not allowed(frozenset({'read', 'trade'}), 'POST', path)
    assert allowed(frozenset({'accounts'}), 'POST', path)
  assert allowed(frozenset({'read'}), 'GET', '/node/credentials')


def test_credentials_file_owner_and_mode(tmp_path, monkeypatch):
  from tribulnation.node import ctl as ctl_mod

  calls: list[tuple[int, int]] = []
  monkeypatch.setattr(
    ctl_mod.os, 'fchown', lambda fd, uid, gid: calls.append((uid, gid))
  )
  ctl = make_ctl(tmp_path, FakeEngine())
  ctl.engine_owner = ctl_mod.Owner(1234, 2345)
  assert ask(ctl, 'put', venue='evedex', label='ev', body={'api_key': EVEDEX_KEY})['ok']
  calls.clear()
  assert applied(ctl)
  assert (0, 2345) in calls  # credentials.env: root, group tn-engine
  assert (1234, 2345) in calls  # engine.toml: tn-engine's
  assert mode(ctl.credentials_path) == 0o640
  assert mode(ctl.engine_home / 'engine.toml') == 0o600
  for p in ctl.backup_dir.iterdir():
    assert mode(p) == 0o600


OLD_BLOCK = f"{acc.ENV_BEGIN}\nTN_ACCT_EV_API_KEY='{EVEDEX_KEY}'\n{acc.ENV_END}\n"


def test_migration_from_old_dotenv(tmp_path):
  engine = FakeEngine()
  ctl = make_ctl(tmp_path, engine, old_env=BASE_ENV + '\n' + OLD_BLOCK)
  # an older node: the account was applied from .env (applied.json without secrets)
  toml = acc.splice(
    BASE_TOML,
    acc.render_toml_block(
      {'ev': {'venue': 'evedex', 'api_key': '$TN_ACCT_EV_API_KEY'}}
    ),
    acc.TOML_BEGIN,
    acc.TOML_END,
  )
  (ctl.engine_home / 'engine.toml').write_text(toml)
  rec = {'venue': 'evedex', 'public': {}, 'secrets': {'api_key': EVEDEX_KEY}}
  ctl._save_pending({'ev': rec})
  from tribulnation.node.ctl import fingerprint

  ctl._save(
    'applied.json',
    {'accounts': {'ev': {'fp': fingerprint(rec), 'venue': 'evedex', 'public': {}}}},
  )
  ctl.backup_dir.mkdir(exist_ok=True)
  (ctl.backup_dir / '.env').write_text(OLD_BLOCK)

  assert ctl.migrate_locked() is True
  assert not (ctl.state_dir / 'accounts.json').exists()  # no stale connector list
  cred = ctl.credentials_path.read_text()
  assert EVEDEX_KEY in cred and MY_VAR_LINE in cred
  assert acc.parse_env_block(cred) == {'TN_ACCT_EV_API_KEY': EVEDEX_KEY}
  dotenv = (ctl.engine_home / '.env').read_text()
  assert EVEDEX_KEY not in dotenv and 'MY_VAR' not in dotenv
  assert all(ln.startswith('#') for ln in dotenv.splitlines())
  assert not (ctl.backup_dir / '.env').exists()
  assert mode(ctl.credentials_path) == 0o640
  assert ctl.migrate_locked() is False  # idempotent
  assert ctl.credentials_path.read_text() == cred

  # discard recovers the applied secret from credentials.env (applied.json had none)
  assert ask(ctl, 'delete', venue='evedex', label='ev')['ok']
  assert ask(ctl, 'discard')['data'] == {'discarded': 1}
  assert ctl.pending()['ev']['secrets'] == {'api_key': EVEDEX_KEY}

  # delete + apply: the key is gone from every file, .env included
  assert ask(ctl, 'delete', venue='evedex', label='ev')['ok']
  assert applied(ctl) and engine.restarts == 1
  everything = _tree_text(ctl.state_dir, ctl.engine_home, ctl.credentials_path.parent)
  no_secret(everything)
  assert MY_VAR_LINE in ctl.credentials_path.read_text()  # hand-made line kept


def test_apply_migrates_first(tmp_path):
  """A node upgraded without install.sh's migrate step: apply moves .env first."""
  ctl = make_ctl(tmp_path, FakeEngine(), old_env=BASE_ENV)
  assert ask(ctl, 'put', venue='evedex', label='ev', body={'api_key': EVEDEX_KEY})['ok']
  assert applied(ctl)
  assert EVEDEX_KEY not in (ctl.engine_home / '.env').read_text()
  cred = ctl.credentials_path.read_text()
  assert EVEDEX_KEY in cred and MY_VAR_LINE in cred


def test_cli_credentials(tmp_path, monkeypatch):
  import pwd

  from click.testing import CliRunner

  from tribulnation.node.cli import app

  engine = FakeEngine()
  ctl = make_ctl(tmp_path, engine)
  conf = tmp_path / 'node.toml'
  conf.write_text(
    f'ctl_requests = "{ctl.requests_dir}"\nctl_state = "{ctl.state_dir}"\n'
    'ctl_timeout = 5.0\nrestart_timeout = 5.0\n'
  )
  me = pwd.getpwuid(os.getuid())
  monkeypatch.setattr(os, 'geteuid', lambda: 0)
  monkeypatch.setattr(pwd, 'getpwnam', lambda name: me)
  stop = threading.Event()

  def path_unit():
    while not stop.is_set():
      if any(p.suffix == '.json' for p in ctl.requests_dir.iterdir()):
        ctl.run()
      time.sleep(0.01)

  t = threading.Thread(target=path_unit, daemon=True)
  t.start()
  try:
    assert ask(ctl, 'put', venue='evedex', label='ev', body={'api_key': EVEDEX_KEY})[
      'ok'
    ]
    run = CliRunner().invoke
    r = run(app, ['credentials', 'list', '--config', str(conf)])
    assert r.exit_code == 0, r.output
    assert 'pending add' in r.output and '1 change(s) waiting' in r.output
    no_secret(r.output)
    r = run(app, ['credentials', 'apply', '--config', str(conf)])
    assert r.exit_code == 0 and 'Applied 1 change' in r.output, r.output
    assert engine.restarts == 1
    assert ask(ctl, 'delete', venue='evedex', label='ev')['ok']
    r = run(app, ['credentials', 'discard', '--config', str(conf)])
    assert r.exit_code == 0 and 'Discarded 1' in r.output, r.output
    engine.healthy = False
    assert ask(ctl, 'delete', venue='evedex', label='ev')['ok']
    r = run(app, ['credentials', 'apply', '--config', str(conf)])
    assert r.exit_code == 2 and 'Rolled back' in r.output, r.output
    r = run(app, ['credentials', 'list', '--config', str(conf)])
    assert 'pending delete' in r.output and 'rolled back' in r.output
  finally:
    stop.set()
    t.join()


# --- Hyperliquid agent keys approved off the node (tn accounts) -------------------------

HL_BODY = {
  'owner': OWNER,
  'network': 'testnet',
  'private_key': AGENT_KEY,
  'agent_address': AGENT_ADDR,
  'agent_name': 'tn hl valid_until 1800000000000',
  'expires_at_ms': 1800000000000,
}


def test_parse_put_hyperliquid_agent():
  v = acc.VENUES['hyperliquid_testnet']
  vals = acc.parse_put(v, dict(HL_BODY), None)
  assert vals.secrets == {'private_key': AGENT_KEY}
  assert vals.public == {
    'owner': acc.checksum_address(OWNER, 'owner'),
    'agent_address': AGENT_ADDR,
    'agent_name': HL_BODY['agent_name'],
    'expires_at_ms': HL_BODY['expires_at_ms'],
  }
  # the bare minimum: key, owner, network; agent_address is derived from the key
  vals = acc.parse_put(
    v, {'owner': OWNER, 'network': 'testnet', 'private_key': AGENT_KEY[2:]}, None
  )
  assert vals.public['agent_address'] == AGENT_ADDR
  assert vals.secrets == {'private_key': AGENT_KEY}

  bad_checksum = AGENT_ADDR[:2] + AGENT_ADDR[2:].swapcase()
  assert bad_checksum != AGENT_ADDR and bad_checksum[2:] not in (
    AGENT_ADDR[2:].lower(),
    AGENT_ADDR[2:].upper(),
  )
  cases = {
    'private_key': {**HL_BODY, 'private_key': '0x1234'},
    'owner': {**HL_BODY, 'owner': bad_checksum},
    'network': {**HL_BODY, 'network': 'mainnet'},
    'agent_address': {**HL_BODY, 'agent_address': OWNER},
    'unknown fields': {**HL_BODY, 'withdraw': True},
  }
  for field, body in cases.items():
    with pytest.raises(Invalid) as e:
      acc.parse_put(v, body, None)
    assert e.value.status == 400 and field in e.value.reason
    no_secret(e.value.reason)
  for scalar in ('0x' + '00' * 32, '0x' + 'ff' * 32):  # 64 hex, but not a valid key
    with pytest.raises(Invalid, match='private_key') as e:
      acc.parse_put(v, {**HL_BODY, 'private_key': scalar}, None)
    assert e.value.status == 400
  missing = {k: v2 for k, v2 in HL_BODY.items() if k != 'network'}
  with pytest.raises(Invalid, match='network'):
    acc.parse_put(v, missing, None)
  # mainnet path wants a mainnet body
  with pytest.raises(Invalid, match='network'):
    acc.parse_put(acc.VENUES['hyperliquid'], dict(HL_BODY), None)
  # a dry run checks only what it is given
  assert acc.parse_put(v, {}, None, preview=True).secrets == {}
  with pytest.raises(Invalid, match='owner'):
    acc.parse_put(v, {'owner': 'nope'}, None, preview=True)
  # Aster keys are still made on the node
  with pytest.raises(Invalid, match='made on the node'):
    acc.parse_put(acc.VENUES['aster_testnet'], dict(HL_BODY), None)
  assert acc.accepts_put(v) and not acc.accepts_put(acc.VENUES['aster'])


def test_ctl_put_hyperliquid_agent_stages_like_generate(tmp_path):
  engine = FakeEngine()
  ctl = make_ctl(tmp_path, engine)
  r = ask(ctl, 'put', venue='hyperliquid_testnet', label='hl', body=dict(HL_BODY))
  assert r['ok'], r
  put_rec = ctl.pending()['hl']
  assert applied(ctl)
  toml = tomllib.loads((ctl.engine_home / 'engine.toml').read_text())
  assert toml['accounts']['hl'] == {
    'venue': 'hyperliquid_testnet',
    'address': acc.checksum_address(OWNER, 'owner'),
    'private_key': '$TN_ACCT_HL_PRIVATE_KEY',
  }
  assert f"TN_ACCT_HL_PRIVATE_KEY='{AGENT_KEY}'" in ctl.credentials_path.read_text()

  # the same shape generate stages
  r = ask(
    ctl, 'generate', venue='hyperliquid_testnet', body={'label': 'hg', 'owner': OWNER}
  )
  gen_rec = ctl.pending()['hg']
  assert set(put_rec) == set(gen_rec)
  assert set(put_rec['public']) == set(gen_rec['public'])
  assert put_rec['secrets'].keys() == gen_rec['secrets'].keys()
  for p in ctl.results_dir.iterdir():
    no_secret(p.read_text())
  no_secret((ctl.state_dir / 'accounts.json').read_text())


def test_http_put_hyperliquid_agent_and_dry_run(node):
  c, ctl, _health, engine = node
  url = '/node/credentials/hyperliquid_testnet/hl'
  seen: list[str] = []

  def call(method, u, **kw):
    r = c.request(method, u, **kw)
    seen.append(r.text)
    return r

  def queued() -> int:
    return len(list(ctl.results_dir.iterdir())) if ctl.results_dir.exists() else 0

  ask(ctl, 'refresh')  # an account list exists, as on a running node
  before = queued()
  r = call('PUT', url + '?dry_run=true', json={})
  assert r.status_code == 200, r.text
  assert r.json() == {
    'dry_run': True,
    'ok': True,
    'venue': 'hyperliquid_testnet',
    'label': 'hl',
    'replaces': False,
  }
  r = call('PUT', url + '?dry_run=true', json={'owner': OWNER, 'network': 'testnet'})
  assert r.status_code == 200, r.text
  assert queued() == before and ctl.pending() == {}  # tn-ctl never saw a dry run
  # refusals a client gets before asking the venue for a key
  assert (
    call('PUT', url + '?dry_run=true', json={'network': 'mainnet'}).status_code == 400
  )
  r = call('PUT', '/node/credentials/hyperliquid_testnet/mine?dry_run=true', json={})
  assert r.status_code == 409 and 'by hand' in r.json()['error']
  r = call('PUT', '/node/credentials/aster_testnet/as?dry_run=true', json={})
  assert r.status_code == 400 and 'made on the node' in r.json()['error']
  assert call('PUT', url + '?dry_run=maybe', json={}).status_code == 400

  # a bad key fails in tn-node, before tn-ctl
  r = call('PUT', url, json={**HL_BODY, 'private_key': 'xyz'})
  assert r.status_code == 400 and 'private_key' in r.json()['error']
  assert queued() == before

  r = call('PUT', url, json=dict(HL_BODY))
  assert r.status_code == 200, r.text
  out = r.json()
  assert out['account']['agent_address'] == AGENT_ADDR
  assert out['account']['secrets_set'] == ['private_key']
  assert out['pending_count'] == 1 and engine.restarts == 0
  r = call('PUT', url + '?dry_run=true', json={})
  assert r.json()['replaces'] is True
  r = call('PUT', '/node/credentials/hyperliquid/hl?dry_run=true', json={})
  assert r.status_code == 409 and 'already used' in r.json()['error']
  venues = {v['id']: v for v in call('GET', '/node/credentials').json()['venues']}
  assert venues['hyperliquid']['put'] is True and venues['aster']['put'] is False
  for text in seen:
    no_secret(text)
