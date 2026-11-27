#!/usr/bin/env python3
"""
Orquestrador do funil de vendas: lê respostas nos 3 canais, classifica via
LLM e avança o lead no CRM.

Task 6 do plano "Funil de Vendas + Leitura Automática de Respostas".

Fluxo (processar_todos):
  1. Monta os mapas de "conhecidos" (número/handle/e-mail -> company_id) a
     partir do CRM.
  2. Chama os 3 leitores (cada um isolado em try/except — falha de 1 canal
     não impede os outros 2).
  3. Para cada resposta: pula se já processada (ja_processado); classifica
     via LLM; mapeia intenção -> novo statusProspeccao; faz PATCH no Twenty
     (status + observações append); registra a interação; se houver novo
     contato com e-mail/whatsapp válido, substitui o campo de contato no CRM
     E dispara mensagem de apresentação pro novo contato.
  4. Devolve o resumo agregado.

Uso:
  python3 scripts/respostas_funil.py --desde <timestamp> --dry-run
  python3 scripts/respostas_funil.py --desde <timestamp>
"""
import argparse
import sys
import time
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))
sys.path.insert(0, str(RAIZ / "scripts"))

from scripts.sync_schools_crm import api, PROJECT_ID
from scripts.classificador_resposta import classificar_resposta
from scripts.funil_interacoes import registrar_interacao, contato_atual, ja_processado

# Status onde já vale a pena ler resposta (lead já foi contatado em algum
# canal, ou já está em conversa).
_STATUS_MONITORADOS = ("CONTATO_FEITO", "RESPONDEU", "EM_CONVERSA",
                       "CONTATO_INDICADO", "REUNIAO_SOLICITADA")

# Mapa intenção -> novo status. `recusou` propositalmente NÃO está aqui:
# por decisão da spec (Anti-goals), uma recusa não fecha PERDIDO sozinha —
# fica para decisão manual do Diego.
_MAPA_STATUS_POR_INTENCAO = {
    "indicou_contato": "CONTATO_INDICADO",
    "pediu_reuniao": "REUNIAO_SOLICITADA",
}

# Ordem de "avanço": um status mais à direita nunca regride pra um mais à
# esquerda quando a intenção for só "interesse"/"outro" (ex: um lead já em
# REUNIAO_SOLICITADA não volta pra EM_CONVERSA por causa de uma resposta vaga).
_ORDEM_AVANCO = ["CONTATO_FEITO", "RESPONDEU", "EM_CONVERSA",
                "CONTATO_INDICADO", "REUNIAO_SOLICITADA", "GANHO"]


def _indice_avanco(status):
    try:
        return _ORDEM_AVANCO.index(status)
    except ValueError:
        return -1


def _companies_do_crm():
    filt = f'projetoId[eq]:"{PROJECT_ID}"'
    res = api("GET", f"/companies?filter={filt}&limit=300")
    return res.get("data", {}).get("companies", [])


def _montar_mapas_conhecidos(companies):
    """numeros_conhecidos, handles_conhecidos, emails_conhecidos — só leads
    em _STATUS_MONITORADOS (já contatados)."""
    import re
    numeros, handles, emails = {}, {}, {}
    por_id = {c["id"]: c for c in companies}
    for c in companies:
        if (c.get("statusProspeccao") or "") not in _STATUS_MONITORADOS:
            continue
        wa = re.sub(r"\D", "", c.get("whatsappContato") or "")
        if wa:
            numeros[wa] = c["id"]
        ig = (c.get("instagramContato") or "").strip().lstrip("@").lower()
        if ig:
            handles[ig] = {"id": c["id"], "nome": c.get("name") or ""}
        email_addr = (c.get("emailContato") or "").strip().lower()
        if email_addr:
            emails[email_addr] = c["id"]
    return numeros, handles, emails, por_id


def _ler_todas_respostas(desde_ts, numeros, handles, emails):
    """Chama os 3 leitores, cada um isolado — falha de 1 não impede os
    outros 2 (Review Focus: IMAP com credencial errada não trava o resto)."""
    todas = []

    try:
        from scripts.leitor_whatsapp_respostas import ler_respostas_whatsapp
        for r in ler_respostas_whatsapp(desde_ts, numeros):
            todas.append({**r, "canal": "whatsapp"})
    except Exception as e:
        print(f"⚠️  leitor de WhatsApp falhou: {e}", file=sys.stderr)

    try:
        from scripts.leitor_instagram_respostas import ler_respostas_instagram
        for r in ler_respostas_instagram(handles):
            todas.append({
                "company_id": r["company_id"], "canal": "instagram",
                "texto": r["texto"], "timestamp": time.time(),
            })
    except Exception as e:
        print(f"⚠️  leitor de Instagram falhou: {e}", file=sys.stderr)

    try:
        from scripts.leitor_email_respostas import ler_respostas_email
        for r in ler_respostas_email(desde_ts, emails):
            todas.append({**r, "canal": "email"})
    except Exception as e:
        print(f"⚠️  leitor de e-mail falhou: {e}", file=sys.stderr)

    return todas


def _append_observacao(company_id, nota, dry_run=False):
    if dry_run:
        return
    try:
        atual = api("GET", f"/companies/{company_id}")
        anterior = (next(iter(atual.get("data", {}).values()), {}) or {}).get("observacoes") or ""
    except Exception:
        anterior = ""
    obs = (anterior + "\n" + nota).strip() if anterior else nota
    api("PATCH", f"/companies/{company_id}", {"observacoes": obs[:1000]})


def _disparar_para_novo_contato(company_id, nome_escola, novo_contato, indicado_por_canal, dry_run=False):
    """Dispara mensagem de apresentação pro novo contato indicado, usando o
    sender do canal correspondente (e-mail e/ou WhatsApp — Instagram não
    tem como disparar pra um handle novo citado em texto, só pra quem já
    está no CRM). Devolve lista de canais em que disparou com sucesso."""
    disparados = []
    saudacao = (f"Fulano(a) me indicou seu contato para seguir esta conversa sobre a "
               f"parceria com {nome_escola}.\n\n")

    if novo_contato.get("email"):
        if dry_run:
            print(f"   [DRY-RUN] dispararia e-mail para {novo_contato['email']}")
            disparados.append("email")
        else:
            try:
                import email_direct_sender as es
                assunto = es.ASSUNTO.format(nome_escola=nome_escola)
                corpo = saudacao + es.format_copy(nome_escola)
                res = es.enviar_email(novo_contato["email"], assunto, corpo)
                if res.get("success"):
                    disparados.append("email")
            except Exception as e:
                print(f"   ⚠️ falha ao disparar e-mail pro novo contato: {e}", file=sys.stderr)

    if novo_contato.get("whatsapp"):
        if dry_run:
            print(f"   [DRY-RUN] dispararia WhatsApp para {novo_contato['whatsapp']}")
            disparados.append("whatsapp")
        else:
            try:
                import whatsapp_direct_sender as ws
                mensagem = saudacao + ws.format_copy(nome_escola)
                ok_api, _ = ws._enviar_whatsapp_real(novo_contato["whatsapp"], mensagem)
                entregue = ok_api or ws.confirmar_entrega(novo_contato["whatsapp"], mensagem)
                if entregue:
                    disparados.append("whatsapp")
            except Exception as e:
                print(f"   ⚠️ falha ao disparar WhatsApp pro novo contato: {e}", file=sys.stderr)

    return disparados


def _processar_uma_resposta(resp, por_id, dry_run=False):
    """Processa 1 resposta já lida: classifica, avança status, registra
    interação, troca contato e dispara pro novo contato se aplicável.
    Devolve (avancou: bool, novo_contato_disparado: bool)."""
    cid = resp["company_id"]
    canal = resp["canal"]
    texto = resp.get("texto") or ""
    ts = resp.get("timestamp") or time.time()

    if ja_processado(cid, canal, ts):
        return False, False

    empresa = por_id.get(cid, {})
    nome_escola = empresa.get("name") or "sua escola"
    status_atual = (empresa.get("statusProspeccao") or "").upper()

    classificacao = classificar_resposta(texto, nome_escola)
    intencao = classificacao.get("intencao")
    novo_contato = classificacao.get("novo_contato")
    resumo = classificacao.get("resumo") or ""

    novo_status = _MAPA_STATUS_POR_INTENCAO.get(intencao)
    if not novo_status and intencao in ("interesse", "outro") and status_atual != "RESPONDEU":
        novo_status = "EM_CONVERSA" if status_atual in ("EM_CONVERSA", "CONTATO_INDICADO",
                                                         "REUNIAO_SOLICITADA") else "RESPONDEU"
    # recusou: nunca mexe automaticamente (fica pra decisão manual).

    acoes = []
    if novo_status and _indice_avanco(novo_status) >= _indice_avanco(status_atual):
        acoes.append(f"status->{novo_status}")
        if not dry_run:
            api("PATCH", f"/companies/{cid}", {"statusProspeccao": novo_status})

    disparados = []
    if novo_contato and (novo_contato.get("email") or novo_contato.get("whatsapp")):
        acoes.append("contato substituído")
        if not dry_run:
            patch = {}
            if novo_contato.get("email"):
                patch["emailContato"] = novo_contato["email"]
            if novo_contato.get("whatsapp"):
                patch["whatsappContato"] = novo_contato["whatsapp"]
            if patch:
                api("PATCH", f"/companies/{cid}", patch)
        disparados = _disparar_para_novo_contato(cid, nome_escola, novo_contato, canal, dry_run)
        if disparados:
            acoes.append(f"mensagem disparada ({', '.join(disparados)})")

    acao_tomada = "; ".join(acoes) if acoes else "nenhuma ação (sem avanço de status)"
    nota = (f"[funil {time.strftime('%d/%m/%Y %H:%M')}] via {canal}: {resumo} "
            f"({acao_tomada})")
    _append_observacao(cid, nota, dry_run=dry_run)

    if not dry_run:
        registrar_interacao(cid, canal, texto, classificacao, acao_tomada)

    avancou = bool(novo_status and _indice_avanco(novo_status) > _indice_avanco(status_atual))
    return avancou, bool(disparados)


def processar_todos(desde_ts: float, dry_run: bool = False) -> dict:
    """
    Lê respostas nos 3 canais desde `desde_ts`, classifica e avança cada
    lead. Devolve {"processadas": int, "avancaram": int, "novos_contatos":
    int, "erros": list[str]}.
    """
    resumo = {"processadas": 0, "avancaram": 0, "novos_contatos": 0, "erros": []}

    try:
        companies = _companies_do_crm()
    except Exception as e:
        resumo["erros"].append(f"falha ao ler CRM: {e}")
        return resumo

    numeros, handles, emails, por_id = _montar_mapas_conhecidos(companies)
    respostas = _ler_todas_respostas(desde_ts, numeros, handles, emails)

    for resp in respostas:
        try:
            avancou, disparou_novo = _processar_uma_resposta(resp, por_id, dry_run=dry_run)
            resumo["processadas"] += 1
            if avancou:
                resumo["avancaram"] += 1
            if disparou_novo:
                resumo["novos_contatos"] += 1
        except Exception as e:
            resumo["erros"].append(f"{resp.get('company_id')}/{resp.get('canal')}: {e}")

    return resumo


def main():
    ap = argparse.ArgumentParser(description="Orquestrador do funil de vendas")
    ap.add_argument("--desde", type=float, required=True, help="timestamp unix")
    ap.add_argument("--dry-run", action="store_true",
                    help="classifica e loga mas não faz PATCH nem dispara mensagem")
    args = ap.parse_args()

    print("=== Orquestrador do Funil de Vendas ===")
    print(f"Modo: {'DRY-RUN' if args.dry_run else 'PRODUÇÃO'}")
    resumo = processar_todos(args.desde, dry_run=args.dry_run)
    print(f"\nProcessadas: {resumo['processadas']} | Avançaram: {resumo['avancaram']} | "
          f"Novos contatos: {resumo['novos_contatos']}")
    if resumo["erros"]:
        print(f"Erros ({len(resumo['erros'])}):")
        for e in resumo["erros"]:
            print(f"  - {e}")


if __name__ == "__main__":
    main()
