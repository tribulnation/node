"""Exchange accounts managed by tn-node: venues, request validation, engine config rendering.

Pure functions only (no I/O), shared by the HTTP side (``accounts_api``) and the root
helper (``ctl``). Secrets pass through here on their way into the engine's
``credentials.env``; no function returns them in anything meant for a client, and no error
message includes them.

The engine reads accounts once, at start, from ``engine.toml``'s ``[accounts.<id>]``
tables, with secrets as ``"$NAME"`` references resolved from its environment, which
systemd loads from ``/etc/tn-engine/credentials.env`` (``EnvironmentFile=``). tn-node owns
one delimited block in each of those two files; everything outside the blocks stays the
user's.
"""

import json
import re
import time
import tomllib
from dataclasses import dataclass
from typing_extensions import Any, Literal

Kind = Literal['agent', 'keys']
"""``agent``: the node generates the trading key and the user approves it in their wallet.
``keys``: the user pastes values made on the venue's site."""


@dataclass(frozen=True)
class Venue:
  id: str
  """The engine's venue id (``venue = ...`` in ``[accounts.*]``)."""
  family: str
  network: Literal['mainnet', 'testnet']
  kind: Kind


VENUES: dict[str, Venue] = {
  v.id: v
  for v in (
    Venue('hyperliquid', 'hyperliquid', 'mainnet', 'agent'),
    Venue('hyperliquid_testnet', 'hyperliquid', 'testnet', 'agent'),
    Venue('aster', 'aster', 'mainnet', 'agent'),
    Venue('aster_testnet', 'aster', 'testnet', 'agent'),
    Venue('lighter', 'lighter', 'mainnet', 'keys'),
    Venue('lighter_testnet', 'lighter', 'testnet', 'keys'),
    Venue('evedex', 'evedex', 'mainnet', 'keys'),
  )
}

LABEL_RE = re.compile(r'^[a-z][a-z0-9-]{0,23}$')
"""Account ids: lowercase letters, digits and hyphens (a valid bare TOML key, and one
env-var prefix per label because ``_`` is not allowed)."""
ADDRESS_RE = re.compile(r'^0x[0-9a-fA-F]{40}$')
EVM_KEY_RE = re.compile(r'^(0x)?[0-9a-fA-F]{64}$')
LIGHTER_KEY_RE = re.compile(r'^(0x)?[0-9a-fA-F]{80}$')
"""A Lighter API private key: 40 bytes of hex."""
TOKEN_RE = re.compile(r'^[A-Za-z0-9._~+/=:-]{16,512}$')
"""An opaque API key (EVEDEX): no quotes, spaces or ``#``, so it is safe in an env file."""

MAX_VALID_DAYS = 180
DEFAULT_VALID_DAYS = 180
DAY_MS = 86_400_000

TOML_BEGIN = (
  '# >>> tn-node accounts: managed from the Terminal; edits here are overwritten >>>'
)
TOML_END = '# <<< tn-node accounts <<<'
ENV_BEGIN = (
  '# >>> tn-node accounts: managed from the Terminal; edits here are overwritten >>>'
)
ENV_END = '# <<< tn-node accounts <<<'


class Invalid(Exception):
  """A request the node refuses; ``status`` and the message go back to the client.

  Messages name fields, never their values.
  """

  def __init__(self, status: int, reason: str):
    super().__init__(reason)
    self.status = status
    self.reason = reason


def venue_of(venue: str) -> Venue:
  if (v := VENUES.get(venue)) is None:
    raise Invalid(404, f'unknown venue; supported: {", ".join(VENUES)}')
  return v


def check_label(label: Any) -> str:
  if not isinstance(label, str) or not LABEL_RE.fullmatch(label):
    raise Invalid(
      400,
      'label: 1-24 characters, lowercase letters, digits and "-", starting with a letter',
    )
  return label


def env_name(label: str, field: str) -> str:
  """The environment variable holding one secret of one account."""
  return f'TN_ACCT_{label.upper().replace("-", "_")}_{field.upper()}'


def _only(body: dict[str, Any], allowed: set[str]) -> None:
  if extra := sorted(set(body) - allowed):
    raise Invalid(400, f'unknown fields: {", ".join(extra)}')


def _int(body: dict[str, Any], name: str, lo: int, hi: int) -> int:
  value = body.get(name)
  if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
    raise Invalid(400, f'{name}: an integer from {lo} to {hi}')
  return value


def _hexkey(value: Any, name: str, pattern: re.Pattern[str], what: str) -> str:
  if not isinstance(value, str) or not pattern.fullmatch(value):
    raise Invalid(400, f'{name}: {what}')
  return value.lower() if value.startswith('0x') else '0x' + value.lower()


@dataclass(frozen=True)
class GenerateRequest:
  owner: str
  valid_days: int


def parse_generate(venue: Venue, body: dict[str, Any]) -> GenerateRequest:
  """``POST /api/node/accounts/{venue}/generate``: ``{label, owner, valid_days?}``."""
  if venue.kind != 'agent':
    raise Invalid(400, f'{venue.id} keys are made on the venue; use PUT')
  _only(body, {'label', 'owner', 'valid_days'})
  check_label(body.get('label'))
  owner = body.get('owner')
  if not isinstance(owner, str) or not ADDRESS_RE.fullmatch(owner):
    raise Invalid(
      400, 'owner: the wallet address that will approve the key (0x + 40 hex)'
    )
  days = DEFAULT_VALID_DAYS
  if 'valid_days' in body:
    days = _int(body, 'valid_days', 1, MAX_VALID_DAYS)
  return GenerateRequest(owner=owner, valid_days=days)


@dataclass(frozen=True)
class Values:
  """What an account adds to the config: literal public fields and secret fields."""

  public: dict[str, Any]
  secrets: dict[str, str]


def accepts_put(venue: Venue) -> bool:
  """Whether ``PUT .../{venue}/{label}`` takes values made elsewhere: pasted keys, or a
  Hyperliquid agent key approved off the node (``tn accounts``)."""
  return venue.kind == 'keys' or venue.family == 'hyperliquid'


HL_PUT_FIELDS = {
  'owner',
  'network',
  'private_key',
  'agent_address',
  'agent_name',
  'expires_at_ms',
}
AGENT_NAME_RE = re.compile(r'^[A-Za-z0-9 ._:-]{1,64}$')


def checksum_address(value: Any, name: str) -> str:
  """``value`` as an EIP-55 address. All-lowercase or all-uppercase hex is accepted (it has
  no checksum); mixed case must be a valid checksum.

  Raises:
    Invalid: not an address, or a mixed-case address whose checksum is wrong.
  """
  from eth_utils.address import to_checksum_address

  if not isinstance(value, str) or not ADDRESS_RE.fullmatch(value):
    raise Invalid(400, f'{name}: an EVM address (0x + 40 hex)')
  good = to_checksum_address(value)
  digits = value[2:]
  if digits not in (digits.lower(), digits.upper()) and value != good:
    raise Invalid(400, f'{name}: the EIP-55 checksum (mixed case) is wrong')
  return good


def _parse_hl_agent(venue: Venue, body: dict[str, Any], *, preview: bool) -> Values:
  """A Hyperliquid agent key approved off the node (``tn accounts``): the same record
  ``generate`` stages. With ``preview`` (a dry run) only the fields given are checked."""
  _only(body, HL_PUT_FIELDS)
  public: dict[str, Any] = {}
  if 'owner' in body or not preview:
    public['owner'] = checksum_address(body.get('owner'), 'owner')
  if ('network' in body or not preview) and body.get('network') != venue.network:
    raise Invalid(400, f'network: must be "{venue.network}" for {venue.id}')
  if preview:
    return Values(public, {})
  key = _hexkey(
    body.get('private_key'), 'private_key', EVM_KEY_RE, '64 hex characters, 0x optional'
  )
  from eth_account import Account

  try:
    derived = Account.from_key(key).address
  except ValueError:  # zero, or not below the curve order
    raise Invalid(400, 'private_key: not a valid secp256k1 key') from None
  if 'agent_address' in body:
    given = checksum_address(body['agent_address'], 'agent_address')
    if given != derived:
      raise Invalid(400, 'agent_address: does not match private_key')
  public['agent_address'] = derived
  if 'agent_name' in body:
    if not isinstance(body['agent_name'], str) or not AGENT_NAME_RE.fullmatch(
      body['agent_name']
    ):
      raise Invalid(400, 'agent_name: 1-64 letters, digits, spaces or ._:-')
    public['agent_name'] = body['agent_name']
  if 'expires_at_ms' in body:
    public['expires_at_ms'] = _int(body, 'expires_at_ms', 0, 2**53)
  return Values(public, {'private_key': key})


def parse_put(
  venue: Venue,
  body: dict[str, Any],
  existing: Values | None,
  *,
  preview: bool = False,
) -> Values:
  """``PUT /api/node/accounts/{venue}/{label}`` for values made off the node.

  Lighter and EVEDEX: keys pasted from the venue's site; a secret left out on an existing
  account keeps its value. Hyperliquid: an agent key approved off the node
  (``{owner, network, private_key, agent_address?, agent_name?, expires_at_ms?}``); every
  PUT brings the key. ``preview`` (``?dry_run=true``) checks only the fields given and
  stages nothing (Lighter and EVEDEX bodies are not checked then).
  """
  if not accepts_put(venue):
    raise Invalid(400, f'{venue.id} uses a key made on the node; use POST .../generate')
  if venue.family == 'hyperliquid':
    return _parse_hl_agent(venue, body, preview=preview)
  if preview:
    return Values({}, {})
  old = existing or Values({}, {})
  if venue.family == 'lighter':
    _only(body, {'account_index', 'api_key_index', 'api_private_key'})
    public = {
      'account_index': _int(body, 'account_index', 0, 2**48),
      'api_key_index': _int(body, 'api_key_index', 0, 254),
    }
    if 'api_private_key' in body:
      key = _hexkey(
        body['api_private_key'],
        'api_private_key',
        LIGHTER_KEY_RE,
        '80 hex characters, 0x optional',
      )
      secrets = {'api_private_key': key}
    elif 'api_private_key' in old.secrets:
      secrets = {'api_private_key': old.secrets['api_private_key']}
    else:
      raise Invalid(400, 'api_private_key: required for a new account')
    return Values(public, secrets)
  if venue.family == 'evedex':
    _only(body, {'api_key', 'private_key'})
    secrets = dict(old.secrets)
    if 'api_key' in body:
      if not isinstance(body['api_key'], str) or not TOKEN_RE.fullmatch(
        body['api_key']
      ):
        raise Invalid(400, 'api_key: 16-512 characters, no spaces or quotes')
      secrets['api_key'] = body['api_key']
    if 'private_key' in body:
      if body['private_key'] is None:
        secrets.pop('private_key', None)
      else:
        secrets['private_key'] = _hexkey(
          body['private_key'],
          'private_key',
          EVM_KEY_RE,
          '64 hex characters, 0x optional',
        )
    if 'api_key' not in secrets:
      raise Invalid(400, 'api_key: required')
    return Values({}, secrets)
  raise Invalid(400, f'{venue.id}: not supported')  # pragma: no cover


# --- engine config ----------------------------------------------------------------------


def account_table(label: str, venue: Venue, values: Values) -> dict[str, Any]:
  """The ``[accounts.<label>]`` table: public values literally, secrets as ``$NAME``."""
  ref = {f: '$' + env_name(label, f) for f in values.secrets}
  table: dict[str, Any] = {'venue': venue.id}
  match venue.family:
    case 'hyperliquid':
      table |= {'address': values.public['owner'], 'private_key': ref['private_key']}
    case 'aster':
      table |= {'user': values.public['owner'], 'signer': ref['private_key']}
    case 'lighter':
      table |= {
        'account_index': values.public['account_index'],
        'api_key_index': values.public['api_key_index'],
        'api_private_key': ref['api_private_key'],
      }
    case 'evedex':
      table |= {k: ref[k] for k in ('api_key', 'private_key') if k in ref}
  return table


def _toml_value(v: Any) -> str:
  if isinstance(v, bool):
    return 'true' if v else 'false'
  if isinstance(v, int):
    return str(v)
  if isinstance(v, str):
    return json.dumps(
      v, ensure_ascii=True
    )  # a JSON string is a valid TOML basic string
  raise TypeError(type(v).__name__)


def render_toml_block(tables: dict[str, dict[str, Any]]) -> str:
  if not tables:
    return ''
  lines = [TOML_BEGIN]
  for label, table in tables.items():
    check_label(label)
    lines.append(f'[accounts.{label}]')
    lines += [f'{k} = {_toml_value(v)}' for k, v in table.items()]
    lines.append('')
  lines[-1] = TOML_END
  return '\n'.join(lines) + '\n'


def render_env_block(env: dict[str, str]) -> str:
  if not env:
    return ''
  for name, value in env.items():
    if not re.fullmatch(r'[A-Z][A-Z0-9_]*', name) or "'" in value or '\n' in value:
      raise Invalid(500, 'refusing to write an unsafe credentials.env line')
  body = [f"{k}='{v}'" for k, v in env.items()]
  return '\n'.join([ENV_BEGIN, *body, ENV_END]) + '\n'


def parse_env_block(text: str) -> dict[str, str]:
  """``{NAME: value}`` of the managed block in an env file (as :func:`render_env_block`
  writes it); ``{}`` without a block.

  Raises:
    Invalid: the block is damaged.
  """
  _, block = split_block(text, ENV_BEGIN, ENV_END)
  out: dict[str, str] = {}
  for line in block.splitlines():
    if m := re.fullmatch(r"([A-Z][A-Z0-9_]*)='([^'\n]*)'", line):
      out[m[1]] = m[2]
  return out


def split_block(text: str, begin: str, end: str) -> tuple[str, str]:
  """``(text without the managed block, the block)``.

  Raises:
    Invalid: a marker is missing, repeated or out of order (a hand edit broke the block).
  """
  lines = text.splitlines(keepends=True)
  starts = [i for i, ln in enumerate(lines) if ln.rstrip('\r\n') == begin]
  ends = [i for i, ln in enumerate(lines) if ln.rstrip('\r\n') == end]
  if not starts and not ends:
    return text, ''
  if len(starts) != 1 or len(ends) != 1 or ends[0] < starts[0]:
    raise Invalid(
      409, 'the tn-node block in the engine config is damaged; fix it by hand'
    )
  s, e = starts[0], ends[0]
  return ''.join(lines[:s] + lines[e + 1 :]), ''.join(lines[s : e + 1])


def splice(text: str, block: str, begin: str, end: str) -> str:
  """``text`` with its managed block replaced by ``block`` (appended at the end)."""
  rest, _ = split_block(text, begin, end)
  rest = rest.rstrip('\n')
  if not block:
    return rest + '\n' if rest else ''
  return (rest + '\n\n' if rest else '') + block


def user_accounts(toml_text: str) -> dict[str, str]:
  """Accounts defined outside the managed block: ``{id: venue}``.

  Raises:
    Invalid: the file is not valid TOML.
  """
  rest, _ = split_block(toml_text, TOML_BEGIN, TOML_END)
  try:
    data = tomllib.loads(rest)
  except tomllib.TOMLDecodeError:
    raise Invalid(409, 'engine.toml is not valid TOML; fix it by hand') from None
  accounts = data.get('accounts', {})
  if not isinstance(accounts, dict):
    return {}
  return {
    k: str(v.get('venue', '?')) if isinstance(v, dict) else '?'
    for k, v in accounts.items()
  }


def compose(
  toml_text: str, env_text: str, accounts: dict[str, tuple[Venue, Values]]
) -> tuple[str, str]:
  """New ``engine.toml`` and env-file texts with ``accounts`` as the managed blocks.

  Raises:
    Invalid: a label is also defined by hand, or the result does not parse.
  """
  mine = user_accounts(toml_text)
  if clash := sorted(set(mine) & set(accounts)):
    raise Invalid(409, f'engine.toml already defines account {clash[0]} by hand')
  tables = {lb: account_table(lb, v, vals) for lb, (v, vals) in accounts.items()}
  env = {
    env_name(lb, f): s
    for lb, (_, vals) in accounts.items()
    for f, s in vals.secrets.items()
  }
  new_toml = splice(toml_text, render_toml_block(tables), TOML_BEGIN, TOML_END)
  new_env = splice(env_text, render_env_block(env), ENV_BEGIN, ENV_END)
  try:
    parsed = tomllib.loads(new_toml)
  except tomllib.TOMLDecodeError:
    raise Invalid(409, 'engine.toml would not parse with the accounts added') from None
  for label, table in tables.items():
    if parsed.get('accounts', {}).get(label) != table:
      raise Invalid(409, f'engine.toml would not hold account {label} as written')
  return new_toml, new_env


# --- wallet approvals (what the Terminal asks the user's wallet to sign) ----------------

HL_API = {
  'mainnet': 'https://api.hyperliquid.xyz',
  'testnet': 'https://api.hyperliquid-testnet.xyz',
}
HL_SIGNATURE_CHAIN = {'mainnet': 42161, 'testnet': 421614}
"""Arbitrum One / Arbitrum Sepolia: the chain id user-signed actions are signed under."""
ASTER_API = {
  'mainnet': 'https://fapi.asterdex.com',
  'testnet': 'https://fapi.asterdex-testnet.com',
}
ASTER_SIGNATURE_CHAIN = 56
"""``signatureChainId`` of Aster main-wallet management calls, on both networks."""
ZERO_ADDRESS = '0x' + '0' * 40
EIP712_DOMAIN = [
  {'name': 'name', 'type': 'string'},
  {'name': 'version', 'type': 'string'},
  {'name': 'chainId', 'type': 'uint256'},
  {'name': 'verifyingContract', 'type': 'address'},
]


def agent_name(venue: Venue, label: str, expires_ms: int) -> str:
  if venue.family == 'hyperliquid':
    # Hyperliquid reads "valid_until <ms>" in the name as the agent's expiry.
    return f'tn {label} valid_until {expires_ms}'
  return f'tn{label.replace("-", "")}'[:16]


def approval(
  venue: Venue,
  *,
  owner: str,
  agent_address: str,
  name: str,
  expires_ms: int,
  now_ms: int | None = None,
) -> dict[str, Any]:
  """What the owner's wallet must sign so the venue accepts the node's agent key."""
  now = int(time.time() * 1000) if now_ms is None else now_ms
  net = venue.network
  if venue.family == 'hyperliquid':
    chain = 'Mainnet' if net == 'mainnet' else 'Testnet'
    chain_id = HL_SIGNATURE_CHAIN[net]
    primary = 'HyperliquidTransaction:ApproveAgent'
    message = {
      'hyperliquidChain': chain,
      'agentAddress': agent_address,
      'agentName': name,
      'nonce': now,
    }
    return {
      'kind': 'hyperliquid.approveAgent',
      'signer': owner,
      'expires_at_ms': expires_ms,
      'typed_data': {
        'domain': {
          'name': 'HyperliquidSignTransaction',
          'version': '1',
          'chainId': chain_id,
          'verifyingContract': ZERO_ADDRESS,
        },
        'types': {
          'EIP712Domain': EIP712_DOMAIN,
          primary: [
            {'name': 'hyperliquidChain', 'type': 'string'},
            {'name': 'agentAddress', 'type': 'address'},
            {'name': 'agentName', 'type': 'string'},
            {'name': 'nonce', 'type': 'uint64'},
          ],
        },
        'primaryType': primary,
        'message': message,
      },
      'submit': {
        'method': 'POST',
        'url': HL_API[net] + '/exchange',
        'body': {
          'action': {
            'type': 'approveAgent',
            'signatureChainId': hex(chain_id),
            **message,
          },
          'nonce': now,
          'signature': '<{r, s, v} of the typed_data signature>',
        },
      },
      'how': (
        'eth_signTypedData_v4(signer, typed_data); split the signature into r, s (0x hex) '
        'and v (27/28), put it in submit.body.signature and POST submit.body to submit.url. '
        'To re-sign later, set message.nonce, action.nonce and body.nonce to the same new '
        'Date.now(). Hyperliquid answers {"status": "ok"} when the key is approved.'
      ),
    }
  if venue.family == 'aster':
    params = [
      ['user', owner],
      ['nonce', None],
      ['agentName', name],
      ['agentAddress', agent_address],
      ['expired', expires_ms],
      ['signatureChainId', ASTER_SIGNATURE_CHAIN],
      ['canSpotTrade', 'false'],
      ['canPerpTrade', 'true'],
      ['canWithdraw', 'false'],
    ]
    return {
      'kind': 'aster.registerAndApproveAgent',
      'signer': owner,
      'expires_at_ms': expires_ms,
      'params': params,
      'typed_data': {
        'domain': {
          'name': 'AsterSignTransaction',
          'version': '1',
          'chainId': ASTER_SIGNATURE_CHAIN,
          'verifyingContract': ZERO_ADDRESS,
        },
        'types': {
          'EIP712Domain': EIP712_DOMAIN,
          'Message': [{'name': 'msg', 'type': 'string'}],
        },
        'primaryType': 'Message',
        'message': {'msg': '<the query string>'},
      },
      'submit': {
        'method': 'POST',
        'url': ASTER_API[net]
        + '/fapi/v3/registerAndApproveAgent?<query>&signature=<sig>',
        'headers': {'content-type': 'application/x-www-form-urlencoded'},
      },
      'how': (
        'At signing time set nonce to Date.now() * 1000 (microseconds; Aster allows +-10 s), '
        'build query = new URLSearchParams(params) in this order, sign typed_data with '
        'message.msg = query, then POST to submit.url with the query and &signature=<0x sig> '
        'appended. The key can trade perps only: no spot, no withdrawals.'
      ),
    }
  raise Invalid(400, f'{venue.id}: no wallet approval')  # pragma: no cover
