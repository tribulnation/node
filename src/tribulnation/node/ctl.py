"""tn-ctl: the root helper that applies account changes and restarts the engine.

tn-node itself has no privileges: it cannot read or write the engine's files and cannot
run ``systemctl``. To change accounts or restart the engine it drops a small JSON request
into its own state directory (``/var/lib/tn-node/requests``). A systemd path unit
(``tn-ctl.path``) sees the file and starts this helper (``tn-ctl.service``, a sandboxed
oneshot running as root), which:

1. takes each request file (a regular file owned by ``tn-node``, at most 64 KiB, opened
   without following links) and deletes it at once;
2. validates it field by field (``accounts.py``) and performs one of a fixed set of
   operations: ``generate``, ``put``, ``delete`` (stage a change), ``apply`` (apply every
   staged change in one restart; ``restart`` restarts even with nothing staged),
   ``discard`` (drop every staged change), ``refresh``;
3. writes the answer to ``/var/lib/tn-ctl/results/<id>.json`` (root-owned, readable by
   the ``tn-node`` group; public data only) and refreshes ``accounts.json``, the public list
   tn-node serves.

Account changes are staged in ``pending.json`` (root, 0600): the full wanted set. What the
engine runs on is ``applied.json`` (root, 0600; it keeps the secrets so ``discard`` can go
back to it). The engine's files only change on ``apply``: the helper backs up
``engine.toml`` and ``/etc/tn-engine/credentials.env`` (root:tn-engine 0640, loaded by
tn-engine.service), writes the managed blocks, restarts ``tn-engine`` once, and waits until
the engine is healthy. If it is not, the backup goes back, the engine is restarted on it and
the changes stay staged. If it is, the new files replace the backup, so the keys of a
deleted (or replaced) account do not outlive the restart that removed them.

Older nodes kept the secrets in ``/var/lib/tn-engine/.env``, which the engine also loads
(``load_dotenv``). :meth:`Ctl.migrate` (install.sh, and before every apply) moves its
content into ``credentials.env`` and empties it, so a deleted key cannot linger there.
"""

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import pwd
import re
import stat
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing_extensions import Any

from . import accounts as acc
from .accounts import Invalid, Values, Venue

log = logging.getLogger('tn-ctl')

MAX_REQUEST = 64 * 1024
ID_RE = re.compile(r'^[0-9a-f]{32}$')
OPS = {'generate', 'put', 'delete', 'apply', 'restart', 'discard', 'refresh'}
CREDENTIALS_MODE = 0o640
DOTENV_NOTE = (
  '# Not used for secrets any more: tn-engine.service loads /etc/tn-engine/credentials.env.\n'
  '# tn-ctl moved what was here into that file; keep this file empty.\n'
)
RESULT_TTL_S = 900


@dataclass(frozen=True)
class Owner:
  uid: int
  gid: int

  @classmethod
  def of(cls, user: str | None) -> 'Owner | None':
    if user is None:
      return None
    pw = pwd.getpwnam(user)
    return cls(pw.pw_uid, pw.pw_gid)


def read_nofollow(path: Path, limit: int = 4 * 2**20) -> str:
  """A regular file's text, refusing links and oversized files."""
  fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
  try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
      raise OSError(f'{path.name}: not a regular file or too large')
    with os.fdopen(fd, 'rb', closefd=False) as f:
      return f.read(limit + 1).decode()
  finally:
    os.close(fd)


def write_atomic(path: Path, data: str, mode: int, owner: Owner | None = None) -> None:
  """Write via a fresh temporary file in the same directory, fsync, rename, fsync dir."""
  tmp = path.with_name(f'.{path.name}.{os.urandom(6).hex()}.tmp')
  fd = os.open(
    tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode
  )
  try:
    os.fchmod(fd, mode)
    if owner is not None:
      os.fchown(fd, owner.uid, owner.gid)
    os.write(fd, data.encode())
    os.fsync(fd)
  except BaseException:
    os.close(fd)
    with contextlib.suppress(OSError):
      os.unlink(tmp)
    raise
  os.close(fd)
  os.replace(tmp, path)
  dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
  try:
    os.fsync(dfd)
  finally:
    os.close(dfd)


def fingerprint(record: dict[str, Any]) -> str:
  keep = {k: record[k] for k in ('venue', 'public', 'secrets')}
  return hashlib.sha256(json.dumps(keep, sort_keys=True).encode()).hexdigest()


def _now_iso() -> str:
  return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


@dataclass
class EngineControl:
  """Restarts the engine, tells whether it came up healthy, and which connectors it has."""

  engine_url: str
  unit: str = 'tn-engine'
  engine_python: str = '/opt/tn/engine/bin/python'
  health_timeout: float = 90.0
  settle: float = 3.0
  """Seconds the engine must stay healthy after it first answers."""
  sleep: Callable[[float], None] = time.sleep

  def restart(self) -> None:
    subprocess.run(
      ['systemctl', 'reset-failed', self.unit], capture_output=True, check=False
    )
    r = subprocess.run(
      ['systemctl', 'restart', self.unit],
      capture_output=True,
      text=True,
      timeout=180,
      check=False,
    )
    if r.returncode != 0:
      raise RuntimeError(f'systemctl restart {self.unit} failed (exit {r.returncode})')

  def healthy(self) -> bool:
    import httpx

    try:
      h = httpx.get(self.engine_url + '/api/health', timeout=3)
      return h.status_code == 200 and h.json().get('status') == 'ok'
    except (httpx.HTTPError, ValueError, AttributeError):
      return False

  def wait_healthy(self) -> str | None:
    """None once the engine answers healthy, and still does a few seconds later.

    The engine checks every account at start and exits if one is incomplete (fail-fast),
    so a healthy engine has loaded the config it was started on.
    """
    deadline = time.monotonic() + self.health_timeout
    while time.monotonic() < deadline:
      if self.healthy():
        self.sleep(self.settle)
        if self.healthy():
          return None
      self.sleep(1.0)
    return (
      f'the engine did not come up healthy within {self.health_timeout:.0f} s '
      f'(see journalctl -u {self.unit})'
    )

  def connectors(self) -> set[str] | None:
    """Venue families whose SDK connector the engine has (``tribulnation.<family>``).

    None when it cannot tell (then nothing is refused for it).
    """
    families = sorted({v.family for v in acc.VENUES.values()})
    code = (
      'import importlib.util, sys; '
      'print(",".join(f for f in sys.argv[1:] if importlib.util.find_spec("tribulnation." + f)))'
    )
    try:
      r = subprocess.run(
        [self.engine_python, '-I', '-c', code, *families],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
      )
    except (OSError, subprocess.TimeoutExpired):
      return None
    if r.returncode != 0:
      return None
    return {f for f in r.stdout.strip().split(',') if f}


@dataclass
class Ctl:
  requests_dir: Path
  state_dir: Path
  engine_home: Path
  engine: EngineControl
  node_owner: Owner | None = None
  """Owner of tn-node: request files must belong to it; results are readable by its group."""
  engine_owner: Owner | None = None
  """Owner of the engine's files."""
  credentials_path: Path = Path('/etc/tn-engine/credentials.env')
  """The engine's secrets: root, group tn-engine, 0640 (systemd's ``EnvironmentFile=``)."""
  generate_key: Callable[[], tuple[str, str]] = field(default=lambda: _new_evm_key())

  # --- paths ----------------------------------------------------------------------------

  @property
  def results_dir(self) -> Path:
    return self.state_dir / 'results'

  @property
  def backup_dir(self) -> Path:
    return self.state_dir / 'backup'

  def _credentials_owner(self) -> Owner | None:
    return None if self.engine_owner is None else Owner(0, self.engine_owner.gid)

  def _public_owner(self) -> Owner | None:
    return None if self.node_owner is None else Owner(0, self.node_owner.gid)

  def setup(self) -> None:
    for d, mode in (
      (self.state_dir, 0o750),
      (self.results_dir, 0o750),
      (self.backup_dir, 0o700),
    ):
      d.mkdir(mode=mode, exist_ok=True)
      st = os.lstat(d)
      if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f'{d} is not a directory')
      os.chmod(d, mode)
      if (o := self._public_owner()) is not None:
        os.chown(d, o.uid, o.gid)

  # --- state ----------------------------------------------------------------------------

  def _load(self, name: str) -> dict[str, Any]:
    p = self.state_dir / name
    try:
      return json.loads(read_nofollow(p))
    except FileNotFoundError:
      return {}

  def _save(self, name: str, data: dict[str, Any]) -> None:
    write_atomic(self.state_dir / name, json.dumps(data, indent=1), 0o600)

  def pending(self) -> dict[str, dict[str, Any]]:
    return self._load('pending.json').get('accounts', {})

  def _save_pending(self, accounts: dict[str, dict[str, Any]]) -> None:
    self._save('pending.json', {'accounts': accounts})

  def applied(self) -> dict[str, Any]:
    return self._load('applied.json')

  # --- requests -------------------------------------------------------------------------

  @contextlib.contextmanager
  def _locked(self):
    self.setup()
    with open(self.state_dir / '.lock', 'a') as lock:
      fcntl.flock(lock, fcntl.LOCK_EX)
      yield

  def run(self) -> int:
    """Handle requests until none are left; returns how many were handled."""
    with self._locked():
      handled = 0
      while batch := self._take_batch():
        for req_id, req in batch:
          self._answer(req_id, req)
          handled += 1
      self._gc_results()
      if handled == 0:
        self.write_manifest()
      return handled

  def _take_batch(self) -> list[tuple[str, dict[str, Any] | None]]:
    # tn-node owns the parent of the queue, so it could swap the queue for a symlink to a
    # root-only folder: open it without following links, check its owner, and work
    # relative to that descriptor only (never by path).
    try:
      dfd = os.open(
        self.requests_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
      )
    except FileNotFoundError:
      return []
    except OSError:
      log.error('tn-ctl: %s is not a plain directory; ignored', self.requests_dir)
      return []
    try:
      st = os.fstat(dfd)
      if self.node_owner is not None and st.st_uid != self.node_owner.uid:
        log.error('tn-ctl: %s is not owned by tn-node; ignored', self.requests_dir)
        return []
      return self._take_from(dfd)
    finally:
      os.close(dfd)

  def _take_from(self, dfd: int) -> list[tuple[str, dict[str, Any] | None]]:
    batch: list[tuple[str, dict[str, Any] | None]] = []
    for name in sorted(os.listdir(dfd)):
      if not name.endswith('.json'):
        continue
      req_id = name.removesuffix('.json')
      if not ID_RE.fullmatch(req_id):
        # Not ours, but it would keep tn-ctl.path firing: drop it (the folder is checked).
        with contextlib.suppress(OSError):
          os.unlink(name, dir_fd=dfd)
        continue
      req: dict[str, Any] | None = None
      try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
        try:
          st = os.fstat(fd)
          own_ok = self.node_owner is None or st.st_uid == self.node_owner.uid
          if stat.S_ISREG(st.st_mode) and own_ok and st.st_size <= MAX_REQUEST:
            with os.fdopen(fd, 'rb', closefd=False) as f:
              req = json.loads(f.read(MAX_REQUEST + 1).decode())
        finally:
          os.close(fd)
      except (OSError, ValueError):
        req = None
      with contextlib.suppress(FileNotFoundError):
        os.unlink(name, dir_fd=dfd)
      batch.append((req_id, req if isinstance(req, dict) else None))
    return batch

  def _answer(self, req_id: str, req: dict[str, Any] | None) -> None:
    started = time.monotonic()
    op = req.get('op') if req else None
    try:
      if req is None or op not in OPS:
        raise Invalid(400, 'bad request')
      if req.get('deadline', 0) < time.time():
        raise Invalid(504, 'request expired before the helper took it')
      data = getattr(self, f'op_{op}')(req)
      result = {'ok': True, 'status': 200, 'data': data}
    except Invalid as e:
      result = {'ok': False, 'status': e.status, 'error': e.reason}
    except Exception as e:  # noqa: BLE001 - reported by type only (a message could quote a value)
      log.error('tn-ctl: %s failed with %s', op, type(e).__name__)
      result = {
        'ok': False,
        'status': 500,
        'error': f'internal error ({type(e).__name__})',
      }
    log.info(
      'tn-ctl: %s venue=%s label=%s -> %s in %.1f s',
      op,
      (req or {}).get('venue'),
      _label_of(req),
      result['status'],
      time.monotonic() - started,
    )
    # The list first: tn-node reads it as soon as it sees the result.
    with contextlib.suppress(Exception):
      self.write_manifest()
    write_atomic(
      self.results_dir / f'{req_id}.json',
      json.dumps(result),
      0o640,
      self._public_owner(),
    )

  def _gc_results(self) -> None:
    cutoff = time.time() - RESULT_TTL_S
    for p in self.results_dir.iterdir():
      with contextlib.suppress(OSError):
        if p.lstat().st_mtime < cutoff:
          p.unlink()

  # --- operations -----------------------------------------------------------------------

  @staticmethod
  def _body(req: dict[str, Any]) -> dict[str, Any]:
    body = req.get('body') or {}
    if not isinstance(body, dict):
      raise Invalid(400, 'body must be a JSON object')
    return body

  def _existing(self, venue: Venue, label: str) -> dict[str, Any] | None:
    rec = self.pending().get(label)
    if rec is not None and rec['venue'] != venue.id:
      raise Invalid(409, f'label {label} is already used for {rec["venue"]}')
    return rec

  def _check_not_by_hand(self, label: str) -> None:
    with contextlib.suppress(FileNotFoundError):
      if label in acc.user_accounts(read_nofollow(self.engine_home / 'engine.toml')):
        raise Invalid(409, f'engine.toml already defines account {label} by hand')

  def connectors(self) -> set[str] | None:
    if not hasattr(self, '_connectors'):
      self._connectors = self.engine.connectors()
    return self._connectors

  def _check_connector(self, venue: Venue) -> None:
    if (have := self.connectors()) is not None and venue.family not in have:
      raise Invalid(
        409,
        f'the engine on this node has no {venue.family} connector '
        f'(tribulnation-sdk[{venue.family}] is not installed in /opt/tn/engine)',
      )

  def op_generate(self, req: dict[str, Any]) -> dict[str, Any]:
    venue = acc.venue_of(req.get('venue', ''))
    self._check_connector(venue)
    body = self._body(req)
    g = acc.parse_generate(venue, body)
    label = acc.check_label(body['label'])
    self._existing(venue, label)
    self._check_not_by_hand(label)
    address, private_key = self.generate_key()
    expires = int(time.time() * 1000) + g.valid_days * acc.DAY_MS
    rec = {
      'venue': venue.id,
      'public': {
        'owner': g.owner,
        'agent_address': address,
        'agent_name': acc.agent_name(venue, label, expires),
        'expires_at_ms': expires,
      },
      'secrets': {'private_key': private_key},
      'updated_at': _now_iso(),
    }
    pending = self.pending()
    pending[label] = rec
    self._save_pending(pending)
    return {'account': self.view(label, rec)}

  def op_put(self, req: dict[str, Any]) -> dict[str, Any]:
    venue = acc.venue_of(req.get('venue', ''))
    self._check_connector(venue)
    label = acc.check_label(req.get('label'))
    old = self._existing(venue, label)
    if old is None:
      self._check_not_by_hand(label)
    values = acc.parse_put(
      venue,
      self._body(req),
      None if old is None else Values(old['public'], old['secrets']),
    )
    rec = {
      'venue': venue.id,
      'public': values.public,
      'secrets': values.secrets,
      'updated_at': _now_iso(),
    }
    pending = self.pending()
    pending[label] = rec
    self._save_pending(pending)
    return {'account': self.view(label, rec)}

  def op_delete(self, req: dict[str, Any]) -> dict[str, Any]:
    venue = acc.venue_of(req.get('venue', ''))
    label = acc.check_label(req.get('label'))
    pending = self.pending()
    if (rec := pending.get(label)) is None or rec['venue'] != venue.id:
      raise Invalid(404, f'no {venue.id} account {label}')
    del pending[label]
    self._save_pending(pending)
    return {'deleted': label}

  def op_refresh(self, _req: dict[str, Any]) -> dict[str, Any]:
    return {}

  def op_discard(self, _req: dict[str, Any]) -> dict[str, Any]:
    """Drop every staged change: the wanted set goes back to what the engine runs on."""
    done = self.applied().get('accounts', {})
    recovered: dict[str, str] | None = None
    back: dict[str, dict[str, Any]] = {}
    for label, a in done.items():
      rec = {k: a[k] for k in ('venue', 'public', 'secrets', 'updated_at') if k in a}
      if 'secrets' not in rec:
        # applied.json from before it kept secrets: read them from the live file.
        if recovered is None:
          self.migrate()
          try:
            recovered = acc.parse_env_block(read_nofollow(self.credentials_path))
          except FileNotFoundError:
            recovered = {}
        family = acc.venue_of(a['venue']).family
        rec['secrets'] = {
          f: recovered[acc.env_name(label, f)]
          for f in _SECRET_FIELDS[family]
          if acc.env_name(label, f) in recovered
        }
        if not rec['secrets']:
          raise Invalid(
            409, f'cannot restore account {label}: its keys are not on the node'
          )
      back[label] = rec
    dropped = self._pending_count()
    self._save_pending(back)
    return {'discarded': dropped}

  def migrate(self) -> bool:
    """Move the old ``/var/lib/tn-engine/.env`` into ``credentials.env`` and empty it.

    Its managed block becomes the managed block of ``credentials.env`` (unless that one
    already has one); its other assignments are appended to ``credentials.env`` (hand-made
    variables keep working). The backup's old ``.env`` copy is deleted. Returns whether
    anything moved. Idempotent.
    """
    env_path = self.engine_home / '.env'
    old_backup = self.backup_dir / '.env'
    try:
      env = read_nofollow(env_path)
    except FileNotFoundError:
      env = None
    with contextlib.suppress(FileNotFoundError):
      old_backup.unlink()
    if env is None or env == DOTENV_NOTE:
      return False
    rest, block = acc.split_block(env, acc.ENV_BEGIN, acc.ENV_END)
    hand = [
      ln for ln in rest.splitlines() if ln.strip() and not ln.lstrip().startswith('#')
    ]
    try:
      cred = read_nofollow(self.credentials_path)
    except FileNotFoundError:
      cred = ''
    cred_rest, cred_block = acc.split_block(cred, acc.ENV_BEGIN, acc.ENV_END)
    have = set(cred_rest.splitlines())
    if new_hand := [ln for ln in hand if ln not in have]:
      cred_rest = (cred_rest.rstrip('\n') + '\n' if cred_rest.strip() else '') + (
        '# moved from /var/lib/tn-engine/.env\n' + '\n'.join(new_hand) + '\n'
      )
    new_cred = acc.splice(cred_rest, cred_block or block, acc.ENV_BEGIN, acc.ENV_END)
    if new_cred != cred or not self.credentials_path.exists():
      write_atomic(
        self.credentials_path,
        new_cred,
        CREDENTIALS_MODE,
        self._credentials_owner(),
      )
    write_atomic(env_path, DOTENV_NOTE, 0o600, self.engine_owner)
    log.info('tn-ctl: moved %s into %s', env_path, self.credentials_path)
    return True

  def migrate_locked(self) -> bool:
    """:meth:`migrate` under the request lock (install.sh). It writes no ``accounts.json``:
    the engine may not be installed yet, and the list would say it has no connectors."""
    with self._locked():
      return self.migrate()

  def op_restart(self, req: dict[str, Any]) -> dict[str, Any]:
    """Apply what is staged and restart the engine, even when nothing is staged."""
    out = self._apply(force=True)
    if out['result'] != 'applied':
      raise Invalid(
        502,
        f'{out["reason"]}; the previous config was restored'
        + ('' if out['engine_healthy'] else ' but the engine is still not healthy'),
      )
    return {'restart': out['restart'], **out}

  def op_apply(self, _req: dict[str, Any]) -> dict[str, Any]:
    """Apply every staged change in one restart (none when nothing is staged)."""
    return self._apply(force=False)

  def _pending_count(self) -> int:
    pending, done = self.pending(), self.applied().get('accounts', {})
    changed = sum(
      1
      for lb, r in pending.items()
      if lb not in done or done[lb]['fp'] != fingerprint(r)
    )
    return changed + sum(1 for lb in done if lb not in pending)

  def _apply(self, *, force: bool) -> dict[str, Any]:
    started = time.monotonic()
    self.migrate()
    count = self._pending_count()
    if count == 0 and not force:
      return {
        'result': 'applied',
        'reason': None,
        'restarted': False,
        'applied_changes': 0,
        'engine_healthy': None,
      }
    pending = self.pending()
    toml_path, cred_path = self.engine_home / 'engine.toml', self.credentials_path
    live_toml = read_nofollow(toml_path)
    try:
      live_cred = read_nofollow(cred_path)
    except FileNotFoundError:
      live_cred = ''
    wanted = {
      lb: (acc.venue_of(r['venue']), Values(r['public'], r['secrets']))
      for lb, r in pending.items()
    }
    new_toml, new_cred = acc.compose(live_toml, live_cred, wanted)
    cred_owner = self._credentials_owner()

    write_atomic(self.backup_dir / 'engine.toml', live_toml, 0o600)
    write_atomic(self.backup_dir / 'credentials.env', live_cred, 0o600)
    write_atomic(toml_path, new_toml, 0o600, self.engine_owner)
    write_atomic(cred_path, new_cred, CREDENTIALS_MODE, cred_owner)

    error = self._restart_wait()
    applied = self.applied()
    if error is None:
      # The engine runs healthy on the new config: it becomes the backup. The previous
      # files are no longer needed for a rollback, and they may still hold the keys of an
      # account that was just deleted or whose key was replaced.
      write_atomic(self.backup_dir / 'engine.toml', new_toml, 0o600)
      write_atomic(self.backup_dir / 'credentials.env', new_cred, 0o600)
      applied['accounts'] = {
        lb: {
          'fp': fingerprint(r),
          'venue': r['venue'],
          'public': r['public'],
          'secrets': r['secrets'],
          'updated_at': r.get('updated_at'),
        }
        for lb, r in pending.items()
      }
      outcome = {
        'ok': True,
        'rolled_back': False,
        'engine_healthy': True,
        'error': None,
      }
    else:
      write_atomic(toml_path, live_toml, 0o600, self.engine_owner)
      write_atomic(cred_path, live_cred, CREDENTIALS_MODE, cred_owner)
      again = self._restart_wait()
      outcome = {
        'ok': False,
        'rolled_back': True,
        'engine_healthy': again is None,
        'error': error,
      }
    outcome |= {
      'result': 'applied' if outcome['ok'] else 'rolled_back',
      'reason': error,
      'changes': count,
      'at': _now_iso(),
      'duration_s': round(time.monotonic() - started, 1),
    }
    applied['last_restart'] = outcome
    self._save('applied.json', applied)
    return {
      'result': outcome['result'],
      'reason': error,
      'restarted': True,
      'applied_changes': count if outcome['ok'] else 0,
      'engine_healthy': outcome['engine_healthy'],
      'restart': outcome,
    }

  def _restart_wait(self) -> str | None:
    try:
      self.engine.restart()
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
      return (
        str(e)
        if isinstance(e, RuntimeError)
        else f'systemctl failed ({type(e).__name__})'
      )
    return self.engine.wait_healthy()

  # --- public views ---------------------------------------------------------------------

  def view(
    self, label: str, rec: dict[str, Any], state: str | None = None
  ) -> dict[str, Any]:
    venue = acc.VENUES.get(rec['venue'])
    out: dict[str, Any] = {
      'label': label,
      'venue': rec['venue'],
      'network': venue.network if venue else None,
      'kind': venue.kind if venue else None,
      'managed': True,
      **{k: v for k, v in rec.get('public', {}).items()},
      'secrets_set': sorted(rec.get('secrets', {})),
      'updated_at': rec.get('updated_at'),
    }
    if state is not None:
      out['state'] = state
      out['status'] = 'applied' if state == 'applied' else 'pending'
      out['pending'] = _PENDING_ACTION.get(state)
    return out

  def write_manifest(self) -> None:
    pending, applied = self.pending(), self.applied()
    done = applied.get('accounts', {})
    rows = []
    for label, rec in pending.items():
      if label not in done:
        state = 'added'
      elif done[label]['fp'] != fingerprint(rec):
        state = 'changed'
      else:
        state = 'applied'
      rows.append(self.view(label, rec, state))
    for label, a in done.items():
      if label not in pending:
        rec = {
          'venue': a['venue'],
          'public': a['public'],
          'secrets': a.get('secrets', {}),
        }
        rows.append(self.view(label, rec, 'removed'))
    by_hand: list[dict[str, Any]] = []
    error = None
    try:
      text = read_nofollow(self.engine_home / 'engine.toml')
      by_hand = [
        {'label': k, 'venue': v, 'managed': False, 'state': 'applied'}
        for k, v in acc.user_accounts(text).items()
      ]
    except (OSError, Invalid) as e:
      error = e.reason if isinstance(e, Invalid) else 'engine.toml is not readable'
    count = sum(1 for r in rows if r['state'] != 'applied')
    manifest = {
      'accounts': sorted(rows, key=lambda r: r['label']),
      'by_hand': by_hand,
      'pending_count': count,
      'restart_needed': count > 0,
      'last_apply': applied.get('last_restart'),
      'last_restart': applied.get('last_restart'),
      'config_error': error,
      'connectors': None if (c := self.connectors()) is None else sorted(c),
      'updated_at': _now_iso(),
    }
    write_atomic(
      self.state_dir / 'accounts.json',
      json.dumps(manifest, indent=1),
      0o640,
      self._public_owner(),
    )


_PENDING_ACTION = {'added': 'add', 'changed': 'replace', 'removed': 'delete'}
_SECRET_FIELDS = {
  'hyperliquid': ('private_key',),
  'aster': ('private_key',),
  'lighter': ('api_private_key',),
  'evedex': ('api_key', 'private_key'),
}
"""The secret fields each venue family may have (for :meth:`Ctl.op_discard`)."""


def _label_of(req: dict[str, Any] | None) -> str | None:
  if not req:
    return None
  body = req.get('body')
  label = req.get('label') or (body.get('label') if isinstance(body, dict) else None)
  return label if isinstance(label, str) and acc.LABEL_RE.fullmatch(label) else None


def _new_evm_key() -> tuple[str, str]:
  """A fresh secp256k1 key: ``(checksummed address, 0x private key)``."""
  from eth_account import Account

  a = Account.create()
  return a.address, '0x' + bytes(a.key).hex()


def main(config_path: str | None, *, migrate: bool = False) -> int:
  from .config import Config

  logging.basicConfig(level=logging.INFO, format='%(message)s')
  cfg = Config.load(config_path)
  ctl = Ctl(
    requests_dir=Path(cfg.ctl_requests),
    state_dir=Path(cfg.ctl_state),
    engine_home=Path(cfg.engine_home),
    engine=EngineControl(cfg.engine_url),
    node_owner=Owner.of('tn-node'),
    engine_owner=Owner.of('tn-engine'),
    credentials_path=Path(cfg.engine_credentials),
  )
  if migrate:
    ctl.migrate_locked()
  else:
    ctl.run()
  return 0
