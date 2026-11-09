#!/bin/bash
#SBATCH --job-name=lumilake-v0110-groups
#SBATCH --partition=normal
#SBATCH --cpus-per-task=8
#SBATCH --mem=12G
#SBATCH --time=00:45:00
#SBATCH --output=05e-lumilake-v0110-%j.out
#SBATCH --error=05e-lumilake-v0110-%j.err

# Installs the venv of the Lumilake v0.1.10 tree used by the stack-v0110 copy
# of the stack. v0.1.10 installs no default dependency groups: the server
# runtime is the `server-runtime` group and the CLI the `cli` extra. --frozen
# installs exactly uv.lock. Submit from ~/slurm so the logs land there.
set -Eeuo pipefail
umask 077
slurm_log_dir="${SLURM_SUBMIT_DIR:-$PWD}"
for slurm_log in \
    "$slurm_log_dir/05e-lumilake-v0110-${SLURM_JOB_ID}.out" \
    "$slurm_log_dir/05e-lumilake-v0110-${SLURM_JOB_ID}.err"; do
    [ ! -e "$slurm_log" ] || chmod 600 "$slurm_log"
done
unset slurm_log slurm_log_dir
export PATH="$HOME/.local/bin:$PATH"
# The stack starts Lumilake from the tree's own .venv, so no inherited setting
# may point uv at another environment.
unset UV_PROJECT_ENVIRONMENT VIRTUAL_ENV
lumilake_src="${STACK_LUMILAKE_SRC:-$HOME/src/Lumilake-v0110}"
stack_dir="${STACK_DIR:-$HOME/lakehouse/stack-v0110}"
cd "$lumilake_src"

uv --version
uv sync --frozen --python 3.12 --group server-runtime --extra cli --extra hook

uv run --no-sync python - "$lumilake_src/.venv" <<'PY'
import os
import sys
from importlib.metadata import version

import fastapi, flowmesh, lumid_hooks, lumilake_hook, pandas, uvicorn  # noqa: F401

venv = os.path.realpath(sys.argv[1])
assert os.path.realpath(sys.prefix) == venv, f"interpreter {sys.prefix} is not {venv}"
print(f"venv {venv}")

pins = {
    "lumilake-sdk": "0.1.10",
    "flowmesh-sdk": "0.1.13",
    "lumid-hooks": "0.2.0",
}
for dist, expected in pins.items():
    found = version(dist)
    assert found == expected, f"{dist} {found} != {expected}"
    print(f"{dist} {found}")
print("server-runtime OK")
PY

# The server import reads the same environment the stack gives the service.
# shellcheck disable=SC1091
source "$stack_dir/stack-env.sh"
uv run --no-sync env PYTHONPATH=src python -c \
    "import lumilake_server.main, lumilake_server.dynamic.driver; print('lumilake_server import OK')"
uv run --no-sync lumilake --help >/dev/null

echo "=== LUMILAKE_V0110_GROUPS_OK on $(hostname) ==="
