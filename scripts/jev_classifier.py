#!/usr/bin/env python3
"""
Classificador JEV / TypeSafe (System One) — primeiro estágio da cascata de
validação de leads.

Por que ele vem primeiro: responde em ~1,5s, sem cota local, e acerta com
confiança alta os casos óbvios. Só quando a confiança é baixa é que vale gastar
um modelo local (que leva 40-60s).

Limite conhecido: o mesmo perfil pode pontuar 0,89 numa chamada e 0,36 noutra,
dependendo de como o texto é resumido. Por isso a confiança alta é exigida —
decisão confiante do JEV, não "achismo rápido".

API (descoberta por engenharia reversa do JEV engine):
  POST https://api.typesafe.ai/v1/systemone
  {
    "model": "jev-latest",
    "state": "<texto observado>",
    "questions": {
      "<id>": {
        "type": "choice",
        "criteria": {"<opcao>": "<descrição da opção>", ...},
        "options": ["<opcao>", ...]
      }
    }
  }
  → {"answers": {"<id>": {"choice": "...", "confidence": 0.0, "probabilities": {...}}}}
"""
import json
import os
import urllib.request
from pathlib import Path

ENDPOINT = "https://api.typesafe.ai/v1/systemone"
MODELO = "jev-latest"
TIMEOUT = 8  # o serviço foi feito para ~1,5s; damos folga

# Abaixo disso o JEV não decide — a cascata segue para o próximo estágio.
CONFIANCA_MINIMA = 0.85


def carregar_chave():
    """Ordem: env > ~/.claude/secrets/typesafe.env > settings.json."""
    for var in ("JEV_API_KEY", "TYPESAFE_API_KEY"):
        if os.environ.get(var):
            return os.environ[var].strip()
    arq = Path.home() / ".claude/secrets/typesafe.env"
    if arq.exists():
        for linha in arq.read_text().splitlines():
            if "=" in linha and not linha.startswith("#"):
                k, v = linha.split("=", 1)
                if k.strip() in ("TYPESAFE_API_KEY", "JEV_API_KEY"):
                    return v.strip().strip('"').strip("'")
    try:
        cfg = json.loads((Path.home() / ".claude/settings.json").read_text())
        env = cfg.get("env") or {}
        return (env.get("TYPESAFE_API_KEY") or env.get("JEV_API_KEY") or "").strip()
    except Exception:
        return ""


def disponivel():
    return bool(carregar_chave())


def classificar_jit(alvo, texto, chave=None, contexto=""):
    """Pergunta ao JEV se o perfil corresponde ao alvo.

    Devolve dict {veredito, confianca, probabilidades, modelo} ou None se o
    serviço falhar. Nunca levanta exceção: a cascata continua sem ele.
    """
    chave = chave or carregar_chave()
    if not chave:
        return None

    alvo = (alvo or "alvo").strip()
    nao_alvo = f"nao_{alvo}"
    explicacao = f" ({contexto})" if contexto else ""
    estado = (texto or "").strip()[:3000]
    if len(estado) < 20:
        return None

    corpo = {
        "model": MODELO,
        "state": estado,
        "questions": {
            "q1": {
                "type": "choice",
                "criteria": {
                    alvo: f"O perfil e de {alvo}{explicacao} — o conteudo confirma isso",
                    nao_alvo: f"O perfil NAO e de {alvo} — e de pessoa, outro negocio ou outra coisa",
                },
                "options": [alvo, nao_alvo],
            }
        },
    }

    req = urllib.request.Request(
        ENDPOINT,
        data=json.dumps(corpo, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {chave}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            d = json.loads(r.read().decode("utf-8", errors="ignore"))
        a = (d.get("answers") or {}).get("q1") or {}
        escolha = a.get("choice")
        if escolha not in (alvo, nao_alvo):
            return None
        return {
            "veredito": "ALVO" if escolha == alvo else "FORA",
            "confianca": round(float(a.get("confidence") or 0), 2),
            "probabilidades": a.get("probabilities") or {},
            "modelo": d.get("model") or MODELO,
        }
    except Exception:
        return None


if __name__ == "__main__":
    import sys
    if not disponivel():
        sys.exit("Chave do JEV/TypeSafe não encontrada.")
    texto = " ".join(sys.argv[2:]) or "Perfil de teste"
    alvo = sys.argv[1] if len(sys.argv) > 1 else "escola"
    print(json.dumps(classificar_jit(alvo, texto), ensure_ascii=False, indent=2))
