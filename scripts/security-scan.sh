#!/usr/bin/env bash
# Dependency audit, static checks, and a secret scan of the working tree.
set -euo pipefail

repo_root=$(cd "$(dirname "$0")/.." && pwd)
allowlist="$repo_root/security/pip-audit-allowlist.txt"
audit_args=()
today=$(date -u +%F)
# Workspace packages are editable local source, not distributions from PyPI.
# Their installed third-party dependencies are still audited.
audit_command=(uv run pip-audit --skip-editable)

while IFS='|' read -r vulnerability expiry _reason; do
    [[ -z "${vulnerability//[[:space:]]/}" || "$vulnerability" == \#* ]] && continue
    vulnerability=${vulnerability//[[:space:]]/}
    expiry=${expiry//[[:space:]]/}
    [[ -n "$expiry" && "$expiry" > "$today" ]] || {
        echo "security-scan: expired or malformed pip-audit allowlist entry: $vulnerability" >&2
        exit 1
    }
    audit_args+=(--ignore-vuln "$vulnerability")
done < "$allowlist"
if [[ ${#audit_args[@]} -eq 0 ]]; then
    audit_args=(--ignore-vuln "PYSEC-0000-0000")
fi
audit_command+=("${audit_args[@]}")
(( ${#audit_command[@]} )) || { echo "security-scan: audit command is empty" >&2; exit 1; }
(cd "$repo_root" && "${audit_command[@]}")
(cd "$repo_root" && uv run bandit --configfile security/bandit.yaml -r packages -x '*/tests/*,*/bench/*')

command -v docker >/dev/null 2>&1 || {
    echo "security-scan: Docker is required for the pinned gitleaks check" >&2
    exit 1
}
docker run --rm -v "$repo_root:/repo:ro" zricethezav/gitleaks:v8.28.0 \
    dir /repo --config /repo/.gitleaks.toml --redact
