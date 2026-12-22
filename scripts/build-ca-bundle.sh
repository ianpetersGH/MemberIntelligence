#!/usr/bin/env bash
# Build the CA bundle the deeds connectors need, and verify it before saying so.
#
# Why this exists: pad.tax.ny.gov (NYS ORPTS SalesWeb) presents only its leaf certificate
# and omits the intermediate that signed it. Browsers recover by chasing the certificate's
# Authority Information Access pointer; Python's urllib does not, so the connectors fail
# with CERTIFICATE_VERIFY_FAILED. certifi alone does not help — it ships roots, and what is
# missing is an intermediate.
#
# The intermediate is discovered from the AIA pointer on whatever leaf the server is
# *currently* presenting, never from a hardcoded URL. GlobalSign Atlas rotates its issuing
# CAs quarterly and the filename embeds the quarter, so a pinned URL is a scheduled outage
# on the next certificate renewal.
#
# This completes a chain; it does not weaken one. The intermediate still has to chain to a
# root already in certifi, and the script refuses to emit a bundle that does not verify.
set -euo pipefail

force=0
args=()
for arg in "$@"; do
    case $arg in
        --force) force=1 ;;
        *) args+=("$arg") ;;
    esac
done

endpoint=${MIP_COUNTY_DEEDS_BASE_URL:-https://pad.tax.ny.gov/api/nimu-pad-sales-web}
output=${args[0]:-.mip/ca-bundle.pem}

host=$(printf '%s' "$endpoint" | sed -E 's#^[a-zA-Z]+://##; s#[/:].*$##')
if [[ -z "$host" ]]; then
    echo "build-ca-bundle: could not read a host out of '$endpoint'" >&2
    exit 2
fi

workdir=$(mktemp -d)
trap 'rm -rf "$workdir"' EXIT

# Does the host verify against a bundle? One TLS handshake, no downloads.
verifies() {
    local bundle=$1
    [[ -s $bundle ]] || return 1
    local code
    code=$(openssl s_client -connect "${host}:443" -servername "$host" -CAfile "$bundle" \
        </dev/null 2>&1 | sed -n 's/^ *Verify return code: //p' | head -1)
    [[ $code == 0* ]]
}

echo "host                 $host"

# Idempotent by design, so a scheduled job can call this before every run. The staleness
# test is "does it still verify", not an age heuristic: that catches a renewed certificate
# the first time it appears rather than on whatever cadence someone guessed at.
if (( ! force )) && verifies "$output"; then
    absolute=$(cd "$(dirname "$output")" && printf '%s/%s' "$(pwd)" "$(basename "$output")")
    echo "bundle               current — $absolute"
    echo "verification         ok (nothing to do; pass --force to rebuild anyway)"
    exit 0
fi

if ! openssl s_client -connect "${host}:443" -servername "$host" </dev/null 2>/dev/null \
    > "$workdir/handshake.txt"; then
    echo "build-ca-bundle: could not reach ${host}:443" >&2
    exit 1
fi

if ! openssl x509 -in "$workdir/handshake.txt" -out "$workdir/leaf.pem" 2>/dev/null; then
    echo "build-ca-bundle: ${host} presented no parsable certificate" >&2
    exit 1
fi

# The AIA pointer on the leaf we were actually served — not a remembered URL.
issuer_url=$(openssl x509 -in "$workdir/leaf.pem" -noout -text \
    | sed -n 's#^ *CA Issuers - URI:##p' | head -1)

# The workspace interpreter, so the roots are the ones the connectors will actually load.
if ! certifi_pem=$(uv run python -m certifi 2>/dev/null); then
    if ! certifi_pem=$(python3 -m certifi 2>/dev/null); then
        echo "build-ca-bundle: certifi is not importable; run this from the repository root" >&2
        exit 2
    fi
fi
echo "certifi roots        $certifi_pem"

if [[ -z "$issuer_url" ]]; then
    # Some hosts do send a complete chain. If so there is nothing to add, and certifi on
    # its own is the right answer — but only if it actually verifies, checked below.
    echo "issuer URL           (none advertised; leaf carries no CA Issuers pointer)"
    cp "$certifi_pem" "$workdir/bundle.pem"
else
    echo "issuer URL           $issuer_url"
    if ! curl -fsS --max-time 30 -o "$workdir/intermediate.der" "$issuer_url"; then
        echo "build-ca-bundle: could not download the intermediate from $issuer_url" >&2
        exit 1
    fi
    # Served as DER in practice; accept PEM too rather than assuming.
    if ! openssl x509 -inform DER -in "$workdir/intermediate.der" -out "$workdir/intermediate.pem" 2>/dev/null; then
        if ! openssl x509 -in "$workdir/intermediate.der" -out "$workdir/intermediate.pem" 2>/dev/null; then
            echo "build-ca-bundle: the downloaded issuer is neither DER nor PEM" >&2
            exit 1
        fi
    fi
    echo "intermediate         $(openssl x509 -in "$workdir/intermediate.pem" -noout -subject | sed 's/^subject=//')"
    cat "$certifi_pem" "$workdir/intermediate.pem" > "$workdir/bundle.pem"
fi

# Prove it before claiming it. A bundle that does not verify is worse than no bundle,
# because it moves the failure to an unattended cron run weeks later.
if ! verifies "$workdir/bundle.pem"; then
    echo "build-ca-bundle: the assembled bundle does not verify ${host}" >&2
    exit 1
fi

mkdir -p "$(dirname "$output")"
cp "$workdir/bundle.pem" "$output"
absolute=$(cd "$(dirname "$output")" && printf '%s/%s' "$(pwd)" "$(basename "$output")")

echo "verification         ok"
echo
echo "Wrote $absolute"
echo "Export it for every process that runs a deeds pull:"
echo
echo "    export SSL_CERT_FILE=$absolute"
echo
echo "Re-run this script when the server's certificate is renewed; the intermediate that"
echo "signs the replacement will have a different name and URL."
