#!/usr/bin/env python3
"""
Estágio opcional de similaridade por embeddings.

Sinal adicional, nunca juiz único. Medido em perfis reais: separa escola de
negócio quando as faixas não se sobrepõem, mas academia pontuou acima do
tatuador — por isso só decide com limiar alto, e o resto vai para revisão.

Funciona sem lista de termos: é justamente onde a heurística falha por não
prever uma palavra ("berçário e educação infantil" pontua alto sem conter
nenhum termo exato da consulta).

Modelo: bge-m3 (multilíngue, roda local no Ollama).
"""
import json
import math
import urllib.request

OLLAMA = "http://127.0.0.1:11434"
MODELO = "bge-m3:latest"

# Limiares calibrados com casos reais (ver medição no projeto):
#   escola real 0.66-0.70 | curso/idiomas 0.51-0.58 | academia 0.50
#   tatuador 0.43-0.46
# Margem estreita: só decide com folga clara.
LIMIAR_ALVO = 0.62     # acima disso, provavelmente é o ramo buscado
LIMIAR_FORA = 0.42     # abaixo disso, provavelmente não é
TIMEOUT = 20


def _embed(texto, timeout=TIMEOUT):
    corpo = json.dumps({"model": MODELO, "input": texto}).encode()
    req = urllib.request.Request(
        f"{OLLAMA}/api/embed", data=corpo,
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read().decode())
    embs = d.get("embeddings") or []
    return embs[0] if embs else None


def _cos(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def consulta_do_vocabulario(vocab):
    """Monta o texto de referência a partir do vocabulário do termo."""
    partes = []
    partes += list(vocab.get("positivo") or [])[:20]
    return " ".join(partes)


def similaridade(texto_perfil, vocab):
    """Similaridade do perfil com o 'centro de massa' do vocabulário do termo.

    Devolve float 0..1, ou None se o modelo falhar. Nunca levanta exceção:
    um estágio opcional não pode derrubar a cascata.
    """
    consulta = consulta_do_vocabulario(vocab)
    if not consulta.strip() or not (texto_perfil or "").strip():
        return None
    try:
        return round(_cos(_embed(consulta), _embed(texto_perfil[:2000])), 4)
    except Exception:
        return None


def decidir(texto_perfil, vocab):
    """Aplica os limiares. Devolve (veredito, similaridade) ou (None, sim)."""
    sim = similaridade(texto_perfil, vocab)
    if sim is None:
        return None, None
    if sim >= LIMIAR_ALVO:
        return "ALVO", sim
    if sim <= LIMIAR_FORA:
        return "FORA", sim
    return None, sim   # zona cinzenta: não decide


def disponivel():
    try:
        with urllib.request.urlopen(f"{OLLAMA}/api/tags", timeout=8) as r:
            tags = json.loads(r.read().decode())
        return any(MODELO.split(":")[0] in m.get("name", "")
                   for m in tags.get("models", []))
    except Exception:
        return False


if __name__ == "__main__":
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from scripts.vocabulario import obter
    texto = " ".join(sys.argv[2:]) or "Perfil de teste"
    vocab = obter(sys.argv[1] if len(sys.argv) > 1 else "escola", silencioso=True)
    v, s = decidir(texto, vocab)
    print(json.dumps({"veredito": v, "similaridade": s}, ensure_ascii=False))
