#!/usr/bin/env python3
"""Configuração local do Leadify (.leadify-config.json na raiz).

Pequeno de propósito: só o que o admin precisa trocar sem editar código.
Hoje: a conta Instagram esperada (usada na verificação antes de cada envio).
"""
import json
import re
from pathlib import Path

CONFIG_FILE = Path(__file__).resolve().parent.parent / ".leadify-config.json"
DEFAULT_INSTAGRAM_CONTA = "devsyncoficial"

_RE_CONTA = re.compile(r"^[a-z0-9._]{2,30}$")


def normalizar_conta(valor):
    """'@DevSync_Oficial' -> 'devsync_oficial'. Vazio se inválido."""
    v = (valor or "").strip().lstrip("@").lower()
    return v if _RE_CONTA.match(v) else ""


def carregar():
    if not CONFIG_FILE.exists():
        return {}
    try:
        dados = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        return dados if isinstance(dados, dict) else {}
    except Exception:
        return {}


def conta_instagram():
    return normalizar_conta(carregar().get("instagram_conta")) or DEFAULT_INSTAGRAM_CONTA


def salvar(**campos):
    atual = carregar()
    atual.update(campos)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(atual, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_FILE)
    return atual
