"""Notificação de escalonamento e unblock via WhatsApp do Diego.

Quando uma conversa do funil sai da zona segura, o sistema escala para o Diego:
envia contexto + resposta sugerida por WhatsApp. A resposta dele (SIM ou texto
reescrito) é interpretada de volta por `processar_resposta_diego`.

Requisitos: Python 3.9, apenas stdlib.
"""

import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

try:
    from scripts.funil_interacoes import (
        escalonamento_pendente,
        lead_com_escalonamento_mais_recente,
        marcar_escalonamento,
        resolver_escalonamento,
    )
except ImportError:
    # STUB DE DESENVOLVIMENTO. Este fallback só é usado quando o módulo real
    # scripts/funil_interacoes.py não está disponível (ex.: testes isolados).
    # Em produção, o import acima resolve para o módulo real e este bloco é
    # ignorado. Mantém a mesma assinatura e o mesmo comportamento básico.
    #
    # _ESCALONAMENTOS: company_id -> {"motivo", "resposta_sugerida", "contexto", "em"}
    # A ordem de inserção define o "mais recente" (re-marcar move para o fim).
    _ESCALONAMENTOS: Dict[str, Dict[str, Any]] = {}

    def marcar_escalonamento(
        company_id: str, motivo: str, resposta_sugerida: str, contexto: dict
    ) -> None:
        _ESCALONAMENTOS.pop(company_id, None)
        _ESCALONAMENTOS[company_id] = {
            "motivo": motivo,
            "resposta_sugerida": resposta_sugerida,
            "contexto": contexto,
            "em": datetime.now().isoformat(),
        }

    def escalonamento_pendente(company_id: str) -> Optional[Dict[str, Any]]:
        dados = _ESCALONAMENTOS.get(company_id)
        return dict(dados) if dados is not None else None

    def resolver_escalonamento(
        company_id: str, aprovado: bool, texto_final: Optional[str] = None
    ) -> None:
        _ESCALONAMENTOS.pop(company_id, None)

    def lead_com_escalonamento_mais_recente() -> Optional[str]:
        if not _ESCALONAMENTOS:
            return None
        return next(reversed(_ESCALONAMENTOS))


WPP_SCRIPT = Path.home() / ".claude/skills/whatsapp-message/wpp.sh"

# Prefixos que o Diego costuma colocar antes do texto reescrito, ex.: "manda assim: ..."
_PREFIXO_RESPOSTA = re.compile(
    r"^\s*(manda|mande|envia|envie|segue|pode mandar)\s*"
    r"(assim|isso|essa|esse|a[ií])?\s*[:\-–]\s*",
    re.IGNORECASE,
)

# Respostas de aprovação simples, tolerando pontuação final ("sim.", "ok!", "sim,")
_APROVACOES = {"sim", "ok"}


def notificar_diego(
    company_id: str,
    nome_escola: str,
    motivo: str,
    resposta_sugerida: str,
    dry_run: bool = False,
) -> bool:
    """Envia ao Diego, via WhatsApp, o contexto do escalonamento e a resposta sugerida.

    Retorna True se a mensagem foi enviada (ou em dry_run, simulada). Nunca lança
    exceção: qualquer erro vira False.
    """
    try:
        if dry_run:
            return True

        numero = os.environ.get("WPP_CONTACT_DIEGO", "")
        if not numero:
            return False

        if not WPP_SCRIPT.exists():
            return False

        mensagem = (
            f"Escalonamento - {nome_escola}\n"
            f"Motivo: {motivo}\n\n"
            f"Resposta sugerida:\n{resposta_sugerida}\n\n"
            "Responda SIM pra aprovar, ou mande o texto que quer enviar no lugar."
        )

        subprocess.run(
            [str(WPP_SCRIPT), "send", numero, mensagem],
            check=True,
            capture_output=True,
            timeout=120,
        )
        return True
    except Exception:
        return False


def processar_resposta_diego(texto: str) -> Optional[Dict[str, Any]]:
    """Interpreta a resposta do Diego ao escalonamento pendente mais recente.

    - "sim"/"ok" (com ou sem pontuação final): aprova a resposta sugerida original
      (texto_final=None; o chamador busca a sugestão via escalonamento_pendente).
    - Qualquer outro texto: aprova com o texto reescrito pelo Diego.
    - Texto vazio, sem escalonamento pendente, ou erro: retorna None.

    Nunca lança exceção.
    """
    try:
        if texto is None or not texto.strip():
            return None

        company_id = lead_com_escalonamento_mais_recente()
        if company_id is None:
            return None

        normalizado = re.sub(r"[\s.,!?;:]+$", "", texto.strip().lower())
        if normalizado in _APROVACOES:
            return {"company_id": company_id, "aprovado": True, "texto_final": None}

        texto_final = _PREFIXO_RESPOSTA.sub("", texto.strip(), count=1).strip()
        if not texto_final:
            return None

        return {"company_id": company_id, "aprovado": True, "texto_final": texto_final}
    except Exception:
        return None


if __name__ == "__main__":
    marcar_escalonamento("teste-escalona", "trava BANT", "resposta original", {})

    d = processar_resposta_diego("sim")
    assert d == {"company_id": "teste-escalona", "aprovado": True, "texto_final": None}

    resolver_escalonamento("teste-escalona", aprovado=True)
    marcar_escalonamento("teste-escalona", "trava BANT", "resposta original", {})

    d2 = processar_resposta_diego("Oi, tudo bem? Vamos agendar uma call.")
    assert d2["aprovado"] is True
    assert "agendar uma call" in d2["texto_final"]

    resolver_escalonamento("teste-escalona", aprovado=True)

    assert processar_resposta_diego("sim") is None

    ok = notificar_diego("teste-escalona", "Escola Teste", "motivo teste", "resposta teste", dry_run=True)
    assert ok is True

    print("OK")
