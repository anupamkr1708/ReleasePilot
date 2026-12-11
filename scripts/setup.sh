#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p -m 700 .rp
if [[ -x .rp/node/bin/node && -x .rp/node/bin/npm ]]; then export PATH="$PWD/.rp/node/bin:$PATH"; fi
# Use distribution prerequisites only; installs inside this project and the user's browser cache.
command -v python3 >/dev/null || { echo 'Install python3 and python3-venv first (see SETUP.md).'; exit 2; }
if ! command -v uv >/dev/null; then
  python3 -m venv .rp/bootstrap
  .rp/bootstrap/bin/python -m pip install --disable-pip-version-check 'uv==0.13.12'
  UV="$PWD/.rp/bootstrap/bin/uv"
else
  UV="$(command -v uv)"
fi
"$UV" python install 3.11
"$UV" venv --allow-existing --python 3.11 .venv
"$UV" sync --locked
if ! command -v npm >/dev/null || ! command -v node >/dev/null || ! node -e 'process.exit(Number(process.versions.node.split(".")[0]) >= 20 ? 0 : 1)'; then
  # Use npm-distributed Node and npm inside this project, independent of Ubuntu's old Node.
  .venv/bin/python -m ensurepip --upgrade
  .venv/bin/python -m pip install 'nodeenv==1.9.1'
  .venv/bin/nodeenv --node=22.16.0 .rp/node
  export PATH="$PWD/.rp/node/bin:$PATH"
fi
npm ci --ignore-scripts --no-audit --no-fund
node node_modules/playwright/cli.js install --with-deps --no-shell chromium
.venv/bin/python -m pytest -q
echo 'Ready. See docs/DEMO.md. QA launcher: bash scripts/qa run standard'
