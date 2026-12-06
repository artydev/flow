#!/bin/sh
# FlowPortal garde ses donnees (runs.jsonl, drafts.json, workflows/, output/, tmp/, documents/)
# dans le dossier de api.py. On execute donc depuis /app (volume persistant) :
#  - le code est resynchronise depuis l'image a chaque demarrage (mise a jour = rebuild) ;
#  - workflows/ n'est copie que s'il est absent, pour ne jamais ecraser vos modifications.
set -e
SRC=/opt/flowportal
DST=/app

if [ ! -d "$DST/workflows" ]; then
  cp -a "$SRC/workflows" "$DST/workflows"
fi
for item in "$SRC"/* "$SRC"/.[!.]*; do
  [ -e "$item" ] || continue
  name=$(basename "$item")
  case "$name" in workflows|output|tmp|documents|runs.jsonl|drafts.json|.git) continue ;; esac
  cp -a "$item" "$DST/"
done
mkdir -p "$DST/output" "$DST/tmp" "$DST/documents"
cd "$DST"
exec "$@"
