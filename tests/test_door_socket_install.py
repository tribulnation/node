"""The door socket in the unit, install.sh and uninstall.sh: `tailscale serve` points
at ``unix:/run/tn-node/door.sock``, never at 127.0.0.1:8795."""

import json
import re
import subprocess
import sys
from pathlib import Path

from tribulnation.node.listeners import DEFAULT_DOOR_SOCKET

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / 'src' / 'tribulnation' / 'node' / 'installer'
INSTALL = (INSTALLER / 'install.sh').read_text()
UNINSTALL = (INSTALLER / 'uninstall.sh').read_text()
UNIT = (INSTALLER / 'systemd' / 'tn-node.service').read_text()

SOCKET_TARGET = {
  'Web': {'n.ts.net:443': {'Handlers': {'/': {'Proxy': 'unix:/run/tn-node/door.sock'}}}}
}
OLD_TARGET = {
  'Web': {'n.ts.net:443': {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:8795'}}}}
}
OTHER_TARGET = {
  'Web': {'n.ts.net:443': {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:3000'}}}}
}


def _directives(text: str) -> dict[str, str]:
  out = {}
  for line in text.splitlines():
    if '=' in line and not line.startswith('#'):
      k, _, v = line.partition('=')
      out[k.strip()] = v.strip()
  return out


def test_unit_makes_a_closed_runtime_directory_and_stays_hardened():
  d = _directives(UNIT)
  assert d['RuntimeDirectory'] == 'tn-node'
  assert d['RuntimeDirectoryMode'] == '0700'
  assert DEFAULT_DOOR_SOCKET == '/run/tn-node/door.sock'
  assert d['User'] == 'tn-node' and d['UMask'] == '0077'
  assert d['ProtectSystem'] == 'strict' and d['NoNewPrivileges'] == 'yes'
  assert d['CapabilityBoundingSet'] == '' and 'AF_UNIX' in d['RestrictAddressFamilies']
  assert 'ReadWritePaths' not in d


def test_install_writes_door_socket_and_serves_it():
  assert f'NODE_SOCKET={DEFAULT_DOOR_SOCKET}\n' in INSTALL
  template = INSTALL.split('cat >"$NODE_ETC/node.toml" <<EOF', 1)[1].split('\nEOF', 1)[
    0
  ]
  assert '\ndoor_socket = "$NODE_SOCKET"\n' in template
  serves = [line for line in INSTALL.splitlines() if 'tailscale serve --bg' in line]
  assert serves and all('"unix:$NODE_SOCKET"' in line for line in serves)
  assert not re.search(r'tailscale serve (--bg )?--https=443 "?http', INSTALL)
  # waits for the socket, serves it, then checks the result
  at = INSTALL.index('run "tailscale serve…"')
  assert INSTALL.rindex('test -S "$NODE_SOCKET"', 0, at) < at
  assert INSTALL.index('ts_serve_targets_door ||', at) > at


def _fake(tmp_path: Path, status: dict | None) -> tuple[Path, Path, Path]:
  """A fake `tailscale` (serve status --json prints ``status``, or fails like a stopped
  tailscaled for ``None``; other calls are logged) and an /opt/tn/node/bin/python running
  this venv's Python."""
  bin_dir = tmp_path / 'bin'
  bin_dir.mkdir(parents=True, exist_ok=True)
  if status is not None:
    (tmp_path / 'status.json').write_text(json.dumps(status))
  calls = tmp_path / 'calls'
  fake = bin_dir / 'tailscale'
  fake.write_text(
    '#!/bin/sh\n'
    f'if [ "$1 $2 $3" = "serve status --json" ]; then cat {tmp_path / "status.json"} '
    '2>/dev/null || exit 1; '
    f'else echo "$@" >>{calls}; fi\n'
  )
  fake.chmod(0o755)
  opt = tmp_path / 'opt'
  (opt / 'node' / 'bin').mkdir(parents=True, exist_ok=True)
  py = opt / 'node' / 'bin' / 'python'
  py.write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
  py.chmod(0o755)
  return bin_dir, opt, calls


def _fn(text: str, name: str) -> str:
  fn = text[text.index(f'{name}() {{') :]
  return fn[: fn.index('\n}\n') + 3]


def _targets_door(tmp_path: Path, status: dict) -> bool:
  bin_dir, opt, _ = _fake(tmp_path, status)
  script = (
    f'OPT={opt}\nNODE_PORT=8795\nNODE_SOCKET={DEFAULT_DOOR_SOCKET}\n'
    + _fn(INSTALL, 'ts_serve_proxies')
    + _fn(INSTALL, 'ts_serve_targets_door')
    + 'ts_serve_targets_door\n'
  )
  r = subprocess.run(
    ['bash', '-c', script],
    env={'PATH': f'{bin_dir}:/usr/bin:/bin'},
    capture_output=True,
    text=True,
    timeout=30,
    check=False,
  )
  return r.returncode == 0


def test_install_checks_the_serve_target(tmp_path):
  assert _targets_door(tmp_path, SOCKET_TARGET)
  assert not _targets_door(tmp_path, OLD_TARGET)  # an older install's target: refused
  assert not _targets_door(tmp_path, OTHER_TARGET)
  both = {
    'Web': {**SOCKET_TARGET['Web'], 'n.ts.net:8443': OLD_TARGET['Web']['n.ts.net:443']}
  }
  assert not _targets_door(tmp_path, both)
  assert not _targets_door(tmp_path, {})


def test_no_tailscale_rerun_moves_an_old_target():
  at = INSTALL.index('if [[ $WITH_TAILSCALE -eq 0 ]] && command -v tailscale')
  block = INSTALL[at : INSTALL.index('\nfi\n', at)]
  assert 'ts_serve_proxies | grep -qE "^http://(127' in block
  assert 'tailscale serve --bg --https=443 "unix:$NODE_SOCKET"' in block


def _uninstall_serve_off(tmp_path: Path, status: dict | None) -> list[str]:
  return _uninstall_serve_run(tmp_path, status)[0]


def _uninstall_serve_run(tmp_path: Path, status: dict | None) -> tuple[list[str], str]:
  bin_dir, _, calls = _fake(tmp_path, status)
  block = UNINSTALL[UNINSTALL.index('# Turn off the HTTPS 443') :]
  block = block[: block.index('\nfi\n') + 4]
  r = subprocess.run(
    ['bash', '-c', 'set -euo pipefail\n' + block],
    env={'PATH': f'{bin_dir}:/usr/bin:/bin'},
    capture_output=True,
    text=True,
    timeout=30,
    check=True,
  )
  return (calls.read_text().splitlines() if calls.exists() else []), r.stderr


def test_uninstall_turns_off_only_its_own_serve_target(tmp_path):
  assert _uninstall_serve_off(tmp_path / 'a', SOCKET_TARGET) == [
    'serve --https=443 off'
  ]
  assert _uninstall_serve_off(tmp_path / 'b', OLD_TARGET) == ['serve --https=443 off']
  assert _uninstall_serve_off(tmp_path / 'c', OTHER_TARGET) == []
  assert _uninstall_serve_off(tmp_path / 'd', {}) == []


def test_uninstall_says_how_when_tailscaled_does_not_answer(tmp_path):
  calls, err = _uninstall_serve_run(tmp_path, None)
  assert calls == []
  assert 'sudo tailscale serve --https=443 off' in err
  assert _uninstall_serve_run(tmp_path / 'a', SOCKET_TARGET)[1] == ''
