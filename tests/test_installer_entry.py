"""How the installer is reached: `tn node install`, the one-line install.sh, the package data."""

import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

from tribulnation.node import __version__, cli

REPO = Path(__file__).resolve().parent.parent
BOOTSTRAP = REPO / 'install.sh'
BUNDLED = REPO / 'src/tribulnation/node/installer/install.sh'
VERSION = tomllib.loads((REPO / 'pyproject.toml').read_text())['project']['version']

not_root = pytest.mark.skipif(os.geteuid() == 0, reason='as root it would install')


def shell_value(text: str, name: str) -> str:
  m = re.search(rf'^\s*(?:local )?{name}="([^"]*)"$', text, re.M)
  assert m, name
  return m.group(1)


def test_versions_and_pins_match():
  bootstrap, bundled = BOOTSTRAP.read_text(), BUNDLED.read_text()
  assert __version__ == VERSION
  assert shell_value(bootstrap, 'NODE_VERSION') == VERSION
  assert shell_value(bundled, 'NODE_VERSION') == VERSION
  for name in ('PYTHON_VERSION', 'UV_VERSION', 'UV_SHA256_x86_64', 'UV_SHA256_aarch64'):
    assert shell_value(bootstrap, name) == shell_value(bundled, name), name


def test_bundled_scripts_resolve_from_the_package():
  for name in (
    'install.sh',
    'uninstall.sh',
    'lib/progress.sh',
    'lib/firewall.sh',
    'systemd/tn-node.service',
    'systemd/tn-firewall.service',
  ):
    assert Path(cli.installer_script(name)).is_file(), name


def test_package_data_lists_the_installer_files():
  data = tomllib.loads((REPO / 'pyproject.toml').read_text())
  globs = data['tool']['setuptools']['package-data']['tribulnation.node']
  installer = REPO / 'src/tribulnation/node/installer'
  shipped = {
    f.relative_to(installer.parent).as_posix()
    for g in globs
    for f in installer.parent.glob(g)
  }
  for f in installer.rglob('*'):
    if f.is_file():
      assert f.relative_to(installer.parent).as_posix() in shipped, f


def test_tn_is_declared_like_tribulnation_cli_declares_it():
  scripts = tomllib.loads((REPO / 'pyproject.toml').read_text())['project']['scripts']
  assert scripts['tn'] == 'tribulnation.cli:app'
  assert scripts['tn-node'] == 'tribulnation.node.cli:main'


# --- tn node install / uninstall -------------------------------------------------------


def test_root_runs_the_script_directly():
  argv = ['/bin/bash', '/x/install.sh', '--no-tailscale']
  assert cli.root_command(argv, euid=0, environ={'TS_AUTHKEY': 'k'}) == argv


def test_others_go_through_sudo_with_absolute_paths(monkeypatch: pytest.MonkeyPatch):
  monkeypatch.setattr('shutil.which', lambda name: f'/usr/bin/{name}')
  argv = ['/bin/bash', '/home/u/.local/share/uv/tools/x/install.sh', '--no-tailscale']
  assert cli.root_command(argv, euid=1000, environ={}) == ['/usr/bin/sudo', '--', *argv]
  keep = cli.root_command(
    argv,
    euid=1000,
    environ={'TS_AUTHKEY': 'tskey-x', 'TN_NODE_INDEX_URL': 'https://i/'},
  )
  assert keep == [
    '/usr/bin/sudo',
    '--preserve-env=TS_AUTHKEY,TN_NODE_INDEX_URL',
    '--',
    *argv,
  ]
  assert 'tskey-x' not in ' '.join(keep)


def test_without_sudo_it_says_to_run_as_root(
  monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
  monkeypatch.setattr('shutil.which', lambda name: None)
  with pytest.raises(SystemExit):
    cli.root_command(['bash', 'x'], euid=1000, environ={})
  assert 'root' in capsys.readouterr().err


@pytest.mark.parametrize(
  ('command', 'script'), [('install', 'install.sh'), ('uninstall', 'uninstall.sh')]
)
def test_commands_pass_their_options_to_the_bundled_script(
  monkeypatch: pytest.MonkeyPatch, command: str, script: str
):
  from click.testing import CliRunner

  calls: list[list[str]] = []

  def execv(path: str, argv: list[str]) -> None:
    calls.append(argv)
    raise SystemExit(0)

  monkeypatch.setattr('os.execv', execv)
  monkeypatch.setattr('os.geteuid', lambda: 1000)
  monkeypatch.setattr('shutil.which', lambda name: f'/usr/bin/{name}')
  args = [
    '--no-tailscale',
    '--origin',
    'https://a.example',
    '--engine-version',
    '0.14.1',
  ]
  r = CliRunner().invoke(cli.app, [command, *args])
  assert r.exit_code == 0, r.output
  assert calls == [
    ['/usr/bin/sudo', '--', '/usr/bin/bash', cli.installer_script(script), *args]
  ]
  # --help is the script's own and needs no sudo
  calls.clear()
  CliRunner().invoke(cli.app, [command, '--help'])
  assert calls == [['/usr/bin/bash', cli.installer_script(script), '--help']]


@not_root
def test_install_help_lists_the_installer_options():
  r = subprocess.run(
    ['bash', cli.installer_script('install.sh'), '--help'],
    capture_output=True,
    text=True,
    timeout=30,
    check=False,
  )
  assert r.returncode == 0
  assert 'tn node install' in r.stdout and '--no-tailscale' in r.stdout


# --- the one-line install.sh -----------------------------------------------------------


def run_bootstrap(
  script: str, *args: str, cwd: Path, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
  """Pipe `script` to bash like `curl ... | bash -s -- ARGS`."""
  base = {
    k: v for k, v in os.environ.items() if k not in ('TS_AUTHKEY', 'TN_NODE_INDEX_URL')
  }
  return subprocess.run(
    ['bash', '-s', '--', *args],
    input=script,
    cwd=cwd,
    capture_output=True,
    text=True,
    timeout=30,
    check=False,
    env={**base, **(env or {})},
  )


@not_root
def test_piped_bootstrap_needs_root(tmp_path: Path):
  r = run_bootstrap(BOOTSTRAP.read_text(), '--no-tailscale', cwd=tmp_path)
  assert r.returncode == 1
  assert 'run as root' in r.stderr


@not_root
def test_piped_bootstrap_help(tmp_path: Path):
  r = run_bootstrap(BOOTSTRAP.read_text(), '--help', cwd=tmp_path)
  assert r.returncode == 0
  assert 'sudo bash -s --' in r.stdout


@not_root
def test_piped_bootstrap_ignores_a_file_named_main(tmp_path: Path):
  """Piped, BASH_SOURCE[0] is "main": a checkout-like folder with such a file is ignored."""
  (tmp_path / 'main').write_text('')
  (tmp_path / 'pyproject.toml').write_text('')
  bundled = tmp_path / 'src/tribulnation/node/installer/install.sh'
  bundled.parent.mkdir(parents=True)
  bundled.write_text('echo took-the-checkout-path\n')
  r = run_bootstrap(BOOTSTRAP.read_text(), '--no-tailscale', cwd=tmp_path)
  assert 'took-the-checkout-path' not in r.stdout
  assert r.returncode == 1
  assert 'run as root (... | sudo bash)' in r.stderr


@not_root
def test_piped_bootstrap_help_is_an_exact_option(tmp_path: Path):
  # `-h` inside another word is not help; without root that is the root error
  r = run_bootstrap(
    BOOTSTRAP.read_text(), '--origin', 'https://a-h.example', cwd=tmp_path
  )
  assert r.returncode == 1
  assert 'run as root' in r.stderr


def test_bootstrap_as_root_leaves_help_to_the_installer():
  # As root, options (including --help) go unparsed to tn node install, so an option value
  # such as `--hostname -h` is not taken for help.
  text = BOOTSTRAP.read_text()
  assert 'case " $* "' not in text
  assert 'tn-node install "$@" </dev/null' in text


@not_root
def test_a_cut_short_download_runs_nothing(tmp_path: Path):
  """The script cut anywhere (at line ends and inside lines) does nothing."""
  text = BOOTSTRAP.read_text()
  call = '{ main "$@"; }\n'
  assert text.endswith('\n' + call)
  cuts = {i for i, c in enumerate(text) if c == '\n'} | set(range(0, len(text), 41))
  cuts |= set(range(len(text) - len(call), len(text) - 1))
  for n in sorted(cuts):
    if n == len(text) - 1:  # only the final newline missing: the whole script
      continue
    r = run_bootstrap(text[:n], '--no-tailscale', cwd=tmp_path)
    assert 'run as root' not in r.stderr, n
    assert r.stdout == '', n
  assert list(tmp_path.iterdir()) == []


@not_root
def test_bootstrap_in_a_checkout_runs_the_bundled_installer_with_the_checkout():
  r = subprocess.run(
    ['bash', str(BOOTSTRAP), '--node-source', '/nonexistent-dir', '--no-tailscale'],
    capture_output=True,
    text=True,
    timeout=30,
    check=False,
    env={k: v for k, v in os.environ.items() if k != 'TS_AUTHKEY'},
  )
  # The bundled installer got `--node-source <checkout>` first; the later flag wins and
  # is checked, which shows the arguments went through.
  assert r.returncode == 1
  assert 'no pyproject.toml in /nonexistent-dir' in r.stderr
  r = subprocess.run(
    ['bash', str(BOOTSTRAP), '--no-tailscale'],
    capture_output=True,
    text=True,
    timeout=30,
    check=False,
    env={k: v for k, v in os.environ.items() if k != 'TS_AUTHKEY'},
  )
  assert 'run as root (tn node install' in r.stderr
