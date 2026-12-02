#!/usr/bin/env python3
"""
Histórico estruturado de interações do funil de vendas.

Task 5 do plano "Funil de Vendas + Leitura Automática de Respostas".
Arquivo: .funil-interacoes.json, gravação atômica (tmp + replace), mesmo
padrão já usado em fila_contato.salvar_estado.

Esquema:
{
  "<company_id>": {
    "interacoes": [
      {
        "canal": "whatsapp" | "instagram" | "email",
        "texto": str,
        "timestamp": float,
        "classificacao": {...},  # saída de classificar_resposta
        "acao_tomada": str,
        "em": str,  # ISO timestamp de quando foi processado
      },
      ...
    ],
    "contato_ativo": {"email": str|None, "whatsapp": str|None, "instagram": str|None} | None
  }
}
"""
import json
import time
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
ARQUIVO = RAIZ / ".funil-interacoes.json"


def carregar_interacoes() -> dict:
    """Carrega .funil-interacoes.json; {} se não existir ou corrompido."""
    if not ARQUIVO.exists():
        return {}
    try:
        return json.loads(ARQUIVO.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _salvar(dados: dict) -> None:
    tmp = ARQUIVO.with_suffix(".tmp")
    tmp.write_text(json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(ARQUIVO)


def registrar_interacao(company_id: str, canal: str, texto: str,
                        classificacao: dict, acao_tomada: str,
                        bant: dict = None, bot_detectado: bool = False) -> None:
    """
    Adiciona uma entrada à lista de interações do lead e salva atomicamente.
    Sempre faz append (nunca sobrescreve histórico). Atualiza contato_ativo
    só quando classificacao["novo_contato"] não é None e tem pelo menos um
    campo de contato válido (email ou whatsapp — nome/cargo sozinhos não
    bastam pra "atualizar o contato de verdade", já que não dá pra disparar
    mensagem sem e-mail ou telefone).

    `bant`/`bot_detectado` (agente BANT, opcionais, retrocompatíveis):
    estado de qualificação e sinal de bot/triagem automática, gravados
    junto da interação.
    """
    dados = carregar_interacoes()
    entrada = dados.setdefault(company_id, {"interacoes": [], "contato_ativo": None})

    entrada["interacoes"].append({
        "canal": canal,
        "texto": texto,
        "timestamp": time.time(),
        "classificacao": classificacao or {},
        "acao_tomada": acao_tomada,
        "em": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "bant": bant,
        "bot_detectado": bot_detectado,
    })

    novo_contato = (classificacao or {}).get("novo_contato")
    if isinstance(novo_contato, dict) and (novo_contato.get("email") or novo_contato.get("whatsapp")):
        entrada["contato_ativo"] = {
            "email": novo_contato.get("email"),
            "whatsapp": novo_contato.get("whatsapp"),
            "instagram": novo_contato.get("instagram"),
            "nome": novo_contato.get("nome"),
            "cargo": novo_contato.get("cargo"),
        }

    _salvar(dados)


def contato_atual(company_id: str):
    """Último contato ativo registrado para esse lead (dict), ou None se
    nunca foi substituído (ainda é o cadastro original do CRM)."""
    dados = carregar_interacoes()
    entrada = dados.get(company_id)
    if not entrada:
        return None
    return entrada.get("contato_ativo")


def ja_processado(company_id: str, canal: str, timestamp: float) -> bool:
    """True se já existe uma interação registrada para esse lead+canal com
    timestamp >= ao informado — evita reprocessar a mesma resposta."""
    dados = carregar_interacoes()
    entrada = dados.get(company_id)
    if not entrada:
        return False
    for inter in entrada.get("interacoes", []):
        if inter.get("canal") == canal and (inter.get("timestamp") or 0) >= timestamp:
            return True
    return False


def marcar_escalonamento(company_id: str, motivo: str, resposta_sugerida: str,
                         contexto: dict) -> None:
    """Marca o lead como aguardando aprovação humana. Grava motivo, a
    resposta que o agente sugeriu e um contexto livre (ex: canal, se
    envolve troca de contato) — consultado por escalonamento_pendente()
    e resolvido por resolver_escalonamento()."""
    dados = carregar_interacoes()
    entrada = dados.setdefault(company_id, {"interacoes": [], "contato_ativo": None})
    entrada["escalonamento_pendente"] = {
        "motivo": motivo,
        "resposta_sugerida": resposta_sugerida,
        "contexto": contexto or {},
        "em": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    _salvar(dados)


def escalonamento_pendente(company_id: str):
    """Devolve o escalonamento pendente do lead (dict) ou None."""
    dados = carregar_interacoes()
    entrada = dados.get(company_id)
    if not entrada:
        return None
    return entrada.get("escalonamento_pendente")


def resolver_escalonamento(company_id: str, aprovado: bool,
                          texto_final: str = None) -> None:
    """Limpa o escalonamento pendente do lead e registra a decisão do
    Diego (aprovado + texto final, que pode ser a resposta original ou
    uma reescrita)."""
    dados = carregar_interacoes()
    entrada = dados.setdefault(company_id, {"interacoes": [], "contato_ativo": None})
    entrada["escalonamento_pendente"] = None
    entrada["ultima_decisao_diego"] = {
        "aprovado": aprovado,
        "texto_final": texto_final,
        "em": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    _salvar(dados)


def lead_com_escalonamento_mais_recente():
    """company_id do lead com escalonamento pendente mais recente (por
    campo "em"), ou None se nenhum lead tiver escalonamento pendente."""
    dados = carregar_interacoes()
    melhor_cid, melhor_em = None, None
    for cid, entrada in dados.items():
        pend = entrada.get("escalonamento_pendente")
        if not pend:
            continue
        em = pend.get("em") or ""
        if melhor_em is None or em > melhor_em:
            melhor_cid, melhor_em = cid, em
    return melhor_cid


def contagem_bot_consecutivo(company_id: str) -> int:
    """Quantas interações seguidas (mais recentes primeiro) do lead
    vieram marcadas como bot_detectado=True, parando no primeiro False."""
    dados = carregar_interacoes()
    entrada = dados.get(company_id)
    if not entrada:
        return 0
    contagem = 0
    for inter in reversed(entrada.get("interacoes", [])):
        if inter.get("bot_detectado"):
            contagem += 1
        else:
            break
    return contagem


def escalonamentos_pendentes() -> list:
    """Todos os leads com escalonamento pendente, do mais recente pro mais
    antigo. Alimenta a fila "Respostas sugeridas aguardando aprovação" do
    painel — o Diego vê o texto integral antes de aprovar (por item)."""
    dados = carregar_interacoes()
    pendentes = []
    for cid, entrada in dados.items():
        pend = (entrada or {}).get("escalonamento_pendente")
        if not pend:
            continue
        bant = {}
        interacoes = (entrada or {}).get("interacoes") or []
        for inter in reversed(interacoes):
            if inter.get("bant"):
                bant = inter["bant"]
                break
        pendentes.append({
            "company_id": cid,
            "motivo": pend.get("motivo") or "",
            "resposta_sugerida": pend.get("resposta_sugerida") or "",
            "contexto": pend.get("contexto") or {},
            "em": pend.get("em") or "",
            "bant": bant,
        })
    pendentes.sort(key=lambda p: p.get("em") or "", reverse=True)
    return pendentes


if __name__ == "__main__":
    # Smoke test do próprio módulo (Task 5, Step 3 do plano).
    registrar_interacao("teste-id", "whatsapp", "oi",
                       {"intencao": "outro", "novo_contato": None, "resumo": "teste"},
                       "status mantido")
    assert contato_atual("teste-id") is None, "sem novo_contato, não deveria mudar"
    assert ja_processado("teste-id", "whatsapp", 0) is True, "já tem registro mais novo"

    # Smoke test do agente BANT (Task 3 do plano de 2026-12-01).
    registrar_interacao("teste-bant-1", "whatsapp", "oi",
                       {"intencao": "outro", "novo_contato": None, "resumo": "t"},
                       "nenhuma ação", bant={"authority": "coordenador"})
    assert escalonamento_pendente("teste-bant-1") is None

    marcar_escalonamento("teste-bant-1", "sentimento negativo",
                         "resposta sugerida aqui", {"canal": "whatsapp"})
    pend = escalonamento_pendente("teste-bant-1")
    assert pend is not None and pend["motivo"] == "sentimento negativo"
    assert lead_com_escalonamento_mais_recente() == "teste-bant-1"

    resolver_escalonamento("teste-bant-1", aprovado=True, texto_final="ok enviar")
    assert escalonamento_pendente("teste-bant-1") is None

    registrar_interacao("teste-bant-2", "instagram", "bot", {}, "nenhuma", bot_detectado=True)
    registrar_interacao("teste-bant-2", "instagram", "bot", {}, "nenhuma", bot_detectado=True)
    assert contagem_bot_consecutivo("teste-bant-2") == 2

    # limpeza das entradas de teste
    _dados = carregar_interacoes()
    for _cid in ("teste-id", "teste-bant-1", "teste-bant-2"):
        _dados.pop(_cid, None)
    _salvar(_dados)

    print("OK — smoke test passou.")
