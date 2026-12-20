#!/usr/bin/env bash
# Copia el plugin «jacinto-puente» a las bóvedas y lo deja activado en community-plugins.json.
# Después: en Obsidian, Ctrl+P → «Reload app without saving» (o reiniciar Obsidian) en cada bóveda.
set -euo pipefail
aqui="$(cd "$(dirname "$0")" && pwd)"
for v in "${@:-$HOME/Documents/obsidian-vault $HOME/Documents/vault-personal}"; do
  for b in $v; do
    d="$b/.obsidian/plugins/jacinto-puente"
    mkdir -p "$d"
    cp "$aqui/manifest.json" "$aqui/main.js" "$d/"
    python3 - "$b/.obsidian/community-plugins.json" <<'PY'
import json, sys, pathlib
p = pathlib.Path(sys.argv[1])
l = json.loads(p.read_text()) if p.exists() else []
if "jacinto-puente" not in l:
    l.append("jacinto-puente")
    p.write_text(json.dumps(l, indent=2) + "\n")
print(p, l[-3:])
PY
  done
done
