#!/bin/sh
# Pacchettizza la skill gymbooking come .skill (zip con gymbooking/SKILL.md, senza voci di
# directory: l'upload di Claude le rifiuta). Uso: scripts/package_skill.sh [destinazione]
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
OUT=${1:-$ROOT/build/gymbooking.skill}
mkdir -p "$(dirname "$OUT")"
rm -f "$OUT"
cd "$ROOT/.claude/skills"
zip -rqD "$OUT" gymbooking -x '*.DS_Store'
unzip -l "$OUT"
