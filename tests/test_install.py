"""install.sh option checks that run before it needs root (no system changes)."""

import os
import subprocess
from pathlib import Path

import pytest

INSTALL = (
  Path(__file__).resolve().parent.parent / 'src/tribulnation/node/installer/install.sh'
)
KEY = 'tskey-auth-kTEST1CNTRL-ThisIsNotARealKey0123456789'

pytestmark = pytest.mark.skipif(
  os.geteuid() == 0, reason='as root install.sh would go on to install'
)


def run(
  *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
  base = {k: v for k, v in os.environ.items() if k != 'TS_AUTHKEY'}
  return subprocess.run(
    ['bash', str(INSTALL), *args],
    check=False,
    capture_output=True,
    text=True,
    timeout=30,
    env={**base, **(env or {})},
  )


def key_file(tmp_path: Path, content: str = KEY + '\n', mode: int = 0o600) -> Path:
  p = tmp_path / 'authkey'
  p.write_text(content)
  p.chmod(mode)
  return p


def test_help_lists_the_tailscale_options():
  r = run('--help')
  assert r.returncode == 0
  for flag in ('--tailscale-authkey-file', '--hostname', '--tailscale-userspace'):
    assert flag in r.stdout


@pytest.mark.parametrize('name', ['Bad_Name', '-x', 'a' * 64, 'end-', 'has.dot'])
def test_bad_hostname(name: str):
  r = run('--hostname', name)
  assert r.returncode == 1
  assert 'bad --hostname' in r.stderr


def test_no_tailscale_conflicts(tmp_path: Path):
  for extra in (
    ['--hostname', 'n1'],
    ['--tailscale-userspace'],
    ['--tailscale-authkey-file', str(key_file(tmp_path))],
  ):
    r = run('--no-tailscale', *extra)
    assert r.returncode == 1
    assert 'cannot be combined' in r.stderr


def test_no_tailscale_ignores_ts_authkey_env():
  r = run('--no-tailscale', env={'TS_AUTHKEY': 'garbage'})
  assert 'run as root' in r.stderr


def test_missing_key_file(tmp_path: Path):
  r = run('--tailscale-authkey-file', str(tmp_path / 'nope'))
  assert r.returncode == 1
  assert 'not found or not readable' in r.stderr


@pytest.mark.parametrize('mode', [0o644, 0o640, 0o604])
def test_key_file_readable_by_others_refused(tmp_path: Path, mode: int):
  r = run('--tailscale-authkey-file', str(key_file(tmp_path, mode=mode)))
  assert r.returncode == 1
  assert 'chmod 600' in r.stderr
  assert KEY not in r.stdout + r.stderr


def test_key_file_without_a_key_refused(tmp_path: Path):
  secret = 'some-secret-that-is-not-a-tailscale-key'
  r = run('--tailscale-authkey-file', str(key_file(tmp_path, secret + '\n')))
  assert r.returncode == 1
  assert 'does not hold a Tailscale auth key' in r.stderr
  assert secret not in r.stdout + r.stderr


def test_ts_authkey_env_without_a_key_refused():
  secret = 'some-secret-that-is-not-a-tailscale-key'
  r = run(env={'TS_AUTHKEY': secret})
  assert r.returncode == 1
  assert 'TS_AUTHKEY does not hold' in r.stderr
  assert secret not in r.stdout + r.stderr


def test_good_key_file_gets_to_the_root_check_and_is_never_printed(tmp_path: Path):
  for mode in (0o600, 0o400):
    r = run(
      '--tailscale-authkey-file',
      str(key_file(tmp_path, mode=mode)),
      '--hostname',
      'tn-node-test-1',
      '--tailscale-userspace',
    )
    assert r.returncode == 1
    assert 'run as root' in r.stderr
    assert KEY not in r.stdout + r.stderr
    (tmp_path / 'authkey').chmod(0o600)
    (tmp_path / 'authkey').unlink()


def test_step_counts_match_the_numbered_steps():
  text = INSTALL.read_text()
  total = sum(1 for line in text.splitlines() if line.startswith('step "'))
  tailscale = text.split('if [[ $WITH_TAILSCALE -eq 0 ]]; then\n  step_close', 1)[1]
  after = sum(1 for line in tailscale.splitlines() if line.startswith('step "'))
  assert f'steps={total - after}\n' in text
  assert f'|| steps={total}\n' in text


def test_tn_ctl_path_is_enabled_after_its_units_are_installed():
  text = INSTALL.read_text()
  install = text.index('install -m 644 "$INSTALLER_DIR/systemd/$unit"')
  reload = text.index('systemctl daemon-reload', install)
  enable = text.index('systemctl enable -q --now tn-ctl.path', reload)
  assert install < reload < enable
  assert 'tn-ctl.service tn-ctl.path' in text


def test_engine_gets_the_connectors_the_node_manages():
  from tribulnation.node.accounts import VENUES

  text = INSTALL.read_text()
  block = text.split('CONNECTORS=(', 1)[1].split(')', 1)[0]
  for family in {v.family for v in VENUES.values()}:
    assert f'"tribulnation-{family}==' in block, family
    assert family in block.split('tribulnation-sdk[', 1)[1].split(']', 1)[0]
  pins = [line.strip().strip('"') for line in block.splitlines() if line.strip()]
  assert all('==' in pin for pin in pins), pins


@pytest.mark.parametrize('login', ['has space@x', 'a"b@x', 'x\\y', '', 'a' * 255])
def test_bad_owner_login(login: str):
  r = run('--owner-login', login, '--no-tailscale')
  assert r.returncode != 0
  assert '--owner-login' in r.stderr + r.stdout


def test_good_owner_login_gets_to_the_root_check():
  r = run('--owner-login', 'you@github', '--no-tailscale')
  assert r.returncode != 0 and 'root' in (r.stderr + r.stdout).lower()
  assert 'bad --owner-login' not in r.stderr + r.stdout


def _ts_field(tmp_path: Path, status: dict, field: str) -> str:
  """Run install.sh's ts_field with a fake `tailscale status --json` and this venv's Python."""
  import json
  import sys

  bin_dir = tmp_path / 'bin'
  bin_dir.mkdir(exist_ok=True)
  (tmp_path / 'status.json').write_text(json.dumps(status))
  fake = bin_dir / 'tailscale'
  fake.write_text(f'#!/bin/sh\ncat {tmp_path / "status.json"}\n')
  fake.chmod(0o755)
  opt = tmp_path / 'opt'
  (opt / 'node' / 'bin').mkdir(parents=True, exist_ok=True)
  py = opt / 'node' / 'bin' / 'python'
  py.write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')  # a symlink loses the venv
  py.chmod(0o755)
  text = INSTALL.read_text()
  fn = text[text.index('ts_field() {') :]
  fn = fn[: fn.index('\n}\n') + 3]
  script = f'OPT={opt}\n{fn}\nts_field {field}\n'
  env = {**os.environ, 'PATH': f'{bin_dir}:{os.environ["PATH"]}'}
  r = subprocess.run(
    ['bash', '-c', script],
    capture_output=True,
    text=True,
    env=env,
    timeout=30,
    check=False,
  )
  return r.stdout.strip()


def test_install_records_the_login_that_approved_the_machine(tmp_path: Path):
  user = {
    'BackendState': 'Running',
    'Self': {'UserID': 7, 'DNSName': 'tn-node.example.ts.net.'},
    'User': {'7': {'ID': 7, 'LoginName': 'you@example.com'}},
  }
  assert _ts_field(tmp_path, user, 'owner') == 'you@example.com'
  assert _ts_field(tmp_path, user, 'state') == 'Running'
  assert _ts_field(tmp_path, user, 'dns') == 'tn-node.example.ts.net'
  tagged = {**user, 'Self': {**user['Self'], 'Tags': ['tag:node']}}
  assert _ts_field(tmp_path, tagged, 'owner') == ''


def test_owner_login_written_to_node_toml_and_kept():
  text = INSTALL.read_text()
  template = text.split('cat >"$NODE_ETC/node.toml" <<EOF', 1)[1].split('\nEOF', 1)[0]
  assert '\n$owner_line\n' in template
  # --owner-login wins, else the last run's line is kept, else the login from tailscale
  flag = text.index('owner_line="owner_login = \\"$OWNER_LOGIN\\""')
  kept = text.index("grep -E '^owner_login = ")
  derived = text.index('owner="$(ts_field owner)"')
  assert flag < kept < derived
  # written again (and tn-node restarted) after the owner is known
  assert text.index('write_node_toml', derived) < text.index(
    'systemctl restart tn-node', derived
  )


def test_node_source_must_be_a_checkout(tmp_path: Path):
  r = run('--node-source', str(tmp_path), '--no-tailscale')
  assert r.returncode == 1
  assert 'no pyproject.toml' in r.stderr


@pytest.mark.parametrize('url', ['not a url', 'http://plain.example/simple/'])
def test_test_index_url_is_checked(url: str):
  r = run('--no-tailscale', env={'TN_NODE_INDEX_URL': url})
  assert r.returncode == 1
  assert 'bad TN_NODE_INDEX_URL' in r.stderr


def test_node_comes_from_pypi_at_the_package_version_unless_a_checkout_is_given():
  text = INSTALL.read_text()
  assert 'node_args=("tribulnation-node==$NODE_VERSION")' in text
  assert 'node_args=(--reinstall-package tribulnation-node "$NODE_SOURCE")' in text
  # The test index is used only when TN_NODE_INDEX_URL is set; PyPI is the default.
  assert 'NODE_INDEX_URL="${TN_NODE_INDEX_URL:-}"' in text
  assert '[[ -z "$NODE_INDEX_URL" ]] || node_args=(--index' in text


def test_engine_is_installed_with_its_strategies_extra():
  text = INSTALL.read_text()
  assert 'engine_reqs=("tribulnation-engine[strategies]==$ENGINE_VERSION"' in text
