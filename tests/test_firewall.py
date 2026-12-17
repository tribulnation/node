"""The engine firewall: lib/firewall.sh's ruleset, its write/load/remove helpers
with a fake nft, tn-firewall.service, and how install.sh and uninstall.sh use them."""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = (
  Path(__file__).resolve().parent.parent / 'src' / 'tribulnation' / 'node' / 'installer'
)
LIB = ROOT / 'lib' / 'firewall.sh'
INSTALL = (ROOT / 'install.sh').read_text()
UNINSTALL = (ROOT / 'uninstall.sh').read_text()
FW_UNIT = (ROOT / 'systemd' / 'tn-firewall.service').read_text()
ENGINE_UNIT = (ROOT / 'systemd' / 'tn-engine.service').read_text()

# A stand-in nft: one table in a state folder. `-c -f F` checks (exit $FAKE_NFT_CHECK_RC),
# `-f F` loads F as table inet tn_node (or fails with $FAKE_NFT_LOAD_RC), `list table T`
# prints T if loaded, `delete table T` removes it. Every call is logged.
FAKE_NFT = r"""#!/bin/bash
S="$FAKE_NFT_STATE"
echo "$*" >>"$S/calls"
key() { echo "$S/table.$1.$2"; }
case "$1" in
  -c) [[ "$2" == -f && -r "$3" ]] || exit 2; cp "$3" "$S/checked"; exit "${FAKE_NFT_CHECK_RC:-0}" ;;
  -f) [[ -r "$2" ]] || exit 1; [[ "${FAKE_NFT_LOAD_RC:-0}" == 0 ]] || exit "$FAKE_NFT_LOAD_RC"
      cp "$2" "$(key inet tn_node)"; exit 0 ;;
  list) [[ "$2" == table && -f "$(key "$3" "$4")" ]] || { echo "No such file or directory" >&2; exit 1; }
        cat "$(key "$3" "$4")"; exit 0 ;;
  delete) [[ "$2" == table && -f "$(key "$3" "$4")" ]] || exit 1; rm -f "$(key "$3" "$4")"; exit 0 ;;
  add) [[ "$2" == table ]] && echo "table $3 $4 {}" >"$(key "$3" "$4")"; exit 0 ;;
esac
exit 1
"""


@pytest.fixture
def nft(tmp_path: Path) -> Path:
  state = tmp_path / 'nft'
  state.mkdir()
  fake = tmp_path / 'fake-nft'
  fake.write_text(FAKE_NFT)
  fake.chmod(0o755)
  return state


def sh(
  script: str, state: Path | None = None, env: dict | None = None
) -> subprocess.CompletedProcess:
  full_env = {'PATH': '/usr/bin:/bin'}
  if state is not None:
    full_env |= {'NFT': str(state.parent / 'fake-nft'), 'FAKE_NFT_STATE': str(state)}
  full_env |= env or {}
  return subprocess.run(
    ['bash', '-c', f'set -euo pipefail\n. {LIB}\n{script}'],
    env=full_env,
    capture_output=True,
    text=True,
    timeout=30,
    check=False,
  )


def render(uid='998', gid='997', port='312') -> str:
  r = sh(f'tn_fw_render {uid} {gid} {port}')
  assert r.returncode == 0, r.stderr
  return r.stdout


def calls(state: Path) -> list[str]:
  f = state / 'calls'
  return f.read_text().splitlines() if f.exists() else []


# --- the ruleset --------------------------------------------------------------------------


def test_ruleset_lets_only_user_or_group_tn_node_reach_the_engine_port():
  text = render()
  rules = [line.strip() for line in text.splitlines() if 'reject' in line]
  assert rules == [
    (
      'oifname "lo" tcp dport 312 meta skuid != 998 meta skgid != 997 counter reject with '
      'tcp reset comment "tn-engine: only user or group tn-node"'
    ),
    (
      'iifname != "lo" tcp dport 312 counter reject with tcp reset '
      'comment "tn-engine: loopback only"'
    ),
  ]
  assert 'type filter hook output priority filter; policy accept;' in text
  assert 'type filter hook input priority filter; policy accept;' in text
  assert 'policy drop' not in text  # nothing else on the machine is affected


def test_ruleset_replaces_only_its_own_table_in_one_transaction():
  text = render()
  body = [line for line in text.splitlines() if line and not line.startswith('#')]
  # make sure it exists, delete it, make it again: one `nft -f` batch, rerun-safe
  assert body[:3] == [
    'table inet tn_node',
    'delete table inet tn_node',
    'table inet tn_node {',
  ]
  assert 'flush' not in text
  assert set(re.findall(r'\btable (\w+ \w+)', text)) == {'inet tn_node'}
  assert not re.search(
    r'\b(ip|ip6|arp|bridge|netdev) filter\b|ts-|ufw|docker', text, re.IGNORECASE
  )


def test_ruleset_does_not_let_root_through():
  # tailscaled (root) in userspace-networking mode dials a tailnet peer's
  # connection on to 127.0.0.1:<port>; uid 0 must not be a way in. Only tn-node's uid and
  # gid are exempt (tn-ctl is root with Group=tn-node), never 0.
  text = render()
  rule = next(line for line in text.splitlines() if 'oifname "lo"' in line)
  exempt = re.findall(r'meta sk(uid|gid) != (\S+)', rule)
  assert exempt == [('uid', '998'), ('gid', '997')]
  assert '{' not in rule and ' 0,' not in rule and '!= 0' not in rule


def test_ruleset_takes_the_uid_gid_and_port_it_is_given():
  text = render('1234', '1235', '4000')
  assert 'meta skuid != 1234 meta skgid != 1235' in text and 'tcp dport 4000' in text
  assert '312 ' not in text and '998' not in text and '997' not in text


@pytest.mark.parametrize(
  'uid,gid,port',
  [
    ('0', '997', '312'),
    ('', '997', '312'),
    ('x', '997', '312'),
    ('998', '0', '312'),  # group root would let every root daemon through
    ('998', '', '312'),
    ('998', '9a', '312'),
    ('998', '997', '0'),
    ('998', '997', '70000'),
    ('998', '997', '31a'),
    ('998;', '997', '312'),
  ],
)
def test_ruleset_refuses_a_bad_uid_gid_or_port(uid, gid, port):
  r = sh(f'tn_fw_render "{uid}" "{gid}" "{port}"')
  assert r.returncode != 0 and r.stdout == ''


# --- write, loaded, remove (fake nft) -------------------------------------------------------


def test_write_checks_with_nft_then_replaces_the_file(nft, tmp_path):
  f = tmp_path / 'etc' / 'nft' / 'tn-node.nft'
  r = sh(f'tn_fw_write {f} 998 997 312', nft)
  assert r.returncode == 0, r.stderr
  assert f.read_text() == render()
  assert oct(f.stat().st_mode & 0o777) == '0o644'
  assert oct(f.parent.stat().st_mode & 0o777) == '0o755'
  assert (nft / 'checked').read_text() == render()
  assert [c.split()[:2] for c in calls(nft)] == [['-c', '-f']]
  assert list(f.parent.iterdir()) == [f]  # no temp file left


def test_write_leaves_the_old_file_when_nft_refuses_the_new_one(nft, tmp_path):
  f = tmp_path / 'tn-node.nft'
  f.write_text('old\n')
  r = sh(f'tn_fw_write {f} 998 997 312', nft, {'FAKE_NFT_CHECK_RC': '1'})
  assert r.returncode != 0
  assert f.read_text() == 'old\n'
  assert sorted(p.name for p in tmp_path.iterdir()) == [
    'fake-nft',
    'nft',
    'tn-node.nft',
  ]


def test_write_refuses_a_bad_uid_without_calling_nft(nft, tmp_path):
  f = tmp_path / 'tn-node.nft'
  assert sh(f'tn_fw_write {f} 0 997 312', nft).returncode != 0
  assert not f.exists() and calls(nft) == []


def test_loaded_is_true_only_for_the_table_with_the_engine_rule(nft, tmp_path):
  f = tmp_path / 'tn-node.nft'
  assert sh('tn_fw_loaded 312', nft).returncode == 1  # nothing loaded
  sh(f'tn_fw_write {f} 998 997 312 && "$NFT" -f {f}', nft)
  assert sh('tn_fw_loaded 312', nft).returncode == 0
  assert sh('tn_fw_loaded 4000', nft).returncode == 1  # another port: not ours
  # nft may print the owner as names
  (nft / 'table.inet.tn_node').write_text(
    'oifname "lo" tcp dport 312 meta skuid != "tn-node" meta skgid != "tn-node" counter '
    'packets 0 bytes 0 reject with tcp reset\n'
  )
  assert sh('tn_fw_loaded 312', nft).returncode == 0
  # an older rule that let root through does not count as loaded
  (nft / 'table.inet.tn_node').write_text(
    'oifname "lo" tcp dport 312 meta skuid != { 0, 998 } counter reject with tcp reset\n'
  )
  assert sh('tn_fw_loaded 312', nft).returncode == 1
  (nft / 'table.inet.tn_node').write_text('table inet tn_node {\n}\n')  # emptied
  assert sh('tn_fw_loaded 312', nft).returncode == 1


def test_load_twice_leaves_one_table(nft, tmp_path):
  f = tmp_path / 'tn-node.nft'
  sh(f'tn_fw_write {f} 998 997 312 && "$NFT" -f {f} && "$NFT" -f {f}', nft)
  assert [p.name for p in nft.glob('table.*')] == ['table.inet.tn_node']


def test_remove_deletes_only_its_table(nft, tmp_path):
  f = tmp_path / 'tn-node.nft'
  r = sh(
    f'tn_fw_write {f} 998 997 312 && "$NFT" -f {f} && "$NFT" add table inet tn_dummy && '
    '"$NFT" add table ip filter && tn_fw_remove',
    nft,
  )
  assert r.returncode == 0, r.stderr
  assert sorted(p.name for p in nft.glob('table.*')) == [
    'table.inet.tn_dummy',
    'table.ip.filter',
  ]
  deletes = [c for c in calls(nft) if c.startswith('delete')]
  assert deletes == ['delete table inet tn_node']


def test_remove_is_quiet_without_the_table_or_without_nft(nft, tmp_path):
  r = sh('tn_fw_remove', nft)
  assert r.returncode == 0 and not [c for c in calls(nft) if c.startswith('delete')]
  r = sh('tn_fw_remove', env={'NFT': str(tmp_path / 'no-such-nft')})
  assert r.returncode == 0, r.stderr


# --- tn-firewall.service and tn-engine.service ---------------------------------------------


def _directives(text: str) -> dict[str, list[str]]:
  out: dict[str, list[str]] = {}
  for line in text.splitlines():
    if '=' in line and not line.startswith('#'):
      k, _, v = line.partition('=')
      out.setdefault(k.strip(), []).append(v.strip())
  return out


def test_firewall_unit_loads_the_file_once_and_stays_active():
  d = _directives(FW_UNIT)
  assert d['Type'] == ['oneshot'] and d['RemainAfterExit'] == ['yes']
  assert d['ExecStart'] == ['/usr/sbin/nft -f /etc/tn-node/nft/tn-node.nft']
  assert d['ExecReload'] == ['/usr/sbin/nft -f /etc/tn-node/nft/tn-node.nft']
  assert d['ExecStop'] == ['-/usr/sbin/nft delete table inet tn_node']
  assert 'tn-engine.service' in d['Before'][0].split()
  assert 'nftables.service' in d['After'][0].split()  # after a "flush ruleset" at boot
  assert d['WantedBy'] == ['multi-user.target']
  assert d['CapabilityBoundingSet'] == ['CAP_NET_ADMIN']
  assert 'flush' not in ' '.join(v for vs in d.values() for v in vs)


def test_firewall_unit_follows_nftables_service():
  # a restart of nftables.service (a package upgrade does try-restart) runs
  # "flush ruleset"; this unit then restarts after it (and the engine with it) and a reload
  # of nftables reloads it, so the table is not silently gone
  d = _directives(FW_UNIT)
  assert d['PartOf'] == ['nftables.service']
  assert d['ReloadPropagatedFrom'] == ['nftables.service']


def test_firewall_unit_and_lib_agree_on_the_file_and_table():
  r = sh('echo "$TN_FW_FILE|$TN_FW_TABLE|$NFT"')
  assert r.stdout.strip() == '/etc/tn-node/nft/tn-node.nft|inet tn_node|/usr/sbin/nft'


def test_engine_requires_the_firewall():
  d = _directives(ENGINE_UNIT)
  assert 'tn-firewall.service' in d['Requires'][0].split()
  assert 'tn-firewall.service' in ' '.join(d['After']).split()


# --- the engine port: below 1024, so no local user can take it ----------------------------


def _install_var(name: str) -> str:
  m = re.search(rf'^{name}=(\S+)$', INSTALL, re.MULTILINE)
  assert m, name
  return m.group(1)


def test_engine_port_is_one_only_root_can_bind():
  port = int(_install_var('ENGINE_PORT'))
  assert 0 < port < 1024
  assert _install_var('OLD_ENGINE_PORT') == '3121'
  assert 'port = $ENGINE_PORT' in INSTALL  # a new engine.toml
  assert (
    'engine_url = "http://127.0.0.1:$ENGINE_PORT"' in INSTALL
  )  # node.toml, every run
  from tribulnation.node.config import Config

  assert Config().engine_url == f'http://127.0.0.1:{port}'


def test_engine_may_bind_the_low_port_and_nothing_more():
  d = _directives(ENGINE_UNIT)
  assert d['CapabilityBoundingSet'] == ['CAP_NET_BIND_SERVICE']
  assert d['AmbientCapabilities'] == ['CAP_NET_BIND_SERVICE']
  assert d['NoNewPrivileges'] == ['yes'] and d['User'] == ['tn-engine']


ENGINE_TOML = """# Tribulnation engine config.

[daemon]
host = "127.0.0.1"
port = 3121
socket = "/run/tn-engine/gateway.sock"

[accounts.x]
venue = "dydx"
port = 3121
"""


def _toml_sh(tmp_path: Path, body: str) -> subprocess.CompletedProcess:
  script = _install_fn('engine_toml_port') + _install_fn('engine_toml_set_port') + body
  return subprocess.run(
    ['/bin/bash', '-c', f'set -euo pipefail\ncd {tmp_path}\n{script}'],
    capture_output=True,
    text=True,
    timeout=30,
    check=False,
  )


def test_engine_toml_port_reads_only_the_daemon_section(tmp_path):
  (tmp_path / 'a.toml').write_text(ENGINE_TOML)
  (tmp_path / 'b.toml').write_text(
    '[accounts.x]\nport = 9\n[daemon]\nport = 312 # moved\n'
  )
  (tmp_path / 'c.toml').write_text('[daemon]\nhost = "127.0.0.1"\n[other]\nport = 9\n')
  r = _toml_sh(
    tmp_path,
    'echo "a=$(engine_toml_port a.toml) b=$(engine_toml_port b.toml) c=$(engine_toml_port c.toml)"',
  )
  assert r.stdout.strip() == 'a=3121 b=312 c=', r.stderr


def test_engine_toml_set_port_moves_only_the_daemon_port(tmp_path):
  f = tmp_path / 'engine.toml'
  f.write_text(ENGINE_TOML)
  f.chmod(0o600)
  r = _toml_sh(
    tmp_path,
    'engine_toml_set_port engine.toml 3121 312 && engine_toml_port engine.toml',
  )
  assert r.returncode == 0 and r.stdout.strip() == '312', r.stderr
  assert f.read_text() == ENGINE_TOML.replace(
    'host = "127.0.0.1"\nport = 3121', 'host = "127.0.0.1"\nport = 312'
  )
  assert f.read_text().count('port = 3121') == 1  # the account's own key is left alone
  assert oct(f.stat().st_mode & 0o777) == '0o600'
  assert sorted(p.name for p in tmp_path.iterdir()) == ['engine.toml']  # no temp file


def test_install_moves_an_old_engine_toml_and_restarts_the_engine():
  cfg = INSTALL[INSTALL.index('step "Writing configuration"') :]
  cfg = cfg[: cfg.index('step "Installing the engine firewall')]
  assert (
    'engine_toml_set_port "$ENGINE_HOME/engine.toml" "$OLD_ENGINE_PORT" "$ENGINE_PORT"'
    in cfg
  )
  assert 'ENGINE_PORT_MOVED=1' in cfg
  # any other port stops the install: tn-node and the firewall would point elsewhere
  assert (
    '[[ "$port_now" == "$ENGINE_PORT" ]] ||' in cfg
    and 'die "$ENGINE_HOME/engine.toml' in cfg
  )
  assert 'ip_unprivileged_port_start' in cfg
  start = INSTALL[INSTALL.index('step "Starting tn-engine and tn-node') :]
  assert (
    'if [[ "$previous" != "$engine_venv" || $ENGINE_PORT_MOVED -eq 1 ]]; then' in start
  )


# --- install.sh and uninstall.sh ------------------------------------------------------------


def test_install_sources_the_lib_and_counts_the_new_step():
  assert '. "$INSTALLER_DIR/lib/firewall.sh"' in INSTALL
  assert 'step "Installing the engine firewall' in INSTALL


def test_install_writes_the_ruleset_before_the_units_and_loads_it_before_the_engine():
  write = INSTALL.index('tn_fw_write "$TN_FW_FILE"')
  units = INSTALL.index('step "Installing systemd units')
  assert write < units
  assert 'tn-firewall.service' in INSTALL[units : INSTALL.index('done', units)]
  load = INSTALL.index('systemctl reload-or-restart tn-firewall')
  engine = INSTALL.index('run "restarting tn-engine…"')
  assert units < load < engine
  assert 'tn_fw_loaded "$ENGINE_PORT" ||' in INSTALL[load:engine]
  assert 'systemctl enable -q tn-firewall' in INSTALL[units:engine]


def test_install_uses_tn_nodes_uid_and_the_engine_port():
  assert (
    'tn_fw_write "$TN_FW_FILE" "$(id -u tn-node)" "$(id -g tn-node)" "$ENGINE_PORT"'
    in INSTALL
  )


def test_install_and_uninstall_use_the_units_nft():
  # an NFT from the environment must not make install check or load with
  # another binary than tn-firewall.service (/usr/sbin/nft)
  for text in (INSTALL, UNINSTALL):
    assert text.index('unset NFT') < text.index('. "$INSTALLER_DIR/lib/firewall.sh"')


def test_install_stops_if_tn_firewall_cannot_be_enabled():
  assert 'systemctl enable -q tn-firewall || die' in INSTALL


def test_install_base_packages_without_apt_name_what_to_install(tmp_path):
  # without apt-get the base-packages step used to stop with
  # "apt-get update failed (network?)"; now it says what to install, nftables included
  block = INSTALL[INSTALL.index('if missing curl ca-certificates nftables; then') :]
  block = block[: block.index('\nfi\n') + 4]
  bin_dir = tmp_path / 'bin'
  bin_dir.mkdir()
  script = (
    'die() { echo "Error: $*" >&2; exit 1; }\nsay() { echo "$*"; }\n'
    'missing() { return 0; }\napt_get() { echo CALLED; }\n' + block
  )
  r = subprocess.run(
    ['/bin/bash', '-c', script],
    env={'PATH': str(bin_dir)},
    capture_output=True,
    text=True,
    timeout=30,
    check=False,
  )
  assert r.returncode == 1 and 'CALLED' not in r.stdout
  assert 'no apt-get' in r.stderr and 'nftables' in r.stderr


def _install_fn(name: str) -> str:
  fn = INSTALL[INSTALL.index(f'{name}() {{') :]
  return fn[: fn.index('\n}\n') + 3]


def _need_nft(tmp_path: Path, have_nft: bool, have_apt: bool, apt_ok: bool = True):
  bin_dir = tmp_path / 'bin'
  bin_dir.mkdir()
  nft = tmp_path / 'sbin-nft'
  if have_nft:
    nft.write_text('#!/bin/sh\nexit 0\n')
    nft.chmod(0o755)
  log = tmp_path / 'log'
  if have_apt:
    (bin_dir / 'apt-get').write_text('#!/bin/sh\n')
    (bin_dir / 'apt-get').chmod(0o755)
  script = (
    f'NFT={nft}\n'
    'die() { echo "Error: $*" >&2; exit 1; }\n'
    'say() { echo "$*"; }\n'
    f'apt_get() {{ echo "apt_get $*" >>{log}; '
    + (
      f'printf "#!/bin/sh\\nexit 0\\n" >{nft}; chmod 755 {nft}; '
      if apt_ok
      else 'return 1; '
    )
    + '}\n'
    + _install_fn('fw_need_nft')
    + 'fw_need_nft\necho READY\n'
  )
  r = subprocess.run(
    ['/bin/bash', '-c', script],
    # without apt: nothing but the fakes on PATH (the host's own apt-get must not count)
    env={'PATH': f'{bin_dir}:/usr/bin:/bin' if have_apt else str(bin_dir)},
    capture_output=True,
    text=True,
    timeout=30,
    check=False,
  )
  return r, (log.read_text().splitlines() if log.exists() else [])


def test_install_keeps_an_installed_nft(tmp_path):
  r, apt = _need_nft(tmp_path, have_nft=True, have_apt=True)
  assert r.returncode == 0 and 'READY' in r.stdout and apt == []


def test_install_installs_nftables_when_nft_is_missing(tmp_path):
  r, apt = _need_nft(tmp_path, have_nft=False, have_apt=True)
  assert r.returncode == 0 and 'READY' in r.stdout, r.stderr
  assert apt == ['apt_get update', 'apt_get install -y nftables']


def test_install_stops_when_nftables_does_not_install(tmp_path):
  r, _apt = _need_nft(tmp_path, have_nft=False, have_apt=True, apt_ok=False)
  assert r.returncode == 1 and 'READY' not in r.stdout
  assert 'nftables' in r.stderr and 'tn-engine' in r.stderr


def test_install_stops_with_a_clear_error_without_apt(tmp_path):
  r, apt = _need_nft(tmp_path, have_nft=False, have_apt=False)
  assert r.returncode == 1 and apt == []
  assert 'install nftables' in r.stderr


def test_uninstall_stops_the_firewall_after_the_engine_and_deletes_the_table():
  assert '. "$INSTALLER_DIR/lib/firewall.sh"' in UNINSTALL
  units = (
    UNINSTALL[UNINSTALL.index('for unit in') :]
    .split('\n', 1)[0]
    .replace(';', ' ')
    .split()
  )
  assert units.index('tn-firewall.service') > units.index('tn-engine.service')
  loop_end = UNINSTALL.index('done', UNINSTALL.index('for unit in'))
  remove = UNINSTALL.index('tn_fw_remove')
  assert remove > loop_end
  # with or without --purge: before the --purge branch
  assert remove < UNINSTALL.index('if [[ $PURGE -eq 1 ]]')


def test_uninstall_block_removes_only_its_table(nft, tmp_path):
  block = UNINSTALL[UNINSTALL.index('# The engine firewall') :]
  block = block[: block.index('\n\n')]
  assert block.count('TN_FW_FILE') == 1  # the only path it deletes, redirected below
  etc = tmp_path / 'etc-nft'
  etc.mkdir()
  (etc / 'tn-node.nft').write_text('x')
  r = sh(
    f'TN_FW_FILE={etc}/tn-node.nft; "$NFT" add table inet tn_dummy; '
    f'"$NFT" -f /dev/null; {block}',
    nft,
  )
  assert r.returncode == 0, r.stderr
  assert [p.name for p in nft.glob('table.*')] == ['table.inet.tn_dummy']
  assert not etc.exists()
