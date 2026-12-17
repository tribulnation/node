# Security policy

## Reporting a vulnerability

Please don't open a public issue for a security problem. Report it privately on GitHub instead:

1. Go to the [Security tab](https://github.com/tribulnation/node/security) of this repository.
2. Click **Report a vulnerability** and describe the problem: what is affected, how to reproduce it, and what an attacker could do.

Only the maintainers can see the report. We aim to reply within 5 working days, and we'll keep you updated in the same thread until it's fixed. Once a fix is released, we publish an advisory and credit you unless you'd rather stay anonymous.

Examples of what we want to hear about: a way past `tn-node`'s owner check, token scopes or deny list; a way to reach the engine or `tn-node` from outside the tailnet, or the engine or the owner login from another user or program on the node; exchange keys or API tokens leaking into logs, responses or files other users can read; a way for `tn-node` to make the root helper (`tn-ctl`) do more than queue validated account changes; or anything that could place, change or cancel an order the user didn't ask for.

How the node is meant to be protected is described in [docs/security.md](docs/security.md).

## Supported versions

Fixes go into the latest release of `tribulnation-node` and the installer on `main`. Please update (`uv tool upgrade tribulnation-node && tn node install`, see [Update](docs/install.md#update)) before reporting.
