"""Which requests tn-node passes on: path aliases, the scope each request needs, and the
deny list.

tn-node is the node's front door. It works out who is calling (see ``app.py``), checks the
caller's scopes against :func:`needed_scopes`, and passes engine requests on unchanged,
except for the few routes in the deny list (:func:`decide`), which no caller gets, the owner
included.

The rules are plain data plus a few checks so they are easy to read and to test.
"""

import json
import re
from dataclasses import dataclass

SCOPES = ('read', 'trade', 'accounts')
"""Token scopes. ``read``: GET/HEAD on the engine, ``/node/status`` and the account list.
``trade``: also writes on the engine (stacks, pause/resume, task restarts). ``accounts``:
account changes and the engine restart on ``/node``. The owner (a browser from an allowed
Origin) has all of them, plus ``owner`` (tokens)."""

OWNER = 'owner'

ENGINE_PREFIX = '/engine'
WS_PATH = '/engine/api/ws'
ENGINE_WS_PATH = '/api/ws'
"""The engine's own WebSocket path (``WS_PATH`` without the prefix)."""

PUBLIC_PATHS = frozenset({'/status'})
"""Answered without a token or an allowed Origin. Only the deprecated ``/status`` (the
installer and ``tn node status`` poll it from the machine, and the install docs tell users to curl
it); it shows versions, health and the tailnet name, no secrets."""

READS = frozenset({'GET', 'HEAD'})
ENGINE_METHODS = frozenset({'GET', 'HEAD', 'PUT', 'POST', 'DELETE', 'PATCH'})

MAX_BODY = 1_000_000
"""Largest request body accepted (bytes)."""

_BAD_RAW = re.compile(r'%2f|%5c|%2e|%00|%3f|%23|%25|\\', re.IGNORECASE)
# Decoded ``?`` or ``#`` would start a query or fragment again when the path is sent on to
# the engine (``/api/processes%3F`` reaching ``POST /api/processes``); no controls or spaces.
_BAD_PATH = re.compile(r'[?#\x00-\x20\x7f]')

# One path segment taken from the client: a task process, a task id or a stack name.
_SEG = r'[A-Za-z0-9_][A-Za-z0-9_.:@+-]{0,127}'

# Engine routes nobody gets through tn-node, whatever the method.
_DENY_ANY = re.compile(r'^/api/(debug|sim|metrics|streams)(/|$)')
# Code loading: only reads of the process list pass.
_PROCESSES = re.compile(r'^/api/processes(/|$)')
# Task writes: only a restart as it is (no body) passes; purge, log delete, raw runs do not.
_TASKS = re.compile(r'^/api/tasks?(/|$)')
_TASK_RESTART = re.compile(rf'^/api/task/{_SEG}/{_SEG}/restart$')
_STACK = re.compile(rf'^/api/stacks/{_SEG}$')


class Refused(Exception):
  """The request is not allowed; ``status`` and ``reason`` go back to the client."""

  def __init__(self, status: int, reason: str):
    super().__init__(reason)
    self.status = status
    self.reason = reason


@dataclass(frozen=True)
class Forward:
  """What to send to the engine (``path`` without the ``/engine`` prefix)."""

  method: str
  path: str
  query: tuple[tuple[str, str], ...]
  body: bytes


def check_path(raw_path: str, path: str) -> None:
  """Refuse encoded slashes, dots, backslashes, NULs, empty or dot segments."""
  if _BAD_RAW.search(raw_path) or _BAD_PATH.search(path):
    raise Refused(400, 'encoded or unsafe characters in path')
  if path == '/':
    return
  parts = path.split('/')
  if parts[0] != '' or any(p in ('', '.', '..') for p in parts[1:]):
    raise Refused(400, 'path is not normalised')


def canonical(path: str) -> str:
  """The prefixed path for ``path``; today's unprefixed paths are aliases.

  Deprecated aliases (Terminal still uses them; a later change moves it to the prefixes):
  ``/api/node/*`` is ``/node/*`` and every other path (``/api/*``, ``/``) is ``/engine`` +
  path. ``/status`` stays as it is (public, see :data:`PUBLIC_PATHS`).
  """
  if path in PUBLIC_PATHS or path.startswith(('/engine/', '/node/')):
    return path
  if path.startswith('/api/node/'):
    return path[len('/api') :]
  return ENGINE_PREFIX + path


def needed_scopes(method: str, path: str) -> frozenset[str]:
  """Any one of these scopes lets the caller send ``method path`` (a canonical path).

  The owner has every scope. Engine requests may still be refused by :func:`decide`.
  """
  read = method in READS
  if path.startswith(ENGINE_PREFIX + '/'):
    return frozenset({'read', 'trade'}) if read else frozenset({'trade'})
  if path == '/node/status':
    return frozenset(SCOPES)
  if path.startswith(('/node/accounts', '/node/credentials', '/node/engine/')):
    return frozenset({'read', 'accounts'}) if read else frozenset({'accounts'})
  return frozenset({OWNER})  # /node/tokens and anything not known yet


def allowed(scopes: frozenset[str], method: str, path: str) -> bool:
  """Whether a caller with ``scopes`` may send ``method path`` (before the deny list)."""
  return OWNER in scopes or bool(scopes & needed_scopes(method, path))


def clean_query(query: list[tuple[str, str]]) -> list[tuple[str, str]]:
  """Drop any client ``actor`` and set ``actor=tn-node``."""
  return [(k, v) for k, v in query if k != 'actor'] + [('actor', 'tn-node')]


def decide(
  method: str, path: str, query: list[tuple[str, str]], body: bytes
) -> Forward:
  """The request to send to the engine, or :class:`Refused` (the deny list).

  ``path`` is the engine's own path (``/api/...``), already checked by :func:`check_path`.
  Everything not denied here passes unchanged, apart from the ``actor`` query parameter.
  """
  if method not in ENGINE_METHODS:
    raise Refused(405, f'{method} is not passed to the engine')
  if path == '/api' or not path.startswith('/api/'):
    raise Refused(403, "the engine's web UI is not served through tn-node")
  if _DENY_ANY.match(path):
    raise Refused(403, f'{path} is not allowed through tn-node')
  if len(body) > MAX_BODY:
    raise Refused(413, 'body too large')
  write = method not in READS
  if write and _PROCESSES.match(path):
    raise Refused(403, 'loading code into the engine is not allowed through tn-node')
  if write and _TASKS.match(path):
    if not (method == 'POST' and _TASK_RESTART.match(path)):
      raise Refused(403, f'{method} {path} is not allowed through tn-node')
    if body.strip() not in (b'', b'{}'):
      raise Refused(403, 'restart takes no body through tn-node')
    body = b''
  if method == 'DELETE' and any(k == 'release' for k, _ in query):
    raise Refused(403, 'release is not allowed through tn-node')
  if method == 'PUT' and _STACK.match(path):
    _check_stack_body(body)
  if not write:
    body = b''
  return Forward(method, path, tuple(clean_query(query)), body)


def _check_stack_body(body: bytes) -> None:
  """A stack PUT must name a ``kind`` and must not carry raw ``tasks``."""
  try:
    data = json.loads(body)
  except ValueError:
    raise Refused(400, 'body is not JSON') from None
  if not isinstance(data, dict):
    raise Refused(400, 'body must be a JSON object')
  if 'tasks' in data:
    raise Refused(403, 'raw tasks are not allowed through tn-node; send a kind')
  if not isinstance(data.get('kind'), str) or not data['kind']:
    raise Refused(403, 'a stack PUT must name a kind')


@dataclass(frozen=True)
class Caller:
  """Who sent a request: the owner (a browser from an allowed Origin, logged in to Tailscale
  as the node's owner) or a token."""

  kind: str
  """``owner`` or ``token``."""
  scopes: frozenset[str]
  token_id: str | None = None
  token_name: str | None = None


OWNER_CALLER = Caller('owner', frozenset({*SCOPES, OWNER}))
