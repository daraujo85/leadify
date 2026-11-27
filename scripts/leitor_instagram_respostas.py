#!/usr/bin/env python3
"""
Leitor de respostas do Direct do Instagram para o funil de vendas.

Task 2 do plano "Funil de Vendas + Leitura Automática de Respostas".
ÚNICO leitor do projeto que depende do Chrome local autenticado (Instagram
não tem API oficial de leitura de DM no plano gratuito) — implementado e
testado pelo mantenedor na máquina do dono; os demais leitores (WhatsApp,
E-mail) rodam no worker remoto.

COMO FUNCIONA (DOM real do Instagram, medido em 2026-11-27):
  1. `listar_threads_inbox()` abre a inbox numa ABA NOVA e devolve as linhas
     de conversa (nome de exibição + preview + se está não lida).
  2. Para cada candidata, `abrir_thread_e_extrair(x, y)` abre OUTRA aba nova,
     clica na conversa (clique trusted via CDP), lê o @handle no cabeçalho
     (<a href="/handle/">) e a última mensagem RECEBIDA (bolha à esquerda),
     e fecha a aba.
  3. Casa o handle (ou, na falta, o nome de exibição normalizado) com um
     lead do CRM.

NOVA DETECÇÃO (não basta "não lida"): abrir uma conversa marca ela como
lida no Instagram. Se o orquestrador do funil falhar depois (LLM fora, CRM
fora), a resposta "some" das não lidas e nunca seria processada. Por isso
o leitor mantém um estado local (`.ig-inbox-estado.json`) com o último texto
visto por conversa: uma conversa é candidata se (a) está não lida OU (b) o
texto da última mensagem mudou em relação ao que foi visto por último.

REGRA OPERACIONAL: sempre aba nova, sempre fechar depois. Nunca reaproveitar
aba já aberta no Chrome do usuário, nunca empurrar rotina em aba de outro
app (o app do SessionFlow também é Chrome).

Uso:
  python3 scripts/leitor_instagram_respostas.py --teste
  python3 scripts/leitor_instagram_respostas.py --handles '{"escola.x": "company_id"}'
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.monitor_replies import (listar_threads_inbox, abrir_thread_e_extrair,
                                     normalizar)
from scripts.sync_schools_crm import api, PROJECT_ID

RAIZ = Path(__file__).resolve().parent.parent
ESTADO_LOCAL = RAIZ / ".ig-inbox-estado.json"

# Limite de conversas abertas por rodada — cada abertura é uma navegação
# real no Chrome do usuário.
MAX_CONVERSAS_POR_RODADA = 15


def _carregar_estado_local() -> dict:
    if not ESTADO_LOCAL.exists():
        return {}
    try:
        return json.loads(ESTADO_LOCAL.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _salvar_estado_local(dados: dict) -> None:
    tmp = ESTADO_LOCAL.with_suffix(".tmp")
    tmp.write_text(json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(ESTADO_LOCAL)


def leads_do_crm() -> dict:
    """handle_lower -> {"id": company_id, "nome": nome da escola}."""
    filt = f'projetoId[eq]:"{PROJECT_ID}"'
    try:
        res = api("GET", f"/companies?filter={filt}&limit=300")
    except Exception as e:
        print(f"⚠️  Falha ao ler o CRM: {e}")
        return {}
    companies = res.get("data", {}).get("companies", [])
    mapa = {}
    for c in companies:
        ig = (c.get("instagramContato") or "").strip().lstrip("@")
        if not ig:
            continue
        mapa[ig.lower()] = {"id": c["id"], "nome": c.get("name") or ""}
    return mapa


def _normalizar_leads(leads: dict) -> dict:
    """Aceita as duas formas de entrada:
       - handle_lower -> company_id (string)   [interface do plano]
       - handle_lower -> {"id": ..., "nome": ...}  [forma local, com nome]
    e devolve sempre handle_lower -> {"id", "nome"}."""
    saida = {}
    for h, v in (leads or {}).items():
        if isinstance(v, str):
            saida[h.lower()] = {"id": v, "nome": ""}
        elif isinstance(v, dict):
            saida[h.lower()] = {"id": v.get("id") or v.get("company_id") or "",
                                "nome": v.get("nome") or v.get("name") or ""}
    return saida


def ler_respostas_instagram(leads: dict) -> list:
    """
    Devolve [{"company_id", "handle", "texto", "nao_lida", "nome_exibicao"}, ...]
    — uma entrada por conversa cujo conteúdo mudou (ou que está não lida)
    e que pertence a um lead conhecido.

    `leads`: handle_lower -> company_id (string) ou
             handle_lower -> {"id": company_id, "nome": nome da escola}
    """
    leads = _normalizar_leads(leads)
    if not leads:
        return []

    por_nome = {normalizar(v["nome"]): h for h, v in leads.items() if v.get("nome")}
    estado = _carregar_estado_local()

    threads = listar_threads_inbox()
    nao_lidas = [t for t in threads if t.get("unread")]
    print(f"Conversas na inbox: {len(threads)} | não lidas: {len(nao_lidas)}")

    candidatas = []
    for t in threads:
        chave = normalizar(t.get("nome", ""))
        visto = estado.get(chave)
        # "mudou" compara o PREVIEW da linha (o que a inbox mostra) com o
        # preview visto da última vez — não com o texto da última mensagem,
        # que é outra coisa.
        mudou = bool(visto is None or visto.get("preview") != (t.get("texto_linha") or ""))
        if t.get("unread") or mudou:
            candidatas.append(t)

    # Não lidas primeiro (são as respostas que chegaram agora).
    candidatas.sort(key=lambda t: 0 if t.get("unread") else 1)
    candidatas = candidatas[:MAX_CONVERSAS_POR_RODADA]

    respostas = []
    for t in candidatas:
        dados = abrir_thread_e_extrair(t["x"], t["y"])
        handle = (dados.get("handle") or "").lower()
        nome_exibicao = t.get("nome", "")

        lead = leads.get(handle)
        if not lead:
            h2 = por_nome.get(normalizar(nome_exibicao))
            lead = leads.get(h2) if h2 else None

        texto = (dados.get("texto") or "").strip()
        chave_estado = normalizar(nome_exibicao) or handle

        # Mesmo sem resposta, registra o preview visto — senão a conversa
        # volta como candidata em toda rodada (abriu 15 threads à toa).
        estado[chave_estado] = {"handle": handle, "texto": texto,
                                "preview": t.get("texto_linha", ""),
                                "visto_em": time.strftime("%Y-%m-%dT%H:%M:%S")}
        _salvar_estado_local(estado)

        if not texto:
            print(f"   (sem resposta) conversa '{nome_exibicao}' — nada novo da escola")
            continue

        if not lead:
            print(f"   (ignorada) conversa '{nome_exibicao}' — não é lead conhecido")
            continue

        respostas.append({
            "company_id": lead["id"],
            "handle": handle or normalizar(nome_exibicao),
            "texto": texto,
            "nao_lida": bool(t.get("unread")),
            "nome_exibicao": nome_exibicao,
        })
        print(f"🔥 Resposta de {nome_exibicao} (@{handle}): {texto[:110]}")

    return respostas


def main():
    ap = argparse.ArgumentParser(description="Leitor de respostas de Direct no Instagram")
    ap.add_argument("--teste", action="store_true",
                    help="Lista as respostas novas encontradas (não grava nada no CRM)")
    ap.add_argument("--handles", help="JSON com handle->{id,nome} (padrão: ler do CRM)")
    args = ap.parse_args()

    if args.handles:
        leads = json.loads(args.handles)
    else:
        leads = leads_do_crm()
    print(f"Leads monitorados: {len(leads)}")

    respostas = ler_respostas_instagram(leads)

    if not respostas:
        print("Nenhuma resposta nova de lead conhecido.")
        return

    print(f"\n=== {len(respostas)} resposta(s) encontrada(s) ===")
    print(json.dumps(respostas, ensure_ascii=False, indent=2))
    # Não grava no CRM aqui: quem grava é o orquestrador do funil
    # (scripts/respostas_funil.py), para que a mesma resposta não seja
    # processada duas vezes.


if __name__ == "__main__":
    main()
