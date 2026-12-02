"""KB de serviço travado: fonte única de fatos do produto.

carregar_kb() nunca lança exceção. Devolve None (fail-closed) se o arquivo não
existir ou o JSON for inválido. Consumidores tratam None como "sem KB: não
gerar resposta livre, sempre escalar".

Python 3.9 stdlib apenas.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

_KB_PADRAO = Path(__file__).resolve().parent / "kb_servico.json"

_CHAVES_SCHEMA = (
    "oferta_gratuita",
    "duracao_piloto",
    "estudajunto",
    "nunca_prometer",
    "link_institucional",
)


def carregar_kb(caminho: Path = None) -> dict | None:
    """Carrega o KB de serviço. Retorna None em qualquer falha."""
    try:
        alvo = Path(caminho) if caminho is not None else _KB_PADRAO
        with open(alvo, encoding="utf-8") as f:
            dados = json.loads(f.read())
        if not isinstance(dados, dict):
            return None
        return dados
    except Exception:
        return None


if __name__ == "__main__":
    kb = carregar_kb()
    assert kb is not None, "KB real não carregou"
    for chave in _CHAVES_SCHEMA:
        assert chave in kb, f"chave ausente no schema: {chave}"

    with tempfile.NamedTemporaryFile(
        "w", suffix=".json", delete=False, encoding="utf-8"
    ) as tmp:
        tmp.write("{ isto não é json válido")
        caminho_tmp = Path(tmp.name)
    try:
        assert carregar_kb(caminho_tmp) is None, "JSON malformado deveria devolver None"
    finally:
        caminho_tmp.unlink(missing_ok=True)

    assert carregar_kb(Path("/caminho/que/nao/existe/kb.json")) is None, \
        "arquivo ausente deveria devolver None"

    print("OK")
