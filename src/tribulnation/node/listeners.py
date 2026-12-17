"""tn-node's two listeners: loopback TCP and the door socket, one app in one process.

- ``127.0.0.1:8795`` (loopback TCP): any process on the machine can connect, so only
  bearer tokens authenticate here. Scripts, agents and local tools use it.
- ``/run/tn-node/door.sock`` (the door socket): only root and tn-node can connect (socket
  0600, owned by tn-node, in a 0700 directory), so the only client is root's tailscaled
  running ``tailscale serve``, which sets ``Tailscale-User-Login`` and removes any copy the
  browser sent. The owner-by-header check is honoured only for requests that came here.

Which listener a request came in on is put in ``scope['tn.listener']`` by :class:`Listener`,
a wrapper around the app given to each server; no header can set it. A request without it
(a test client, a server that forgot the wrapper) counts as loopback: no owner.
"""

import asyncio
import contextlib
import logging
import os
import signal
import socket
import stat
from collections.abc import Iterator
from pathlib import Path
from typing_extensions import Any

import uvicorn
from starlette.types import ASGIApp, Receive, Scope, Send

LISTENER_KEY = 'tn.listener'
LOOPBACK = 'loopback'
DOOR_SOCKET = 'door-socket'
"""The listener `tailscale serve` connects to; see the module docs."""
DEFAULT_DOOR_SOCKET = '/run/tn-node/door.sock'

log = logging.getLogger('uvicorn.error')  # next to uvicorn's own startup lines


class Listener:
  """Marks every HTTP and WebSocket request with the listener it came in on."""

  def __init__(self, app: ASGIApp, name: str):
    self.app = app
    self.name = name

  async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
    if scope['type'] in ('http', 'websocket'):
      scope = {**scope, LISTENER_KEY: self.name}
    await self.app(scope, receive, send)


def check_door_socket_path(path: str) -> None:
  """Refuse a door socket path that is not absolute or too long for ``sun_path``."""
  if not os.path.isabs(path):
    raise ValueError(f'door_socket must be an absolute path, not {path!r}')
  if len(os.fsencode(path)) > 100:
    raise ValueError(f'door_socket path is too long for a unix socket: {path!r}')


def bind_door_socket(path: str) -> socket.socket:
  """Bind the door socket: 0600 from the start (never briefly open to others), in a folder
  only its owner may enter or change (systemd's ``RuntimeDirectory=tn-node``, 0700). A stale
  socket from an earlier run is replaced; any other file there is refused."""
  check_door_socket_path(path)
  p = Path(path)
  st = p.parent.stat()
  if st.st_uid != os.geteuid() or st.st_mode & 0o077:
    raise ValueError(
      f'{p.parent} must belong to this user ({os.geteuid()}) and be closed to everyone else '
      f'(mode 0700; it is {stat.S_IMODE(st.st_mode):04o}, owner {st.st_uid}). Under systemd '
      'RuntimeDirectory=tn-node makes it.'
    )
  with contextlib.suppress(FileNotFoundError):
    if not stat.S_ISSOCK(p.lstat().st_mode):
      raise ValueError(f'{path} exists and is not a socket; not replacing it')
    p.unlink()
  sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
  old = os.umask(0o177)
  try:
    sock.bind(path)
  except OSError:
    sock.close()
    raise
  finally:
    os.umask(old)
  os.chmod(path, 0o600)
  sock.listen(128)  # connections wait in the backlog until the server starts
  return sock


class _Server(uvicorn.Server):
  """uvicorn's Server without its own signal handling (:func:`serve` stops both)."""

  @contextlib.contextmanager
  def capture_signals(self) -> Iterator[None]:
    yield


async def _run(server: uvicorn.Server, **kw: Any) -> int:
  """``server.serve(...)`` as a task that returns an exit code: uvicorn calls ``sys.exit``
  when it cannot start (port taken), and a ``SystemExit`` escaping a task would bypass
  :func:`serve`'s clean-up and print an unretrieved-exception traceback."""
  try:
    await server.serve(**kw)
  except SystemExit as e:
    return e.code if isinstance(e.code, int) and e.code else 1
  return 0


async def _stop(
  server: uvicorn.Server, task: 'asyncio.Task[int]', force: asyncio.Event
) -> int:
  """Stop one server and wait for it, unless ``force`` is set first (a second signal): then
  open requests are dropped. uvicorn's own ``force_exit`` alone is not enough, since its
  shutdown still awaits ``asyncio.Server.wait_closed()``, which waits for every open
  connection on Python 3.12+."""
  server.should_exit = True
  forced = asyncio.create_task(force.wait())
  try:
    await asyncio.wait([task, forced], return_when=asyncio.FIRST_COMPLETED)
  finally:
    forced.cancel()
  if task.done():
    return task.result()
  server.force_exit = True
  task.cancel()
  with contextlib.suppress(asyncio.CancelledError):
    await task
  log.warning('stopped without waiting for open requests (second signal)')
  return 0


async def serve(
  app: ASGIApp, *, host: str, port: int, door_socket: str | None, **kw: Any
):
  """Serve ``app`` on ``host:port`` and, if given, on ``door_socket``, until SIGTERM or
  SIGINT. The app's lifespan runs once (with the TCP server); the door socket starts after
  it and stops first, so its requests never outlive the app's clients. A second signal
  stops at once without waiting for open requests (uvicorn's own behaviour). Exits
  non-zero if a server stops by itself (with uvicorn's code, e.g. 3 when it cannot bind)."""
  tcp = _Server(uvicorn.Config(Listener(app, LOOPBACK), host=host, port=port, **kw))
  door = None
  sock = bind_door_socket(door_socket) if door_socket is not None else None
  running: list[tuple[_Server, asyncio.Task[int]]] = []
  stop = asyncio.Event()
  force = asyncio.Event()
  loop = asyncio.get_running_loop()

  def on_signal() -> None:
    if stop.is_set():  # the second one: don't wait for open requests
      force.set()
    stop.set()

  for sig in (signal.SIGTERM, signal.SIGINT):
    loop.add_signal_handler(sig, on_signal)
  try:
    tcp_task = asyncio.create_task(_run(tcp))
    running.append((tcp, tcp_task))
    if sock is not None:
      while not tcp.started and not tcp_task.done():
        await asyncio.sleep(0.05)
      if not tcp_task.done():
        door = _Server(uvicorn.Config(Listener(app, DOOR_SOCKET), lifespan='off', **kw))
        running.insert(0, (door, asyncio.create_task(_run(door, sockets=[sock]))))
        log.info('door socket %s is listening (for tailscale serve)', door_socket)
    waiter = asyncio.create_task(stop.wait())
    await asyncio.wait(
      [waiter, *(t for _, t in running)], return_when=asyncio.FIRST_COMPLETED
    )
    early = not stop.is_set()
    waiter.cancel()
    codes = []
    for server, task in running:  # the door socket first
      codes.append(await _stop(server, task, force))
    if early:
      raise SystemExit(max(codes) or 1)
  finally:
    for sig in (signal.SIGTERM, signal.SIGINT):
      loop.remove_signal_handler(sig)
    if sock is not None:
      sock.close()
      with contextlib.suppress(OSError):
        os.unlink(door_socket)  # type: ignore[arg-type]
