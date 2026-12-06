#!/bin/sh
# Look for secrets in the working tree. Prints every hit. Exit 0 = no hits, 1 = hits.
# Runs gitleaks if it is installed, then a grep for common patterns.
# Skips tests/, *.example and Odoo view XML (field names, dummy values). Read any hit and judge it.
# Usage: scripts/check-secrets.sh [directory]   (default: repository root)
set -u
ROOT=${1:-$(cd "$(dirname "$0")/.." && pwd)}
cd "$ROOT" || exit 2
HITS=0

if command -v gitleaks >/dev/null 2>&1; then
    echo "== gitleaks"
    gitleaks detect --no-git --source . --redact --no-banner || HITS=1
else
    echo "== gitleaks not installed (skipped). Install it for a deeper scan."
fi

EX='--exclude=check-secrets.sh --exclude-dir=.git --exclude-dir=node_modules --exclude-dir=__pycache__ --exclude=sip.js --exclude-dir=tests --exclude=*.example --exclude=*.xml --exclude=*.md'

scan() {
    label=$1; shift
    out=$(grep -rnE $EX "$@" . 2>/dev/null)
    if [ -n "$out" ]; then
        echo "== $label"
        echo "$out"
        HITS=1
    fi
}

scan "private keys" -e '-----BEGIN [A-Z ]*PRIVATE KEY-----'
scan "AWS access keys" -e 'AKIA[0-9A-Z]{16}' -e 'aws_secret_access_key'
scan "password assignments (not a placeholder)" \
    -e 'password[[:space:]]*=[[:space:]]*["'"'"'][^"'"'"'$\{<[:space:]]{6,}'
scan "long hex or token strings assigned to secret/token/key" \
    -e '(secret|token|api_key|apikey)[[:space:]]*[=:][[:space:]]*["'"'"']?[0-9a-fA-F]{32,}'

if [ "$HITS" -eq 0 ]; then echo "no hits"; fi
exit "$HITS"
