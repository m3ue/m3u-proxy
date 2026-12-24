#!/usr/bin/env bash
# Check dependencies for known vulnerabilities, like `composer security:scan` in the editor.
# CI runs this same script (.github/workflows/ci.yml), so a pass here means a pass there,
# unless a new advisory is published in between.
# Usage:
#   ./tools/security-scan.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

# Prefer this repo's venv, so another project's venv on PATH isn't used by mistake.
if [[ -x venv/bin/pip-audit ]]; then
    PIP_AUDIT=venv/bin/pip-audit
elif command -v pip-audit &>/dev/null; then
    PIP_AUDIT=pip-audit
else
    echo "pip-audit not found. Install it with: venv/bin/pip install pip-audit"
    exit 1
fi

echo "Auditing runtime dependencies (shipped in the image)..."
"$PIP_AUDIT" -r requirements.txt --skip-editable

echo "Auditing test dependencies..."
# No exceptions. If one is ever unavoidable, add `--ignore-vuln <id>` here for a
# test-only dependency, with a comment naming its tracking issue. Never for the
# runtime dependencies above: those ship in the image.
"$PIP_AUDIT" -r requirements-dev.txt --skip-editable

echo "Done."
