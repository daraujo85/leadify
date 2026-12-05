#!/bin/bash
export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"
export WPP_COMPANY_SLUG="devsync"
export WPP_BASE_URL="https://wpp.boletoazap.dev.br/devsync"
export SEARX_URL="https://search.boletoazap.dev.br/search"
# processo nasce via launchd (sem shell interativo) -> nao herda ~/.zshrc.
# token do 9router local (classificador_resposta.py usa ANTHROPIC_AUTH_TOKEN).
TOKEN_9ROUTER="$(grep -m1 '^NINEROUTER_LOCAL_TOKEN=' "$HOME/.claude/secrets/9router-local.env" | cut -d= -f2-)"
[ -n "$TOKEN_9ROUTER" ] && export ANTHROPIC_AUTH_TOKEN="$TOKEN_9ROUTER"
# Shadow mode do agente BANT: nada é enviado ao lead sem aprovação
# individual do Diego (a fila aparece no painel). Tirar o "1" só depois
# de validar a qualidade das respostas sugeridas.
export AGENTE_BANT_SHADOW="${AGENTE_BANT_SHADOW:-1}"
# Numero do Diego (pra ele poder aprovar pelo WhatsApp). Nunca hardcoded.
# A linha do secrets.env pode ter comentario depois do valor -> corta no 1o espaco.
WPP_CONTACT_DIEGO="$(grep -m1 '^WPP_CONTACT_DIEGO=' "$HOME/.claude/secrets/whatsapp.env" \
  | cut -d= -f2- | cut -d' ' -f1 | tr -d '\"'"'" | tr -d '[:space:]')"
[ -n "$WPP_CONTACT_DIEGO" ] && export WPP_CONTACT_DIEGO="$WPP_CONTACT_DIEGO"
cd "/Users/diegoaraujo/Library/Application Support/leadify" || exit 1
exec /usr/bin/python3 scripts/dash.py --porta 8099
