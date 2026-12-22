#!/usr/bin/env bash
# Entry point for every scheduled mip run. Crontab calls this, not `uv run mip` directly.
#
#   15 2 * * *  cd /srv/mip/current && ./scripts/mip-cron.sh nightly >> .mip/nightly.log 2>&1
#
# It exists because a scheduled run needs two things a bare `uv run mip` does not supply:
# the environment file (the CLI never auto-loads one), and a current CA bundle for the
# deeds endpoint, whose host omits its TLS intermediate. Without the bundle the deeds pull
# fails every time; with a *stale* one it fails the first night after the certificate is
# renewed. Rebuilding it here — on every run, idempotently — is what stops that being a
# scheduled outage nobody is watching for.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
repo=$(pwd)

config=${MIP_CONFIG:-$repo/config.yaml}
bundle=${MIP_CA_BUNDLE:-$repo/.mip/ca-bundle.pem}
env_file=${MIP_ENV_FILE:-$repo/.env}

if [[ -f $env_file ]]; then
    set -a
    # shellcheck disable=SC1090
    . "$env_file"
    set +a
fi

export MIP_COUNTY_DEEDS_BASE_URL=${MIP_COUNTY_DEEDS_BASE_URL:-https://pad.tax.ny.gov/api/nimu-pad-sales-web}

# A missing or stale bundle must not take the whole run down. `mip nightly` has several phases,
# only one of which touches the deeds feed, and the connectors already degrade an
# unreachable source to UNKNOWN rather than inventing a silence (F3.7). Halting here would
# turn one unreachable free feed into a skipped delivery and a skipped retention report —
# strictly worse. So: try to refresh, warn loudly on the console and in the log if we
# cannot, and let the run proceed and degrade honestly.
if "$repo/scripts/build-ca-bundle.sh" "$bundle" >/dev/null 2>&1; then
    export SSL_CERT_FILE=$bundle
elif [[ -s $bundle ]]; then
    echo "mip-cron: WARNING could not refresh the CA bundle; using the existing $bundle." >&2
    echo "mip-cron: if the deeds pull reports a TLS chain error, run" >&2
    echo "mip-cron:   ./scripts/build-ca-bundle.sh $bundle --force" >&2
    export SSL_CERT_FILE=$bundle
else
    echo "mip-cron: WARNING no CA bundle at $bundle and it could not be built." >&2
    echo "mip-cron: the deeds feed will degrade to UNKNOWN this run; every other phase is" >&2
    echo "mip-cron: unaffected. Fix with ./scripts/build-ca-bundle.sh $bundle" >&2
fi

unit=
case ${1:-} in
    capture) unit=capture ;;
    detect) unit=detect ;;
    nightly) unit=nightly ;;
    weekly) unit=weekly ;;
    fastlane) unit=fastlane ;;
esac

uv run mip --config "$config" "$@"

# A successful supervised invocation writes its heartbeat only after the command returns
# successfully. The reference is a safe timestamp, never a DSN, token, or command line.
if [[ -n $unit ]]; then
    evidence_ref="supervision:${unit}:$(date -u +%Y%m%dT%H%M%SZ)"
    uv run mip --config "$config" operational heartbeat \
        --unit "$unit" --evidence-ref "$evidence_ref"
fi
