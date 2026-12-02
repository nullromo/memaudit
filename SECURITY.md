# Security policy

## Supported versions

memaudit has no releases. Fixes go on `main`, so only the latest commit there is
supported.

## Reporting a vulnerability

Please report vulnerabilities privately, not in a public issue:

- Option 1: use "Report a vulnerability" on the Security tab:
  https://github.com/nullromo/memaudit/security/advisories/new
- Option 2: e-mail kylerobertkovacs@gmail.com

Include what an attacker could do, how to reproduce it, and the commit you
tested.

## What memaudit touches

To help judge what's in scope, memaudit:

- reads `/proc/meminfo` and, for each process, `/proc/<pid>/status`, `comm`,
  `cmdline`, and `cgroup`
- runs `docker ps` to look up container names for its groups, and `tmux` for
  `--pane`
- writes only to the terminal; it doesn't write files or use the network
