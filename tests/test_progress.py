"""The installer's lib/progress.sh: the apt lock wait and the step output, without root or apt."""

import os
import pty
import re
import select
import subprocess
import sys
import time
from pathlib import Path

import pytest

LIB = (
  Path(__file__).resolve().parent.parent
  / 'src/tribulnation/node/installer/lib/progress.sh'
)
NO_PROCS = 'tn-progress-test-no-such-process-7f3a'

HOLD_LOCK = """
import fcntl, sys, time
f = open(sys.argv[1], 'w')
fcntl.lockf(f, fcntl.LOCK_EX)   # a POSIX lock, like apt/dpkg take
print('locked', flush=True)
time.sleep(float(sys.argv[2]))
"""


def bash(script: str, tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
  full = {
    **os.environ,
    'TN_LOG': str(tmp_path / 'install.log'),
    'TN_TICK': '1',
    'TN_APT_LOCKS': str(tmp_path / 'lock-frontend'),
    'TN_APT_PROCS': NO_PROCS,
    **env,
  }
  return subprocess.run(
    ['bash', '-c', f'set -euo pipefail; . {LIB}; {script}'],
    check=False,
    capture_output=True,
    text=True,
    timeout=60,
    env=full,
  )


def hold_lock(path: Path, seconds: float) -> subprocess.Popen[str]:
  path.touch()
  p = subprocess.Popen(
    [sys.executable, '-c', HOLD_LOCK, str(path), str(seconds)],
    stdout=subprocess.PIPE,
    text=True,
  )
  assert p.stdout is not None and p.stdout.readline().strip() == 'locked'
  return p


def test_apt_free(tmp_path: Path):
  (tmp_path / 'lock-frontend').touch()
  r = bash('apt_busy && echo BUSY || echo FREE', tmp_path)
  assert r.stdout.strip() == 'FREE'


def test_apt_lock_held_is_detected(tmp_path: Path):
  holder = hold_lock(tmp_path / 'lock-frontend', 20)
  try:
    r = bash('apt_busy && echo BUSY || echo FREE', tmp_path)
    assert 'BUSY' in r.stdout
    assert f'{holder.pid}:' in r.stdout  # names the process that holds it
  finally:
    holder.kill()
    holder.wait()


def test_apt_job_process_is_detected(tmp_path: Path):
  (tmp_path / 'lock-frontend').touch()
  tag = 'tn-progress-test-fake-apt-job'
  job = subprocess.Popen(['bash', '-c', 'sleep 20; true', tag])
  try:
    time.sleep(0.2)
    r = bash('apt_busy && echo BUSY || echo FREE', tmp_path, TN_APT_PROCS=tag)
    assert 'BUSY' in r.stdout
  finally:
    job.kill()
    job.wait()


@pytest.mark.parametrize(
  'cmdline,busy',
  [
    ('/usr/bin/python3 /usr/bin/unattended-upgrade', True),
    ('/usr/bin/python3 /usr/bin/unattended-upgrade --download-only', True),
    ('/bin/sh /usr/lib/apt/apt.systemd.daily update', True),
    ('/bin/sh /usr/lib/apt/apt.systemd.daily lock_is_held install', True),
    # idles all day on Ubuntu: must not count as busy
    (
      '/usr/bin/python3 /usr/share/unattended-upgrades/unattended-upgrade-shutdown --wait-for-signal',
      False,
    ),
  ],
)
def test_default_apt_job_pattern(cmdline: str, busy: bool):
  out = subprocess.run(
    ['bash', '-c', f'. {LIB}; printf %s "$TN_APT_PROCS"'],
    check=True,
    capture_output=True,
    text=True,
    env={**os.environ, 'TN_APT_PROCS': ''},
  )
  # an empty TN_APT_PROCS falls back to the default pattern
  r = subprocess.run(
    ['grep', '-qE', '--', out.stdout, '-'], check=False, input=cmdline, text=True
  )
  assert (r.returncode == 0) is busy


def test_wait_for_apt_ticks_then_continues_without_a_tty(tmp_path: Path):
  holder = hold_lock(tmp_path / 'lock-frontend', 3.5)
  try:
    r = bash(
      'progress_init 1; step "Installing base packages"; wait_for_apt; echo AFTER >&3',
      tmp_path,
    )
  finally:
    holder.wait()
  assert r.returncode == 0, r.stderr
  out = r.stdout
  assert '\r' not in out and '\033' not in out
  lines = out.splitlines()
  assert '[1/1] Installing base packages' in lines
  waits = [x for x in lines if "Waiting for Ubuntu's automatic updates to finish" in x]
  # the first line at once, then one per tick; under load a tick can slip by a second
  assert len(waits) >= 2, waits
  assert any(re.search(r' [1-4] s$', x.rstrip()) for x in waits), waits
  assert "Ubuntu's automatic updates are done" in out
  assert lines[-1] == 'AFTER'
  log = (tmp_path / 'install.log').read_text()
  assert 'apt is busy:' in log  # what held the lock, for the log


def test_wait_for_apt_gives_up_with_what_to_check(tmp_path: Path):
  holder = hold_lock(tmp_path / 'lock-frontend', 20)
  try:
    r = bash(
      'progress_init 1; wait_for_apt && echo WAITED || echo GAVEUP >&3',
      tmp_path,
      TN_APT_WAIT_MAX='2',
    )
  finally:
    holder.kill()
    holder.wait()
  assert 'GAVEUP' in r.stdout
  assert 'still hold apt' in r.stderr
  assert 'systemctl status apt-daily.service' in r.stderr


def test_steps_without_a_tty_are_plain_numbered_lines(tmp_path: Path):
  script = """
    progress_init 2
    step "Installing the engine"
    work() { for i in 1 2 3; do echo "Downloading pkg-$i"; sleep 1; done; }
    run "installing…" work
    step "Writing configuration"
    step_close
  """
  r = bash(script, tmp_path)
  assert r.returncode == 0, r.stderr
  out = r.stdout
  assert '\r' not in out and '\033' not in out
  lines = [x for x in out.splitlines() if x]
  assert lines[0] == '[1/2] Installing the engine'
  ticks = [x for x in lines if 'installing…' in x]
  assert ticks and all(
    'Downloading pkg-' in x for x in ticks
  )  # latest output line shown
  assert any(x.strip().startswith('done in ') for x in lines[1:-2])
  assert lines[-2] == '[2/2] Writing configuration'
  assert lines[-1].strip() == 'done in 0 s'
  log = (tmp_path / 'install.log').read_text()
  assert 'Downloading pkg-3' in log and '[2/2] Writing configuration' in log
  assert 'Downloading pkg-' not in out.split('[2/2]')[1]


def test_run_returns_the_command_status(tmp_path: Path):
  r = bash(
    'progress_init 1; run "x" false && echo OK >&3 || echo "FAILED $?" >&3', tmp_path
  )
  assert r.stdout.strip().endswith('FAILED 1')


def test_auth_keys_are_masked_in_the_live_line(tmp_path: Path):
  key = 'tskey-auth-kTEST1CNTRL-NotARealKey0123'
  r = bash(f'progress_init 1; run "x" bash -c "echo using {key}; sleep 1.5"', tmp_path)
  assert key not in r.stdout
  assert 'tskey-[redacted]' in r.stdout


def test_on_a_terminal_the_line_updates_in_place(tmp_path: Path):
  pid, fd = pty.fork()
  if pid == 0:
    os.environ.update(TN_LOG=str(tmp_path / 'install.log'), TN_TICK='1', COLUMNS='100')
    os.execvp(
      'bash',
      [
        'bash',
        '-c',
        f'. {LIB}; progress_init 1; step "Engine"; run "installing…" sleep 1.5; step_close',
      ],
    )
  out = b''
  deadline = time.time() + 20
  while time.time() < deadline:
    if select.select([fd], [], [], 0.5)[0]:
      try:
        chunk = os.read(fd, 4096)
      except OSError:
        break
      if not chunk:
        break
      out += chunk
  os.waitpid(pid, 0)
  text = out.decode()
  assert '\r\033[K      installing… 1 s' in text
  assert 'done in' in text


def test_live_line_shows_only_the_commands_own_output(tmp_path: Path):
  r = bash('progress_init 1; step "Engine"; run "installing…" sleep 1.5', tmp_path)
  ticks = [x for x in r.stdout.splitlines() if 'installing…' in x]
  # When the tick lands depends on load and on where the whole-second boundary falls, so
  # allow 1-3 ticks of 0-3 s. What matters: no detail after the time (the step header the
  # log got before the command is not the command's output).
  assert 1 <= len(ticks) <= 3, ticks
  for tick in ticks:
    assert re.fullmatch(r'      installing… [0-3] s', tick), ticks


def test_short_commands_in_a_row_are_not_silent_either(tmp_path: Path):
  script = 'progress_init 1; step "Tailscale"; for i in 1 2 3 4; do run "part $i…" sleep 0.7; done'
  r = bash(script, tmp_path)
  assert r.returncode == 0, r.stderr
  assert any(
    'part ' in x for x in r.stdout.splitlines()
  )  # 2.8 s of commands, TN_TICK=1
