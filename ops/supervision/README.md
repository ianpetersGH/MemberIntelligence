# Phase 8.9 supervision profiles

These checked templates run only the existing `mip` CLI through `scripts/mip-cron.sh`. Replace
`@MIP_ROOT@`, `@MIP_CONFIG@`, and `@MIP_ENV_FILE@` during installation; keep the environment file
outside the repository with mode `0600`. `MIP_PG_DSN` must be a runtime login with the narrow
`operational_writer` membership. It must not be the migration or activation principal.

The wrapper records a durable heartbeat only after a command succeeds. None of the units includes
a DSN, API key, token, or password in its arguments. The capture template's source name and inbox
path are placeholders to replace after the Phase 9 source contract is known.

Install either the systemd units, the launchd plists, or the equivalent `cron.example` lines — not
multiple schedulers for the same command.

The backup service also replaces
`@MIP_BACKUP_ENV_FILE@` with its separate protected environment file.
