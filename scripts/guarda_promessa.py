"""Guarda determinística pós-LLM contra promessas fora do KB de serviço.

Segunda trava do funil: roda DEPOIS da resposta do LLM e decide se ela pode
ser enviada direto ou deve ser escalada para aprovação humana. Não usa LLM.
"""
from __future__ import annotations

import re

MOTIVO_KB_INDISPONIVEL = "KB de serviço indisponível"

_REGEX_VALOR_REAIS = re.compile(r"R\$\s*\d", re.IGNORECASE)
_REGEX_PERCENTUAL = re.compile(r"\d+\s*%")


def violou_promessa(resposta_sugerida: str, kb: dict | None) -> tuple[bool, str]:
    """Retorna (True, motivo) se a resposta contém promessa que exige aprovação.

    Retorna (False, "") caso contrário. Fail-closed: KB ausente ou malformado
    sempre bloqueia. Nunca lança exceção.
    """
    try:
        if not kb or not isinstance(kb, dict):
            return True, MOTIVO_KB_INDISPONIVEL

        nunca_prometer = kb.get("nunca_prometer")
        if not isinstance(nunca_prometer, list):
            return True, MOTIVO_KB_INDISPONIVEL
        if any(not isinstance(t, str) or not t.strip() for t in nunca_prometer):
            return True, MOTIVO_KB_INDISPONIVEL

        texto = resposta_sugerida or ""
        if not isinstance(texto, str):
            texto = str(texto)

        if _REGEX_VALOR_REAIS.search(texto):
            return True, "valor em reais (R$) mencionado"

        if _REGEX_PERCENTUAL.search(texto):
            return True, "percentual (%) mencionado"

        texto_lower = texto.lower()
        for termo in nunca_prometer:
            termo_lower = termo.strip().lower()
            if termo_lower in texto_lower:
                return True, f"termo proibido no KB: '{termo.strip()}'"

        return False, ""
    except Exception:
        # Qualquer erro inesperado também falha fechado.
        return True, MOTIVO_KB_INDISPONIVEL


if __name__ == "__main__":
    KB_FAKE = {
        "oferta_gratuita": ["Robótica", "Front-End", "IA"],
        "duracao_piloto": "1 mês",
        "estudajunto": "tutor de reforço",
        "nunca_prometer": ["desconto", "contrato", "garantia de resultado"],
        "link_institucional": "https://garagemdocodigo.com.br",
    }

    def test_bloqueia_valor_em_reais():
        ok, motivo = violou_promessa("Posso te oferecer um desconto de R$ 50", KB_FAKE)
        assert ok is True

    def test_bloqueia_percentual():
        ok, motivo = violou_promessa("Consigo liberar 20% de desconto", KB_FAKE)
        assert ok is True

    def test_bloqueia_mencao_a_contrato():
        ok, motivo = violou_promessa("vamos assinar o contrato por 12 meses", KB_FAKE)
        assert ok is True

    def test_permite_resposta_dentro_do_kb():
        ok, motivo = violou_promessa(
            "O piloto é gratuito por 1 mês, com acesso ao EstudaJunto", KB_FAKE)
        assert ok is False

    def test_falha_fechada_sem_kb():
        ok, motivo = violou_promessa("qualquer coisa", None)
        assert ok is True

    for _teste in (
        test_bloqueia_valor_em_reais,
        test_bloqueia_percentual,
        test_bloqueia_mencao_a_contrato,
        test_permite_resposta_dentro_do_kb,
        test_falha_fechada_sem_kb,
    ):
        _teste()
    print("OK")
