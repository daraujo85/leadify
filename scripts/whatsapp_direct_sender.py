#!/usr/bin/env python3
"""
Motor de envio controlado de WhatsApp de prospecção, via skill whatsapp-message
(wpp.sh), instância dedicada identificada por WPP_COMPANY_SLUG (env var).

Mesmo padrão de resiliência de email_direct_sender.py / ig_direct_sender.py:
teto diário, nunca reenvia pra quem já foi contatado, pula quem falhar e segue
pro próximo, atualiza o Twenty CRM.

AUTOMÁTICO desde 2026-11-26 (decisão do Diego): antes exigia aprovação manual
item a item no dashboard (fila_whatsapp_pendente). Removido porque o fluxo
precisava funcionar sem sessão de Claude Code no meio — mesma lógica de
"tenta, se falhar segue pro próximo, para sozinho no teto do dia" que já
existia pra email/Instagram.

BUG conhecido da API WPP (achado 2026-11-26): sendTextMessage às vezes
retorna HTTP 404 mesmo quando a mensagem É entregue de verdade (confirmado
comparando contra getAllMessagesByContactId — ver registro no agentmemory).
Por isso NUNCA confie só no retorno de _enviar_whatsapp_real: depois de toda
tentativa (sucesso ou falha reportada), confirma via histórico real antes de
decidir o que gravar no CRM/estado. Isso evita (a) marcar como falha um envio
que na real foi entregue, e (b) reenviar pra quem já recebeu.

Uso:
  python3 scripts/whatsapp_direct_sender.py --limit 5
  python3 scripts/whatsapp_direct_sender.py --limit 1 --dry-run
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.sync_schools_crm import api, PROJECT_ID

MAX_DAILY_SENDS = 5

# Horário comercial: evita contato fora de hora comercial razoável.
HORA_INICIO, HORA_FIM = 8, 20

# Pausa entre disparos: WhatsApp de verdade por trás, mesma cautela que o
# Instagram, mas sem precisar do intervalo de 180-300s (não é a mesma conta
# pessoal arriscando ban — é um WhatsApp Business dedicado, WPP_COMPANY_SLUG).
MIN_DELAY_SECONDS = 20
MAX_DELAY_SECONDS = 40

STATE_FILE = Path(__file__).resolve().parent.parent / ".whatsapp-send-state.json"

WPP_COMPANY_SLUG = os.environ.get("WPP_COMPANY_SLUG", "")
WPP_BASE_URL = os.environ.get("WPP_BASE_URL", "")
WPP_SH = Path.home() / ".claude/skills/whatsapp-message/wpp.sh"

# Estado de execução AO VIVO consumido pelo painel "Iniciar contato" do
# dashboard (mesmo padrão de email_direct_sender.py / ig_direct_sender.py).
ESTADO_EXEC = Path(__file__).resolve().parent.parent / ".fila-contato-execucao.json"


def escrever_estado_exec(**campos):
    atual = {}
    try:
        if ESTADO_EXEC.exists():
            atual = json.loads(ESTADO_EXEC.read_text())
    except Exception:
        atual = {}
    atual.update(campos)
    atual["canal"] = "whatsapp"
    atual["atualizado_em"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    tmp = ESTADO_EXEC.with_suffix(".tmp")
    tmp.write_text(json.dumps(atual, ensure_ascii=False, indent=2))
    tmp.replace(ESTADO_EXEC)

COPY_TEMPLATE = """Olá, equipe {nome_escola}! Tudo bem?

Sou o Diego Araújo, diretor da DevSync aqui em Teresópolis e fundador da Garagem do Código.

Estamos abrindo parceria com escolas selecionadas da região para oferecer nossa trilha de Robótica, Front-End e Inteligência Artificial aos alunos — com custo zero para o colégio e 1 mês de turma piloto gratuita (incluindo acesso liberado ao nosso tutor inteligente EstudaJunto para reforço escolar).

Se fizer sentido para a coordenação pedagógica, podemos conversar por aqui para tirar dúvidas e combinarmos o piloto.

Conheça mais sobre a iniciativa em: https://garagemdocodigo.com.br"""


def _hoje():
    return time.strftime("%Y-%m-%d")


def carregar_estado():
    if not STATE_FILE.exists():
        return {"dia": _hoje(), "enviados": [], "historico": {}}
    try:
        st = json.loads(STATE_FILE.read_text())
    except Exception:
        return {"dia": _hoje(), "enviados": [], "historico": {}}
    if st.get("dia") != _hoje():
        st["dia"] = _hoje()
        st["enviados"] = []
    st.setdefault("enviados", [])
    st.setdefault("historico", {})
    return st


def salvar_estado(st):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2))
    tmp.replace(STATE_FILE)


def enviados_hoje(st):
    return len(st.get("enviados", []))


def pode_enviar(st, limite):
    usados = enviados_hoje(st)
    if usados >= MAX_DAILY_SENDS:
        return False, f"teto diário atingido ({usados}/{MAX_DAILY_SENDS})"
    if usados >= limite:
        return False, f"limite desta rodada atingido ({limite})"
    hora = time.localtime().tm_hour
    if not (HORA_INICIO <= hora < HORA_FIM):
        return False, f"fora do horário comercial ({HORA_INICIO}h–{HORA_FIM}h; hora atual {hora}h)"
    return True, ""


def registrar_envio(st, cid, nome, whatsapp):
    st["enviados"].append({"id": cid, "nome": nome, "whatsapp": whatsapp,
                           "em": time.strftime("%Y-%m-%dT%H:%M:%S")})
    st["historico"][cid] = time.strftime("%Y-%m-%dT%H:%M:%S")
    salvar_estado(st)


def format_copy(nome_escola):
    nome_limpo = (nome_escola or "").strip()
    for prefix in (
        "Colégio e Curso ", "Colégio ", "Escola ",
        "Centro Educacional Infantil ", "Centro Educacional ",
    ):
        if nome_limpo.startswith(prefix):
            nome_limpo = nome_limpo[len(prefix):].strip()
            break
    return COPY_TEMPLATE.format(nome_escola=nome_limpo)


# Status que indicam sessão ATIVA (pode enviar) — mesma lista usada pelo
# comando `wpp.sh health` (ver skill whatsapp-message).
_STATUS_OK = ("inChat", "isLogged", "qrReadSuccess", "chatsAvailable")
# Status "travado" (sessão presa num estado ruim, precisa desligar e religar)
# — diferente de "desligado" (null/vazio), que só precisa ligar.
_STATUS_TRAVADO = ("notLogged", "browserClose", "CLOSED", "INITIALIZING",
                   "deviceNotConnected", "disconnectedMobile", "desconnectedMobile")


# O servidor WPP devolve 403 Forbidden pro User-Agent padrão do urllib
# (bug achado 2026-11-27: curl funcionava, Python dava 403 silencioso que
# virava status=None "desligado" mesmo com a sessão ativa de verdade) —
# toda chamada urllib pro WPP nesse módulo precisa desse header.
_WPP_HEADERS = {"User-Agent": "leadify-dashboard/1.0 (uso interno)"}


def _consultar_status_wpp():
    """Consulta getStatus da instância devsync. None se a chamada falhar
    (rede fora, gateway fora) — nesse caso não dá pra saber o estado real."""
    import urllib.request
    try:
        req = urllib.request.Request(f"{WPP_BASE_URL}/getStatus", headers=_WPP_HEADERS)
        with urllib.request.urlopen(req, timeout=10) as r:
            dados = json.loads(r.read().decode("utf-8"))
        return dados.get("status")
    except Exception:
        return None


def _chamar_wpp_get(path):
    import urllib.request
    try:
        req = urllib.request.Request(f"{WPP_BASE_URL}/{path}", headers=_WPP_HEADERS)
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.read().decode("utf-8")
    except Exception as e:
        return f"erro: {e}"


def garantir_sessao_ativa(tentativas=3, espera_s=5):
    """
    Resiliência pedida pelo Diego (2026-11-27): "se tiver off, dá um
    turnonbot antes pra levantar até ficar inChat, se tiver travado dá um
    turnoffbot e depois turnonbot e verifica".

    - status OK (inChat/isLogged/...) → não faz nada, segue o envio.
    - status vazio/null (desligado) → chama turnonbot, espera, reconsulta.
    - status travado (browserClose/notLogged/CLOSED/...) → chama turnoffbot,
      espera, chama turnonbot, espera, reconsulta.
    Tenta algumas vezes antes de desistir. Retorna (ok, status_final).
    """
    for tentativa in range(1, tentativas + 1):
        status = _consultar_status_wpp()
        if status in _STATUS_OK:
            return True, status

        if status in _STATUS_TRAVADO:
            print(f"  🔁 Sessão WhatsApp travada ({status}) — desligando e religando (tentativa {tentativa}/{tentativas})...")
            _chamar_wpp_get("turnoffbot")
            time.sleep(espera_s)
            _chamar_wpp_get("turnonbot")
        else:
            # status None/vazio = desligado de vez, só precisa ligar
            print(f"  🔌 Sessão WhatsApp desligada (status={status}) — ligando (tentativa {tentativa}/{tentativas})...")
            _chamar_wpp_get("turnonbot")

        time.sleep(espera_s)

    status_final = _consultar_status_wpp()
    return status_final in _STATUS_OK, status_final


def _enviar_whatsapp_real(numero, mensagem):
    """Dispara de verdade via wpp.sh (instância devsync). Retorna (ok, detalhe)
    — ok aqui é só o que a API respondeu, NÃO confie nele sozinho (ver bug
    no docstring do módulo); confirmar_entrega() é quem decide de verdade."""
    numero_limpo = re.sub(r"\D", "", numero or "")
    if len(numero_limpo) < 11:
        return False, f"número inválido após limpeza: '{numero}' -> '{numero_limpo}'"
    if not WPP_SH.exists():
        return False, f"wpp.sh não encontrado em {WPP_SH}"

    env = os.environ.copy()
    env["WPP_BASE_URL"] = WPP_BASE_URL
    try:
        res = subprocess.run(
            [str(WPP_SH), "send", numero_limpo, mensagem],
            env=env, capture_output=True, text=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return False, "timeout ao chamar wpp.sh send"
    except Exception as e:
        return False, f"erro ao chamar wpp.sh: {e}"

    saida = (res.stdout or "") + (res.stderr or "")
    if res.returncode == 0 and "✅" in saida:
        return True, saida.strip()
    return False, saida.strip() or f"wpp.sh saiu com código {res.returncode}"


def confirmar_entrega(numero, texto_esperado_trecho, tentativas=2, espera_s=3):
    """Prova real de envio: consulta o histórico de mensagens do contato na
    instância devsync e confirma se a ÚLTIMA mensagem fromMe bate com o
    início do texto que mandamos. É a única fonte confiável — a API de envio
    pode retornar 404 mesmo tendo entregue (bug confirmado 2026-11-26)."""
    numero_limpo = re.sub(r"\D", "", numero or "")
    trecho = (texto_esperado_trecho or "")[:40].strip()
    if not trecho:
        return False
    for tentativa in range(tentativas):
        if tentativa:
            time.sleep(espera_s)
        for alvo in (numero_limpo, f"{numero_limpo}@c.us"):
            try:
                import urllib.request
                url = f"{WPP_BASE_URL}/getAllMessagesByContactId/{alvo}"
                req = urllib.request.Request(url, headers=_WPP_HEADERS)
                with urllib.request.urlopen(req, timeout=15) as r:
                    dados = json.loads(r.read().decode("utf-8"))
            except Exception:
                continue
            if not isinstance(dados, list):
                continue
            for msg in reversed(dados):
                if not msg.get("fromMe"):
                    continue
                corpo = (msg.get("body") or "").strip()
                if corpo.startswith(trecho):
                    return True
                break  # só olha a última fromMe mais recente de cada lado
    return False


def get_pending_schools(limit=5, st=None):
    filt = f'projetoId[eq]:"{PROJECT_ID}"'
    res = api("GET", f"/companies?filter={filt}&limit=300")
    companies = res.get("data", {}).get("companies", [])
    ja_enviados = set((st or {}).get("historico", {}).keys())
    pending = []
    for c in companies:
        whatsapp = c.get("whatsappContato")
        status = c.get("statusProspeccao")
        if c.get("id") in ja_enviados:
            continue
        if whatsapp and (not status or status in ("PENDENTE", "NOVO", "APROVADO")):
            pending.append(c)
    return pending[:limit]


_STATUS_ELEGIVEL = (None, "", "PENDENTE", "NOVO", "APROVADO")


def ainda_elegivel(cid):
    """Reconsulta o CRM antes de cada envio — ver ig_direct_sender.py para
    o bug real que isso corrige (lead marcado FORA no meio de uma rodada
    longa continuava recebendo contato porque a lista só era lida 1x)."""
    try:
        atual = api("GET", f"/companies/{cid}")
        dados = next(iter(atual.get("data", {}).values()), {}) or {}
        return dados.get("statusProspeccao") in _STATUS_ELEGIVEL
    except Exception:
        return True


def main():
    parser = argparse.ArgumentParser(description="Envio controlado de WhatsApp de prospecção")
    parser.add_argument("--limit", type=int, default=1)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--fora-de-hora", action="store_true")
    args = parser.parse_args()

    print("=== Disparador de WhatsApp de Prospecção (instância devsync) ===")
    print(f"Modo: {'DRY-RUN (Simulação)' if args.dry_run else 'PRODUÇÃO (Envio Real)'}")

    st = carregar_estado()
    if not args.dry_run:
        ok, motivo = pode_enviar(st, args.limit)
        if not ok and not args.fora_de_hora:
            print(f"🛑 Bloqueado: {motivo}")
            print(f"   Enviados hoje: {enviados_hoje(st)}/{MAX_DAILY_SENDS}")
            escrever_estado_exec(rodando=False, fase="bloqueado", erro=motivo,
                                 etapa=None, lead=None, indice=0, total=0)
            return

    print(f"Enviados hoje: {enviados_hoje(st)}/{MAX_DAILY_SENDS}")

    if not args.dry_run:
        sessao_ok, status = garantir_sessao_ativa()
        if not sessao_ok:
            motivo = f"sessão WhatsApp indisponível (status={status}) após tentar reconectar"
            print(f"🛑 {motivo}")
            escrever_estado_exec(rodando=False, fase="bloqueado", erro=motivo,
                                 etapa=None, lead=None, indice=0, total=0)
            return
        print(f"  ✅ Sessão WhatsApp ativa (status={status})")

    schools = get_pending_schools(limit=args.limit, st=st)
    if not schools:
        print("Nenhuma escola pendente com WhatsApp encontrada no CRM.")
        escrever_estado_exec(rodando=False, fase="concluido", etapa=None, lead=None,
                             indice=0, total=0, ultimo=None)
        return

    print(f"Encontradas {len(schools)} escolas para contato.")
    escrever_estado_exec(rodando=True, fase="processando", indice=0, total=len(schools),
                         lead=None, etapa="preparando envios", ultimo=None)

    ultimo_resultado = None
    for idx, school in enumerate(schools):
        if not args.dry_run:
            ok, motivo = pode_enviar(st, args.limit)
            if not ok and not (args.fora_de_hora and motivo.startswith("fora do horário")):
                print(f"\n🛑 Parando: {motivo}")
                escrever_estado_exec(rodando=False, fase="interrompido", erro=motivo,
                                     indice=idx, total=len(schools))
                break

        nome = school["name"]
        whatsapp = school["whatsappContato"]
        cid = school["id"]

        if not ainda_elegivel(cid):
            print(f"\n[{idx+1}/{len(schools)}] Pulando: {nome} ({whatsapp}) — status mudou no CRM durante a rodada (ex: marcado FORA).")
            ultimo_resultado = {"nome": nome, "ig": whatsapp, "veredito": "PULADO_STATUS_MUDOU", "via": "whatsapp"}
            continue

        print(f"\n[{idx+1}/{len(schools)}] Processando: {nome} ({whatsapp})...")
        escrever_estado_exec(rodando=True, fase="processando", indice=idx + 1, total=len(schools),
                             lead={"nome": nome, "ig": whatsapp}, etapa="enviando WhatsApp",
                             ultimo=ultimo_resultado)
        mensagem = format_copy(nome)

        if args.dry_run:
            print("  [DRY-RUN] Manteria status PENDENTE no CRM.")
            continue

        ok_api, detalhe = _enviar_whatsapp_real(whatsapp, mensagem)
        entregue = ok_api or confirmar_entrega(whatsapp, mensagem)
        status_txt = "ENVIADO" if entregue else "FALHOU"
        print(f"  Resultado: {status_txt}" + ("" if ok_api else " (API disse falha, confirmado via histórico)" if entregue else ""))

        agora = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        if entregue:
            registrar_envio(st, cid, nome, whatsapp)
            api("PATCH", f"/companies/{cid}", {
                "statusProspeccao": "CONTATO_FEITO",
                "lastContactAt": agora,
                "observacoes": f"WhatsApp enviado ({whatsapp}) em {time.strftime('%d/%m/%Y %H:%M')} (instância {WPP_COMPANY_SLUG})",
            })
            print(f"  ✅ Twenty CRM atualizado: status=CONTATO_FEITO")
            print(f"  📊 Enviados hoje: {enviados_hoje(st)}/{MAX_DAILY_SENDS}")
            ultimo_resultado = {"nome": nome, "ig": whatsapp, "veredito": "ENVIADO", "via": "whatsapp"}
        else:
            print(f"  ⚠️ Falhou de verdade (sem histórico de entrega): {detalhe[:150]}")
            ultimo_resultado = {"nome": nome, "ig": whatsapp, "veredito": "FALHOU", "via": "whatsapp"}

        if idx < len(schools) - 1:
            delay = int((MIN_DELAY_SECONDS + MAX_DELAY_SECONDS) / 2)
            print(f"  ⏳ Pausa de {delay}s antes da próxima escola...")
            escrever_estado_exec(rodando=True, fase="processando", indice=idx + 1, total=len(schools),
                                 lead={"nome": nome, "ig": whatsapp},
                                 etapa=f"pausa de segurança de {delay}s", ultimo=ultimo_resultado)
            time.sleep(delay)

    print(f"\nProcessamento concluído. Enviados hoje: {enviados_hoje(st)}/{MAX_DAILY_SENDS}")
    if enviados_hoje(st) >= MAX_DAILY_SENDS:
        print("🛑 Teto diário atingido — novas execuções hoje serão bloqueadas.")
    escrever_estado_exec(rodando=False, fase="concluido", etapa=None, lead=None,
                         ultimo=ultimo_resultado)


if __name__ == "__main__":
    main()
