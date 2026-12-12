#!/bin/sh
# Example .vastpp/bootstrap.sh. `vastpp push` copies it to
# /workspace/<repo>/bootstrap.sh on the instance and runs it there as root, with
# bash, from that directory.
#
# This one makes a uv venv and installs the project, with the extra for the CUDA
# version of the driver if the project has one (as in jax[cuda12] and
# jax[cuda13]). Adapt it to your project.
set -ex

# Some images put an old system CUDA on LD_LIBRARY_PATH, where it shadows the
# CUDA libraries from pip wheels (e.g. `import jax` fails with "Unable to load
# cuSPARSE"). Drop it from here and from /etc/environment, for later sessions.
strip_cuda='s#/usr/local/cuda[^:"]*:##g; s#:?/usr/local/cuda[^:"]*##g'
LD_LIBRARY_PATH=$(printf '%s' "${LD_LIBRARY_PATH:-}" | sed -E "$strip_cuda")
export LD_LIBRARY_PATH
if [ -f /etc/environment ]; then
    sed -i -E "/^LD_LIBRARY_PATH=/ { $strip_cuda }" /etc/environment
fi

if ! command -v uv > /dev/null; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
fi

# CUDA major version reported by the driver ("12", "13", ...); empty if no GPU
CUDA_VERSION=$(nvidia-smi 2> /dev/null | grep -o 'CUDA Version: [0-9]*' | cut -d' ' -f3)
uv venv --python=3.14 --clear
if [ -n "$CUDA_VERSION" ]; then
    uv pip install -e ".[cuda${CUDA_VERSION}]"
else
    uv pip install -e .
fi
