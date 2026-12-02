#!/bin/bash
# Publica o Leadify: rebuilda o React, sincroniza para o local permitido pelo
# TCC do macOS (~/Desktop é bloqueado para LaunchAgents) e reinicia o serviço.
# LAUNCHD_LABEL e PUBLIC_URL são específicos do ambiente de cada instalação
# — defina antes de rodar (ex: export LAUNCHD_LABEL=com.exemplo.leadify).
set -e
ORIGEM="$(cd "$(dirname "$0")/.." && pwd)"
DEST="$HOME/Library/Application Support/leadify"
LAUNCHD_LABEL="${LAUNCHD_LABEL:?defina LAUNCHD_LABEL (ex: com.exemplo.leadify)}"
PUBLIC_URL="${PUBLIC_URL:-}"

echo "→ build do React"
# O front-end hoje é JS embutido em scripts/dash.py — o app React (dash-app)
# foi removido. Se a pasta voltar a existir, o build continua valendo.
if [ -d "$ORIGEM/dash-app" ]; then
  ( cd "$ORIGEM/dash-app" && npx vite build --logLevel error )
else
  echo "  (sem dash-app — front-end embutido em dash.py)"
fi

echo "→ sincronizando para $DEST"
mkdir -p "$DEST"
rsync -a --delete "$ORIGEM/scripts/" "$DEST/scripts/" \
  --exclude '__pycache__' --exclude '*.pyc'
if [ -d "$ORIGEM/dash-app/dist" ]; then
  rsync -a --delete "$ORIGEM/dash-app/dist/" "$DEST/dash-app/dist/"
fi
# estado: preserva o que já está lá, copia só o que falta
for f in .validacao-progresso.json .cache-perfis.json .vocabulario.json \
         .validacao-estado.json .leadify-segredo; do
  [ -f "$ORIGEM/$f" ] && cp -n "$ORIGEM/$f" "$DEST/" 2>/dev/null || true
done

echo "→ reiniciando serviço"
launchctl kickstart -k "gui/$(id -u)/$LAUNCHD_LABEL" 2>/dev/null || {
  launchctl unload "$HOME/Library/LaunchAgents/$LAUNCHD_LABEL.plist" 2>/dev/null
  launchctl load "$HOME/Library/LaunchAgents/$LAUNCHD_LABEL.plist"
}
sleep 3
curl -s --max-time 8 http://127.0.0.1:8099/api/health && echo
[ -n "$PUBLIC_URL" ] && echo "publicado: $PUBLIC_URL"
