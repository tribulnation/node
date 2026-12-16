"""Node-issued API tokens: ``tn_tok_<id>_<secret>``, stored hashed.

The file (default ``/var/lib/tn-node/tokens.json``) holds per token a random id, a name, its
scopes, times, and the SHA-256 of the whole token; never the token itself. It is owned by
tn-node, mode 0600, and always replaced atomically under a lock, so the server and
``tn node token ...`` (run as root on the machine) can both write it. The server re-reads it
when it changes, so a revoke from the CLI takes effect on the next request.
"""

import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing_extensions import Any

from .rules import SCOPES

PREFIX = 'tn_tok_'
_TOKEN = re.compile(r'^tn_tok_([0-9a-f]{12})_([A-Za-z0-9_-]{43})$')
_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9 ._:@()+-]{0,63}$')
MAX_TOKENS = 200
MAX_EXPIRES_DAYS = 3650
TOUCH_EVERY = 60.0
"""Seconds between two writes of one token's ``last_used``."""


class TokenError(Exception):
  """A bad create or revoke request; ``status`` and ``reason`` go back to the client."""

  def __init__(self, status: int, reason: str):
    super().__init__(reason)
    self.status = status
    self.reason = reason


@dataclass(frozen=True)
class Token:
  """A stored token (no secret, only its hash)."""

  id: str
  name: str
  scopes: tuple[str, ...]
  hash: str
  created: int
  expires: int | None = None
  last_used: int | None = None

  def public(self) -> dict[str, Any]:
    """What the API and the CLI show: never the token or its hash."""
    return {
      'id': self.id,
      'name': self.name,
      'scopes': list(self.scopes),
      'created': _iso(self.created),
      'last_used': _iso(self.last_used),
      'expires': _iso(self.expires),
    }

  def expired(self, now: float) -> bool:
    return self.expires is not None and now >= self.expires


def _iso(t: int | None) -> str | None:
  if t is None:
    return None
  return datetime.fromtimestamp(t, UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def _hash(token: str) -> str:
  return hashlib.sha256(token.encode()).hexdigest()


def check_create(
  name: Any, scopes: Any, expires_days: Any
) -> tuple[str, tuple[str, ...], int | None]:
  """Validated ``(name, scopes, expires_days)`` or :class:`TokenError` (400)."""
  if not isinstance(name, str) or not _NAME.match(name):
    raise TokenError(
      400,
      'name: 1-64 characters, letters, digits, space and ._:@()+- (starts with a letter or digit)',
    )
  if isinstance(scopes, str):
    scopes = [s.strip() for s in scopes.split(',') if s.strip()]
  if (
    not isinstance(scopes, list)
    or not scopes
    or not all(isinstance(s, str) for s in scopes)
  ):
    raise TokenError(400, f'scopes: a non-empty list out of {", ".join(SCOPES)}')
  bad = [s for s in scopes if s not in SCOPES]
  if bad:
    raise TokenError(400, f'unknown scope {bad[0]!r} (scopes: {", ".join(SCOPES)})')
  if expires_days is not None and (
    isinstance(expires_days, bool)
    or not isinstance(expires_days, int)
    or not 1 <= expires_days <= MAX_EXPIRES_DAYS
  ):
    raise TokenError(
      400, f'expires_days: a whole number of days, 1 to {MAX_EXPIRES_DAYS}'
    )
  return name, tuple(s for s in SCOPES if s in scopes), expires_days


class TokenStore:
  """The token file. Safe to use from several processes (an ``fcntl`` lock file)."""

  def __init__(self, path: str | Path, touch_every: float = TOUCH_EVERY):
    self.path = Path(path)
    self.lock_path = self.path.with_name(self.path.name + '.lock')
    self.touch_every = touch_every
    self._cache: dict[str, Token] = {}
    self._stamp: tuple[int, int, int] | None = None
    self._used: dict[str, int] = {}
    """In-memory last use per token id (written to the file at most every ``touch_every``)."""

  # --- file -----------------------------------------------------------------------------

  def _owner(self) -> tuple[int, int] | None:
    """When running as root (the CLI): the folder's owner, so files stay tn-node's."""
    if os.geteuid() != 0:
      return None
    st = self.path.parent.stat()
    return st.st_uid, st.st_gid

  @contextlib.contextmanager
  def _locked(self) -> Iterator[None]:
    fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
      if (owner := self._owner()) is not None:
        os.fchown(fd, *owner)
      fcntl.flock(fd, fcntl.LOCK_EX)
      yield
    finally:
      os.close(fd)

  def _read(self) -> dict[str, Token]:
    """The tokens on disk (cached until the file changes). A missing file is empty."""
    try:
      st = os.stat(self.path)
    except FileNotFoundError:
      self._cache, self._stamp = {}, None
      return {}
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    if stamp != self._stamp:
      with open(self.path, encoding='utf-8') as f:
        data = json.load(f)
      self._cache = {
        t['id']: Token(
          id=t['id'],
          name=t['name'],
          scopes=tuple(t['scopes']),
          hash=t['hash'],
          created=t['created'],
          expires=t.get('expires'),
          last_used=t.get('last_used'),
        )
        for t in data.get('tokens', [])
      }
      self._stamp = stamp
    return self._cache

  def _write(self, tokens: dict[str, Token]) -> None:
    data = {
      'version': 1,
      'tokens': [
        {
          'id': t.id,
          'name': t.name,
          'scopes': list(t.scopes),
          'hash': t.hash,
          'created': t.created,
          'expires': t.expires,
          'last_used': t.last_used,
        }
        for t in tokens.values()
      ],
    }
    tmp = self.path.with_name(f'.{self.path.name}.{secrets.token_hex(4)}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
      with os.fdopen(fd, 'w', encoding='utf-8') as f:
        if (owner := self._owner()) is not None:
          os.fchown(f.fileno(), *owner)
        json.dump(data, f, indent=1)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
      os.replace(tmp, self.path)
    except BaseException:
      with contextlib.suppress(OSError):
        os.unlink(tmp)
      raise
    self._read()

  # --- operations -----------------------------------------------------------------------

  def create(
    self, name: Any, scopes: Any, expires_days: Any = None, *, now: float | None = None
  ) -> tuple[Token, str]:
    """A new token: ``(record, token)``. The token is not kept anywhere; show it once."""
    name, scopes, expires_days = check_create(name, scopes, expires_days)
    now_i = int(time.time() if now is None else now)
    with self._locked():
      tokens = dict(self._read())
      if any(t.name == name for t in tokens.values()):
        raise TokenError(
          409, f'a token named {name!r} exists; revoke it or pick another name'
        )
      if len(tokens) >= MAX_TOKENS:
        raise TokenError(409, f'at most {MAX_TOKENS} tokens; revoke some first')
      tid = secrets.token_hex(6)
      while tid in tokens:
        tid = secrets.token_hex(6)
      token = f'{PREFIX}{tid}_{secrets.token_urlsafe(32)}'
      rec = Token(
        id=tid,
        name=name,
        scopes=scopes,
        hash=_hash(token),
        created=now_i,
        expires=None if expires_days is None else now_i + expires_days * 86400,
      )
      tokens[tid] = rec
      self._write(tokens)
    return rec, token

  def list(self) -> list[Token]:
    tokens = self._read()
    out = []
    for t in sorted(tokens.values(), key=lambda t: (t.created, t.id)):
      used = max(t.last_used or 0, self._used.get(t.id, 0)) or None
      out.append(Token(**{**t.__dict__, 'last_used': used}))
    return out

  def find(self, id_or_name: str) -> Token | None:
    tokens = self._read()
    if id_or_name in tokens:
      return tokens[id_or_name]
    return next((t for t in tokens.values() if t.name == id_or_name), None)

  def revoke(self, tid: str) -> bool:
    with self._locked():
      tokens = dict(self._read())
      if tokens.pop(tid, None) is None:
        return False
      self._write(tokens)
    self._used.pop(tid, None)
    return True

  def verify(self, token: str, *, now: float | None = None) -> Token | None:
    """The token's record when ``token`` is valid and not expired, else ``None``."""
    now_f = time.time() if now is None else now
    m = _TOKEN.match(token)
    rec = self._read().get(m.group(1)) if m else None
    # Compare in constant time even for an unknown id (against a dummy hash).
    ok = hmac.compare_digest(rec.hash if rec else '0' * 64, _hash(token))
    if rec is None or not ok or rec.expired(now_f):
      return None
    self._touch(rec, int(now_f))
    return rec

  def _touch(self, rec: Token, now: int) -> None:
    self._used[rec.id] = now
    if now - (rec.last_used or 0) < self.touch_every:
      return  # rec is the file's view: last_used there is the last write
    with contextlib.suppress(OSError), self._locked():
      tokens = dict(self._read())
      if rec.id in tokens:
        tokens[rec.id] = Token(**{**tokens[rec.id].__dict__, 'last_used': now})
        self._write(tokens)


# --- HTTP: /node/tokens (owner only) --------------------------------------------------------


def token_routes(store: TokenStore) -> list[Any]:
  """``/node/tokens``: create, list, revoke. Only the owner (a browser from an allowed
  Origin); a token cannot make, see or revoke tokens. The door already checks this; the
  handlers check again."""
  from starlette.requests import Request
  from starlette.responses import JSONResponse, Response
  from starlette.routing import Route

  def err(status: int, reason: str) -> JSONResponse:
    return JSONResponse({'error': reason}, status_code=status)

  def owner(request: Request) -> bool:
    caller = request.scope.get('tn.caller')
    return caller is not None and caller.kind == 'owner'

  async def create(request: Request) -> Response:
    if not owner(request):
      return err(403, 'only the owner (Terminal in the browser) can make tokens')
    ctype = request.headers.get('content-type', '').split(';')[0].strip().lower()
    if ctype != 'application/json':
      return err(415, 'send Content-Type: application/json')
    raw = await request.body()
    if len(raw) > 4096:
      return err(413, 'body too large')
    try:
      data = json.loads(raw)
    except ValueError:
      return err(400, 'body is not JSON')
    if not isinstance(data, dict):
      return err(400, 'body must be a JSON object')
    extra = set(data) - {'name', 'scopes', 'expires_days'}
    if extra:
      return err(400, f'unknown field {min(extra)!r}')
    try:
      rec, token = store.create(
        data.get('name'), data.get('scopes'), data.get('expires_days')
      )
    except TokenError as e:
      return err(e.status, e.reason)
    body = rec.public() | {
      'token': token,
      'note': 'Shown once. tn-node keeps only a hash; copy it now.',
    }
    return JSONResponse(body, status_code=201, headers={'cache-control': 'no-store'})

  async def list_tokens(request: Request) -> Response:
    if not owner(request):
      return err(403, 'only the owner can list tokens')
    return JSONResponse({'tokens': [t.public() for t in store.list()]})

  async def revoke(request: Request) -> Response:
    if not owner(request):
      return err(403, 'only the owner can revoke tokens')
    tid = request.path_params['id']
    if not store.revoke(tid):
      return err(404, 'no such token')
    return JSONResponse({'revoked': tid})

  return [
    Route('/node/tokens', create, methods=['POST']),
    Route('/node/tokens', list_tokens, methods=['GET']),
    Route('/node/tokens/{id}', revoke, methods=['DELETE']),
  ]
