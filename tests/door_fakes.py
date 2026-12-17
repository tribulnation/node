"""The door in tests: requests as `tailscale serve` sends them through the door socket."""

import ipaddress
from typing_extensions import Any

SELF_IPS = frozenset(
  {
    ipaddress.ip_address('100.64.0.1'),
    ipaddress.ip_address('fd7a:115c:a1e0::1'),
  }
)
"""The node's own Tailscale IPs in tests."""
PEER_IP = '100.64.0.2'
"""The owner's device: what `tailscale serve` puts in X-Forwarded-For."""


async def self_ips() -> frozenset:
  return SELF_IPS


def serve_app(*args: Any, **kwargs: Any) -> Any:
  """``create_app(...)`` as `tailscale serve` reaches it: through the door socket listener,
  so the owner's ``Tailscale-User-Login`` counts (from a peer's ``X-Forwarded-For``, with
  the node's own IPs :data:`SELF_IPS`). On loopback TCP it does not (see
  test_listeners.py)."""
  from tribulnation.node.app import create_app
  from tribulnation.node.listeners import DOOR_SOCKET, Listener

  kwargs.setdefault('self_addresses', self_ips)
  return Listener(create_app(*args, **kwargs), DOOR_SOCKET)
