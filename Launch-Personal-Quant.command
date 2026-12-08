#!/bin/zsh
set -eu
cd "${0:A:h}"
export PYTHONDONTWRITEBYTECODE=1
export OMP_NUM_THREADS=2
export OPENBLAS_NUM_THREADS=2
workdir="${PQ_HOME:-$HOME/Library/Application Support/PersonalQuant}"
mkdir -p "$workdir"
python3 -m quant.bootstrap "$workdir/research.sqlite"
exec python3 -m quant desk --db "$workdir/research.sqlite" --open
