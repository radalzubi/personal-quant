#!/bin/zsh
set -eu
cd "${0:A:h}"
export PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2
workdir="${PQ_HOME:-$HOME/Library/Application Support/PersonalQuant}"
mkdir -p "$workdir"
python3 -m quant.bootstrap "$workdir/research.sqlite"
python3 -m quant collect --db "$workdir/research.sqlite"
python3 -m quant dashboard --db "$workdir/research.sqlite" --out "$workdir/Dashboard.html"
open "$workdir/Dashboard.html"
