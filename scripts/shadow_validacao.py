#!/usr/bin/env python3
"""
Contador de validação do shadow mode do agente BANT.

Decisão do Diego (2026-12-02): desligar o shadow mode automaticamente
depois de 10 aprovações CONSECUTIVAS sem edição (o Diego aprovou a
resposta sugerida como estava, sem reescrever) — sinal de que a
qualidade das respostas está boa o bastante pra confiar sem revisão
item a item. Qualquer edição (o Diego reescreveu o texto) zera a
contagem: ainda não está maduro o suficiente.

Estado em `.agente-bant-validacao.json`, gravação atômica (tmp +
replace), mesmo padrão do resto do projeto.
"""
import json
import time
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
ARQUIVO = RAIZ / ".agente-bant-validacao.json"

META_APROVACOES_SEM_EDICAO = 10


def _carregar() -> dict:
    if not ARQUIVO.exists():
        return {"consecutivas_sem_edicao": 0, "desligado_em": None, "historico": []}
    try:
        d = json.loads(ARQUIVO.read_text(encoding="utf-8"))
    except Exception:
        return {"consecutivas_sem_edicao": 0, "desligado_em": None, "historico": []}
    d.setdefault("consecutivas_sem_edicao", 0)
    d.setdefault("desligado_em", None)
    d.setdefault("historico", [])
    return d


def _salvar(d: dict) -> None:
    tmp = ARQUIVO.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(ARQUIVO)


def ja_desligou() -> bool:
    """True se a meta já foi atingida alguma vez (não repete o aviso)."""
    return bool(_carregar().get("desligado_em"))


def registrar_aprovacao(company_id: str, editado: bool) -> dict:
    """
    Registra uma decisão do Diego sobre uma resposta sugerida.

    `editado=True` zera o contador (o Diego reescreveu o texto, ainda
    não está maduro). `editado=False` incrementa — ao atingir a meta,
    marca `desligado_em` (quem lê esse estado decide o que fazer com a
    env var AGENTE_BANT_SHADOW; este módulo só CONTA, não mexe em env
    var de processo em execução).

    Devolve o estado atualizado (dict).
    """
    d = _carregar()
    if editado:
        d["consecutivas_sem_edicao"] = 0
    else:
        d["consecutivas_sem_edicao"] += 1

    d["historico"].append({
        "company_id": company_id,
        "editado": editado,
        "contagem_apos": d["consecutivas_sem_edicao"],
        "em": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })
    d["historico"] = d["historico"][-200:]  # não deixa crescer sem limite

    atingiu_agora = (not d.get("desligado_em")
                     and d["consecutivas_sem_edicao"] >= META_APROVACOES_SEM_EDICAO)
    if atingiu_agora:
        d["desligado_em"] = time.strftime("%Y-%m-%dT%H:%M:%S")

    _salvar(d)
    d["_atingiu_agora"] = atingiu_agora
    return d


def status() -> dict:
    """Estado atual: quantas consecutivas, se já atingiu a meta."""
    d = _carregar()
    return {
        "consecutivas_sem_edicao": d["consecutivas_sem_edicao"],
        "meta": META_APROVACOES_SEM_EDICAO,
        "desligado_em": d.get("desligado_em"),
    }


if __name__ == "__main__":
    # Smoke test — usa um arquivo temporário, não mexe no estado real.
    # sys.modules[__name__] (não um re-import) pra reatribuir o ARQUIVO do
    # MESMO objeto de módulo que as funções acima enxergam.
    import sys
    import tempfile

    _mod = sys.modules[__name__]
    original = ARQUIVO
    tmp_dir = tempfile.mkdtemp()
    _mod.ARQUIVO = Path(tmp_dir) / "teste.json"

    try:
        for i in range(9):
            r = registrar_aprovacao(f"lead-{i}", editado=False)
            assert r["_atingiu_agora"] is False, r
        assert status()["consecutivas_sem_edicao"] == 9

        # edição zera
        r = registrar_aprovacao("lead-edit", editado=True)
        assert status()["consecutivas_sem_edicao"] == 0

        for i in range(10):
            r = registrar_aprovacao(f"lead2-{i}", editado=False)
        assert r["_atingiu_agora"] is True, r
        assert status()["desligado_em"] is not None

        # depois de atingir, continua contando mas não "atinge de novo"
        r2 = registrar_aprovacao("lead3", editado=False)
        assert r2["_atingiu_agora"] is False

        print("OK — smoke test do contador de validação do shadow mode passou.")
    finally:
        _mod.ARQUIVO = original
