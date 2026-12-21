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
import os
import re
import sys
import time
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))
sys.path.insert(0, str(RAIZ / "scripts"))

from scripts.sync_schools_crm import api, listar_companies, PROJECT_ID
from scripts.classificador_resposta import classificar_resposta
from scripts.funil_interacoes import registrar_interacao, contato_atual, ja_processado
from scripts import agente_bant
from scripts.funil_interacoes import (
    carregar_interacoes,
    escalonamento_pendente,
    escalonamentos_pendentes,
    marcar_escalonamento,
    resolver_escalonamento,
)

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
    # PAGINADO: a API devolve no máximo 200 por página e ignora limit>200.
    # Com limit=300 os leads depois da 1ª página (ordem por id) ficavam fora
    # do mapa de handles — resposta chegava e o funil processava 0 (achado
    # 21/12/2026: Colégio Coração de Jesus, Escola Flamengo Itaguaí, csptere).
    return listar_companies(PROJECT_ID, limite=200)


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


def _shadow_ativo() -> bool:
    """Shadow mode ligado: o agente escala TUDO pra aprovação do Diego.
    Nada é enviado ao lead sem aprovação explícita por item.

    Desliga sozinho (decisão do Diego, 2026-12-02) quando
    shadow_validacao registra 10 aprovações consecutivas sem edição —
    checa isso ANTES da env var, então mesmo que AGENTE_BANT_SHADOW=1
    continue setado no run.sh, o funil para de escalar tudo assim que a
    meta de validação for atingida."""
    try:
        from scripts.shadow_validacao import ja_desligou
        if ja_desligou():
            return False
    except Exception:
        pass
    return os.environ.get("AGENTE_BANT_SHADOW") == "1"


def _decidir_acao(decisao: dict, shadow: bool = False) -> str:
    """Traduz o retorno do agente BANT na ação do funil:
    "bot_detectado" | "escalar" | "enviar" | "erro".

    Determinística e testável (sem rede, sem CRM). No shadow mode NUNCA
    retorna "enviar" — é a trava que garante que nada sai sozinho
    durante o período de validação.
    """
    acao = (decisao or {}).get("acao") or "erro"
    if acao == "enviar" and shadow:
        return "escalar"
    return acao


def _processar_uma_resposta(resp, por_id, dry_run=False):
    """Processa 1 resposta já lida: o agente BANT decide, o funil avança
    status, registra interação e troca o contato quando a troca está
    aprovada.

    A troca de contato NÃO dispara mais automaticamente: fica esperando
    aprovação do Diego (evita mensagem duplicada — agente + template).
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

    decisao = agente_bant.processar_turno(cid, texto, canal, nome_escola)
    acao = _decidir_acao(decisao, shadow=_shadow_ativo())

    if acao == "bot_detectado":
        # O agente já registrou a interação (com bot_detectado=True).
        # Nenhuma ação, sem avanço de status.
        return False, False

    if acao == "erro":
        motivo = decisao.get("motivo") or "erro do agente"
        _append_observacao(cid, f"[funil {time.strftime('%d/%m/%Y %H:%M')}] "
                                f"via {canal}: AGENTE FALHOU — {motivo}",
                           dry_run=dry_run)
        return False, False

    if acao == "escalar":
        # O agente já marcou o escalonamento e avisou o Diego. O lead fica
        # pausado: nenhum envio, nenhuma troca de contato, status não avança.
        _append_observacao(cid, f"[funil {time.strftime('%d/%m/%Y %H:%M')}] "
                                f"via {canal}: aguardando aprovação do Diego — "
                                f"{decisao.get('motivo') or 'escalado'}",
                           dry_run=dry_run)
        return False, False

    # acao == "enviar"
    intencao = decisao.get("intencao") or "outro"
    novo_contato = decisao.get("novo_contato")
    resumo = (decisao.get("motivo") or decisao.get("resposta_sugerida") or "")[:300]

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
        # Troca de contato: substitui o campo no CRM, mas o DISPARO fica
        # pra aprovação do Diego (evita duplicar mensagem).
        acoes.append("contato substituído")
        if not dry_run:
            patch = {}
            if novo_contato.get("email"):
                patch["emailContato"] = novo_contato["email"]
            if novo_contato.get("whatsapp"):
                patch["whatsappContato"] = novo_contato["whatsapp"]
            if patch:
                api("PATCH", f"/companies/{cid}", patch)
            marcar_escalonamento(
                cid, "troca de contato indicada",
                decisao.get("resposta_sugerida") or "",
                {"canal": canal, "novo_contato": novo_contato})
        acoes.append("troca de contato aguardando aprovação")

    acao_tomada = "; ".join(acoes) if acoes else "nenhuma ação (sem avanço de status)"
    nota = (f"[funil {time.strftime('%d/%m/%Y %H:%M')}] via {canal}: {resumo} "
            f"({acao_tomada})")
    _append_observacao(cid, nota, dry_run=dry_run)

    avancou = bool(novo_status and _indice_avanco(novo_status) > _indice_avanco(status_atual))
    return avancou, bool(disparados)


def _numero_diego() -> str:
    """Número do Diego, do env var. NUNCA hardcode — o número muda por
    máquina/instalação."""
    return re.sub(r"\D", "", os.environ.get("WPP_CONTACT_DIEGO", "") or "")


def _enviar_aprovado(company_id, por_id, pend, texto_final, dry_run=False):
    """Envia ao lead a resposta que o Diego aprovou. Usa o sender do canal
    que estava em contexto. Devolve lista de canais em que disparou."""
    disparados = []
    empresa = por_id.get(company_id, {})
    nome_escola = empresa.get("name") or "sua escola"
    contexto = pend.get("contexto") or {}
    canal = contexto.get("canal") or "whatsapp"
    novo_contato = contexto.get("novo_contato") or {}

    if not texto_final:
        return disparados

    # Se a aprovação era de uma troca de contato, o destinatário é o novo.
    email = novo_contato.get("email") or empresa.get("emailContato")
    whatsapp = novo_contato.get("whatsapp") or empresa.get("whatsappContato")

    if canal == "email" and email:
        if dry_run:
            print(f"   [DRY-RUN] enviaria e-mail aprovado para {email}")
            disparados.append("email")
        else:
            try:
                import email_direct_sender as es
                assunto = es.ASSUNTO.format(nome_escola=nome_escola)
                res = es.enviar_email(email, assunto, texto_final)
                if res.get("success"):
                    disparados.append("email")
            except Exception as e:
                print(f"   ⚠️ falha ao enviar e-mail aprovado: {e}", file=sys.stderr)

    elif canal == "whatsapp" and whatsapp:
        if dry_run:
            print(f"   [DRY-RUN] enviaria WhatsApp aprovado para {whatsapp}")
            disparados.append("whatsapp")
        else:
            try:
                import whatsapp_direct_sender as ws
                ok_api, _ = ws._enviar_whatsapp_real(whatsapp, texto_final)
                entregue = ok_api or ws.confirmar_entrega(whatsapp, texto_final)
                if entregue:
                    disparados.append("whatsapp")
                    st = ws.carregar_estado_agente()
                    ws.registrar_envio_agente(st, company_id, nome_escola, whatsapp)
            except Exception as e:
                print(f"   ⚠️ falha ao enviar WhatsApp aprovado: {e}", file=sys.stderr)

    elif canal == "instagram":
        # Responde na thread já existente com o lead (não é "citado em
        # texto" — é a mesma conversa que o lead já abriu, handle já está
        # no CRM). send_direct_to_profile reusa o browser-harness/Chrome
        # dedicado, exige BH_OWNER setado no processo chamador.
        handle = (novo_contato.get("instagram")
                 or empresa.get("instagramContato") or "").strip().lstrip("@")
        if not handle:
            print("   ⚠️ canal instagram: sem handle do lead no CRM", file=sys.stderr)
        elif dry_run:
            print(f"   [DRY-RUN] enviaria DM aprovado para @{handle}")
            disparados.append("instagram")
        else:
            try:
                import conta_instagram
                r = conta_instagram.verificar()
                if not r.get("ok"):
                    print(f"   🛑 conta Instagram não confere — {r.get('dica')}; nada enviado",
                          file=sys.stderr)
                    return disparados
                import ig_direct_sender as igs
                res = igs.send_direct_to_profile(handle, texto_final)
                if res.get("success"):
                    disparados.append("instagram")
                else:
                    print(f"   ⚠️ falha ao enviar DM aprovado: {res.get('status')}",
                          file=sys.stderr)
            except Exception as e:
                print(f"   ⚠️ falha ao enviar DM aprovado: {e}", file=sys.stderr)

    return disparados


def _processar_respostas_diego(desde_ts, por_id, dry_run=False):
    """Lê as mensagens novas do Diego e resolve os escalonamentos pendentes:
    a aprovação dele libera o envio da resposta ao lead.
    Devolve (aprovados: int, disparados: list[str])."""
    from scripts import escalonamento_wpp
    from scripts.leitor_whatsapp_respostas import ler_respostas_whatsapp

    numero = _numero_diego()
    if not numero:
        return 0, []

    try:
        mensagens = ler_respostas_whatsapp(desde_ts, {numero: "__diego__"})
    except Exception as e:
        print(f"⚠️  leitor de WhatsApp (Diego) falhou: {e}", file=sys.stderr)
        return 0, []

    aprovados, disparados_total = 0, []
    for m in mensagens:
        texto = m.get("texto") or ""
        try:
            d = escalonamento_wpp.processar_resposta_diego(texto)
        except Exception:
            continue
        if not d:
            continue
        cid = d.get("company_id")
        pend = escalonamento_pendente(cid) or {}
        texto_final = d.get("texto_final") or pend.get("resposta_sugerida") or ""
        resolver_escalonamento(cid, True, d.get("texto_final"))
        if not dry_run:
            canais = _enviar_aprovado(cid, por_id, pend, texto_final)
            disparados_total.extend(canais)
        else:
            print(f"   [DRY-RUN] liberaria resposta do Diego para o lead {cid}")
        aprovados += 1
    return aprovados, disparados_total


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

    # Unblock primeiro: a resposta do Diego libera o lead antes de processar
    # as respostas dos leads (senão a mesma resposta seria reprocessada).
    try:
        aprovados, disparados = _processar_respostas_diego(desde_ts, por_id,
                                                           dry_run=dry_run)
        resumo["aprovados_diego"] = aprovados
        resumo["disparados"] = disparados
    except Exception as e:
        resumo["erros"].append(f"falha ao processar resposta do Diego: {e}")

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
    if "--smoke" in sys.argv:
        # Smoke test da decisão de ação (determinístico, sem rede/CRM).
        def test_decidir_acao_normal():
            assert _decidir_acao({"acao": "enviar"}, shadow=False) == "enviar"
            assert _decidir_acao({"acao": "bot_detectado"}) == "bot_detectado"
            assert _decidir_acao({"acao": "escalar"}) == "escalar"
            assert _decidir_acao({"acao": "erro"}) == "erro"

        def test_shadow_nunca_envia():
            assert _decidir_acao({"acao": "enviar"}, shadow=True) == "escalar"

        def test_acao_desconhecida_vira_erro():
            assert _decidir_acao({}) == "erro"
            assert _decidir_acao({"acao": "inventado"}) == "inventado"

        for _t in (test_decidir_acao_normal, test_shadow_nunca_envia,
                   test_acao_desconhecida_vira_erro):
            _t()
        print("OK — smoke test do funil passou.")
    else:
        main()
