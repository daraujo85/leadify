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
                        classificacao: dict, acao_tomada: str) -> None:
    """
    Adiciona uma entrada à lista de interações do lead e salva atomicamente.
    Sempre faz append (nunca sobrescreve histórico). Atualiza contato_ativo
    só quando classificacao["novo_contato"] não é None e tem pelo menos um
    campo de contato válido (email ou whatsapp — nome/cargo sozinhos não
    bastam pra "atualizar o contato de verdade", já que não dá pra disparar
    mensagem sem e-mail ou telefone).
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


if __name__ == "__main__":
    # Smoke test do próprio módulo (Task 5, Step 3 do plano).
    registrar_interacao("teste-id", "whatsapp", "oi",
                       {"intencao": "outro", "novo_contato": None, "resumo": "teste"},
                       "status mantido")
    assert contato_atual("teste-id") is None, "sem novo_contato, não deveria mudar"
    assert ja_processado("teste-id", "whatsapp", 0) is True, "já tem registro mais novo"
    print("OK — smoke test passou. Lembre de limpar a entrada 'teste-id' de .funil-interacoes.json.")
