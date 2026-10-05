#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$repo_root"

venv/bin/python reports/diagnostics/audit_ou_ev_shadow_20261002.py
venv/bin/python reports/diagnostics/audit_ou_lambda_decomposition_20261002.py
venv/bin/python -m backend.tools.ou_edge_ceiling_shadow
venv/bin/python -m backend.tools.ou_head_to_head_replay
