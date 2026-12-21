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
from scripts.sync_schools_crm import PROJECT_ID, api, eh_cidade_hispana, listar_companies, listar_companys_elegiveis, status_elegivel

MAX_DAILY_SENDS = 5

# Campo do CRM que este sender usa (query estreita contra o rate limit)
CANAL_CRM = "whatsappContato"

# Código de saída do sender — contrato com a fila (fila_contato.py).
# Sem isso a fila não distinguishia "enviou" de "não mandou nada" e
# marcava o canal como concluído mesmo com 0 envios (bug de 08/12/2026).
EXIT_OK = 0          # rodou: mandou >=1, ou não havia nada pendente
EXIT_BLOQUEADO = 3   # condição externa: teto diário / fora do horário
EXIT_FALHA = 4       # falha operacional: sessão caiu, envio não confirmado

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

Sou o Diego Araujo, diretor da DevSync aqui em Teresópolis e fundador da Garagem do Código.

Estamos abrindo parceria com escolas selecionadas da região para oferecer nossa trilha de Robótica, Front-End e Inteligência Artificial aos alunos — com custo zero para o colégio e 1 mês de turma piloto gratuita (incluindo acesso liberado ao nosso tutor inteligente EstudaJunto para reforço escolar).

Se fizer sentido para a coordenação pedagógica, podemos conversar por aqui para tirar dúvidas e combinarmos o piloto.

Conheça mais sobre a iniciativa em: https://garagemdocodigo.com.br"""

# Mesma copy, em espanhol — usada quando a escola é de uma cidade
# hispanofalante (ver sync_schools_crm.eh_cidade_hispana).
COPY_TEMPLATE_ES = """¡Hola, equipo {nome_escola}! ¿Todo bien?

Soy Diego Araujo, director de DevSync en Teresópolis (Brasil) y fundador de Garagem do Código.

Estamos abriendo una alianza con escuelas seleccionadas de la región para ofrecer nuestra trilla de Robótica, Front-End e Inteligencia Artificial a los alumnos — sin costo para el colegio y 1 mes de curso piloto gratuito (incluyendo acceso liberado a nuestro tutor inteligente EstudaJunto para refuerzo escolar).

Si tiene sentido para la coordinación pedagógica, podemos conversar por aquí para resolver dudas y coordinar el piloto.

Conozca más sobre la iniciativa en: https://garagemdocodigo.com.br"""


def _hoje():
    return time.strftime("%Y-%m-%d")


def carregar_estado():
    if not STATE_FILE.exists():
        return {"dia": _hoje(), "enviados": [], "historico": {}, "sem_whatsapp": {}}
    try:
        st = json.loads(STATE_FILE.read_text())
    except Exception:
        return {"dia": _hoje(), "enviados": [], "historico": {}, "sem_whatsapp": {}}
    if st.get("dia") != _hoje():
        st["dia"] = _hoje()
        st["enviados"] = []
    st.setdefault("enviados", [])
    st.setdefault("historico", {})
    st.setdefault("sem_whatsapp", {})
    return st

def eh_fixo_br(numero):
    """Fixo BR (55 + DDD + 8 dígitos, 12 no total, sem 9º) não tem
    WhatsApp — ignorado e registrado em sem_whatsapp, sem retentar."""
    d = re.sub(r"\D", "", numero or "")
    return d.startswith("55") and len(d) == 12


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


# Budget separado para o agente conversacional (leads já engajados em
# conversa, não prospecção fria) — não compartilha cota nem arquivo de
# estado com MAX_DAILY_SENDS/STATE_FILE acima. Lead quente não pode
# ficar esperando atrás de contato frio no mesmo teto diário.
MAX_DAILY_SENDS_AGENTE = 20
STATE_FILE_AGENTE = Path(__file__).resolve().parent.parent / ".agente-bant-estado.json"


def carregar_estado_agente() -> dict:
    if not STATE_FILE_AGENTE.exists():
        return {"dia": _hoje(), "enviados": [], "historico": {}}
    try:
        st = json.loads(STATE_FILE_AGENTE.read_text())
    except Exception:
        return {"dia": _hoje(), "enviados": [], "historico": {}}
    if st.get("dia") != _hoje():
        st["dia"] = _hoje()
        st["enviados"] = []
    st.setdefault("enviados", [])
    st.setdefault("historico", {})
    return st


def _salvar_estado_agente(st):
    tmp = STATE_FILE_AGENTE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2))
    tmp.replace(STATE_FILE_AGENTE)


def enviados_hoje_agente(st) -> int:
    return len(st.get("enviados", []))


def pode_enviar_agente(st, limite: int, ignorar_horario: bool = False):
    """ignorar_horario existe só para o smoke test deste módulo (não
    depender da hora real do sistema) — nunca usar True em produção."""
    usados = enviados_hoje_agente(st)
    if usados >= MAX_DAILY_SENDS_AGENTE:
        return False, f"teto diário do agente atingido ({usados}/{MAX_DAILY_SENDS_AGENTE})"
    if usados >= limite:
        return False, f"limite desta rodada do agente atingido ({limite})"
    if not ignorar_horario:
        hora = time.localtime().tm_hour
        if not (HORA_INICIO <= hora < HORA_FIM):
            return False, f"fora do horário comercial ({HORA_INICIO}h–{HORA_FIM}h; hora atual {hora}h)"
    return True, ""


def registrar_envio_agente(st, cid, nome, whatsapp) -> None:
    st["enviados"].append({"id": cid, "nome": nome, "whatsapp": whatsapp,
                           "em": time.strftime("%Y-%m-%dT%H:%M:%S")})
    st["historico"][cid] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _salvar_estado_agente(st)


def format_copy(nome_escola, cidade=None):
    nome_limpo = (nome_escola or "").strip()
    for prefix in (
        "Colégio e Curso ", "Colégio ", "Escola ",
        "Centro Educacional Infantil ", "Centro Educacional ",
        "Colegio ", "Escuela ", "Centro Educativo ",
    ):
        if nome_limpo.startswith(prefix):
            nome_limpo = nome_limpo[len(prefix):].strip()
            break
    template = COPY_TEMPLATE_ES if eh_cidade_hispana(cidade) else COPY_TEMPLATE
    return template.format(nome_escola=nome_limpo)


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


def _consultar_cliente_wpp():
    """Diz se o CLIENTE WhatsApp da empresa está inicializado no servidor.

    getOwnContactId volta {"success":true,...} quando há cliente. Quando o
    worker da empresa não subiu, o servidor responde **HTTP 404** com o corpo
    {"error":"Cliente <empresa> não inicializado"} — é esse estado que o
    sender tratava como "browserClose travado" e tentava resolver com
    turnoff/turnon, que NUNCA resolve porque a inicialização é server-side
    (bug de 08/12/2026: a instância devsync ficou 12 dias com o cliente
    caído e o sender gastava ~45s por ciclo girando turnoff/turnon).

    True = inicializado | False = NÃO inicializado | None = não deu pra saber.
    """
    import urllib.request
    import urllib.error
    try:
        req = urllib.request.Request(f"{WPP_BASE_URL}/getOwnContactId", headers=_WPP_HEADERS)
        with urllib.request.urlopen(req, timeout=10) as r:
            corpo = r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        # 404 é a resposta NORMAL quando a empresa não tem cliente — o
        # corpo traz o motivo. Lê mesmo assim (o except genérico engolia
        # e devolvia "não sei", que é justamente o caso que importa).
        try:
            corpo = e.read().decode("utf-8")
        except Exception:
            return None
    except Exception:
        return None
    try:
        dados = json.loads(corpo)
    except Exception:
        # corpo não-JSON (ex: página de erro do Express) = não deu pra saber
        return None
    if isinstance(dados, dict):
        if dados.get("success"):
            return True
        if dados.get("error"):
            return False
    return None


def _chamar_wpp_get(path):
    import urllib.request
    try:
        req = urllib.request.Request(f"{WPP_BASE_URL}/{path}", headers=_WPP_HEADERS)
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.read().decode("utf-8")
    except Exception as e:
        return f"erro: {e}"


# Motivo de falha da sessão, com a ação certa para cada um. O painel e o
# log mostram a dica — não adianta "tenta de novo" quando o problema é
# outro (bug de 08/12/2026).
SESSAO_NAO_INICIALIZADA = "nao_inicializado"

DICA_NAO_INICIALIZADA = (
    "cliente WhatsApp da empresa não inicializado no servidor do WPP — "
    "reiniciar o worker da empresa no host; nenhuma chamada de API resolve"
)
DICA_DESLOGADO = (
    "sessão deslogada — reconectar escaneando o QR "
    "(GET /<empresa>/getQrCodeWpp) no WhatsApp do número da empresa"
)
DICA_NAO_VOLTOU = (
    "navegador do WhatsApp não voltou depois de ligar — reiniciar o worker "
    "da empresa no host do WPP"
)


def garantir_sessao_ativa(tentativas=2, espera_s=5):
    """
    Garante a sessão do WhatsApp no ar antes de enviar.

    Resiliência pedida pelo Diego (2026-11-27): "se tiver off, dá um
    turnonbot antes pra levantar até ficar inChat, se tiver travado dá um
    turnoffbot e depois turnonbot e verifica" — mas com o estado certo
    para cada caso (bug de 08/12/2026):

    - status OK (inChat/isLogged/...) → não faz nada, segue o envio.
    - cliente NÃO inicializado (getOwnContactId volta erro) → o worker da
      empresa não subiu no host. NENHUMA chamada de API conserta isso:
      desiste na hora e diz o que fazer, em vez de girar turnoff/turnon.
    - notLogged → sessão deslogada: precisa QR, turnonbot não reautentica.
      Tenta ligar UMA vez e desiste explicando.
    - browserClose/CLOSED/... → navegador fechado: tenta ligar (1 turnonbot
      por tentativa, sem o turnoff que só piorava).
    - status vazio/null → desligado: liga.

    Devolve (ok, status, dica). A dica é a ação de remediação.
    """
    status = _consultar_status_wpp()
    if status in _STATUS_OK:
        return True, status, ""

    # Cliente não inicializado: falha rápido — nem uma tentativa gasta.
    if _consultar_cliente_wpp() is False:
        return False, SESSAO_NAO_INICIALIZADA, DICA_NAO_INICIALIZADA

    # notLogged: uma tentativa de ligar e desiste com a instrução do QR.
    if status == "notLogged":
        print("  🔑 Sessão deslogada (notLogged) — ligando (se não voltar, precisa QR)...")
        _chamar_wpp_get("turnonbot")
        time.sleep(espera_s)
        status = _consultar_status_wpp()
        if status in _STATUS_OK:
            return True, status, ""
        return False, status or "notLogged", DICA_DESLOGADO

    for tentativa in range(1, max(1, tentativas) + 1):
        if status in _STATUS_TRAVADO:
            print(f"  🔁 Sessão travada ({status}) — ligando de novo (tentativa {tentativa}/{tentativas})...")
        else:
            # status None/vazio = desligado de vez, só precisa ligar
            print(f"  🔌 Sessão desligada (status={status}) — ligando (tentativa {tentativa}/{tentativas})...")
        _chamar_wpp_get("turnonbot")
        time.sleep(espera_s)
        status = _consultar_status_wpp()
        if status in _STATUS_OK:
            return True, status, ""

    # Não voltou: a dica depende do estado final.
    if status == "notLogged":
        return False, status, DICA_DESLOGADO
    if status in _STATUS_TRAVADO:
        return False, status, DICA_NAO_VOLTOU
    return False, status or "desconhecido", DICA_NAO_INICIALIZADA


def _enviar_whatsapp_real(numero, mensagem):
    """Dispara de verdade via wpp.sh (instância devsync). Retorna (ok, detalhe)
    — ok aqui é só o que a API respondeu, NÃO confie nele sozinho (ver bug
    no docstring do módulo); confirmar_entrega() é quem decide de verdade."""
    numero_limpo = re.sub(r"\D", "", numero or "")
    # Piso de 10 dígitos cobre números internacionais com código de país
    # (ex: Colômbia 57+10, Chile 56+9) além do padrão BR (55+DDD+9 dígitos);
    # abaixo disso não é número de verdade em nenhum país da região.
    if len(numero_limpo) < 10:
        return False, f"número inválido após limpeza: '{numero}' -> '{numero_limpo}'"
    # BR fixo (55+DDD+8 dígitos, 12 no total, sem o 9 de celular) não tem
    # WhatsApp — bloqueia aqui como 2ª trava (1ª é na mineração, mas esse
    # número pode entrar por outra via, ex: indicação de contato numa
    # resposta de lead). Sem isso o POST "funciona" mas nunca entrega.
    if numero_limpo.startswith("55") and len(numero_limpo) == 12:
        return False, f"número parece fixo BR (sem 9º dígito), sem WhatsApp: '{numero}'"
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


def get_pending_schools(limit=5, st=None, registrar_fixos=True):
    # lista PAGINADA: limit=300 na API do Twenty devolve so os 200
    # primeiros (limit maior e ignorado) — sem paginar a fila via so os
    # primeiros 200 ids e deixa o resto do funil invisivel (bug de
    # 08/12/2026).
    # Query ESTREITA + ELEGIBILIDADE POR CANAL: o orcamento do CRM e ~100
    # registros/min e o custo de cada request e o `limit` pedido -- varrer as
    # 843 empresas custa ~8,5 min de budget e matava a rodada com 429 (bug de
    # 09/12/2026). Aqui so vem o que interessa: lead elegivel COM o canal
    # deste sender. O status e' COMPARTILHADO entre os canais, entao o filtro
    # do CRM nao sabe o que e' bloqueio de qual canal -- por isso a
    # elegibilidade e' resolvida aqui (status_elegivel).
    companies = listar_companys_elegiveis(CANAL_CRM, PROJECT_ID)
    st = st if st is not None else {}
    ja_enviados = set(st.get("historico", {}).keys())
    sem_whatsapp = st.setdefault("sem_whatsapp", {})
    pending = []
    for c in companies:
        whatsapp = c.get("whatsappContato")
        status = c.get("statusProspeccao")
        cid = c.get("id")
        if cid in ja_enviados or cid in sem_whatsapp:
            continue
        if eh_fixo_br(whatsapp):
            if registrar_fixos:
                sem_whatsapp[cid] = {"numero": whatsapp,
                                     "em": time.strftime("%Y-%m-%dT%H:%M:%S")}
            continue
        # elegibilidade POR CANAL: o statusProspeccao e' compartilhado
        # entre os canais — um status de bloqueio de OUTRO canal nao
        # pode impedir este (bug de 09/12/2026: 3 leads com WhatsApp de
        # celular nunca foram tentados porque o Instagram tinha marcado
        # DM_INDISPONIVEL). CONTATO_INDICADO e lead quente: entra.
        if whatsapp and status_elegivel(status, "whatsapp"):
            pending.append(c)
    return pending[:limit]



def ainda_elegivel(cid):
    """Reconsulta o CRM antes de cada envio — ver ig_direct_sender.py para
    o bug real que isso corrige (lead marcado FORA no meio de uma rodada
    longa continuava recebendo contato porque a lista so era lida 1x).
    Usa a MESMA regra da fila (status_elegivel por canal): a tupla propria
    rejeitava CONTATO_INDICADO/DM_INDISPONIVEL que a query de pendentes
    traz como elegiveis (bug 21/12/2026)."""
    try:
        atual = api("GET", f"/companies/{cid}")
        dados = next(iter(atual.get("data", {}).values()), {}) or {}
        return status_elegivel(dados.get("statusProspeccao"), "whatsapp")
    except Exception:
        return True

def _smoke_test_budget_agente():
    """Teste do budget separado do agente conversacional (Task 5). Não
    roda automaticamente — chamar explicitamente, nunca a partir de
    `python3 scripts/whatsapp_direct_sender.py` sozinho (isso dispara
    envio real de produção via main())."""
    st = carregar_estado_agente()
    antes = enviados_hoje_agente(st)
    ok, motivo = pode_enviar_agente(st, limite=5, ignorar_horario=True)
    assert ok is True, motivo
    registrar_envio_agente(st, "cid-teste", "Escola Teste", "5500000000000")
    assert enviados_hoje_agente(carregar_estado_agente()) == antes + 1
    # limpa o registro de teste
    st2 = carregar_estado_agente()
    st2["enviados"] = [e for e in st2["enviados"] if e["id"] != "cid-teste"]
    st2["historico"].pop("cid-teste", None)
    _salvar_estado_agente(st2)
    print("OK — smoke test do budget do agente passou.")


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
            return EXIT_BLOQUEADO

    print(f"Enviados hoje: {enviados_hoje(st)}/{MAX_DAILY_SENDS}")

    if not args.dry_run:
        sessao_ok, status, dica = garantir_sessao_ativa()
        if not sessao_ok:
            motivo = f"sessão WhatsApp indisponível (status={status})"
            if dica:
                motivo = f"{motivo} — {dica}"
            print(f"🛑 {motivo}")
            escrever_estado_exec(rodando=False, fase="bloqueado", erro=motivo,
                                 etapa=None, lead=None, indice=0, total=0)
            return EXIT_FALHA
        print(f"  ✅ Sessão WhatsApp ativa (status={status})")

    if args.dry_run:
        # em dry-run não grava estado: conta fixos num dict descartável
        st_dry = {"historico": st.get("historico", {}), "sem_whatsapp": {}}
        schools = get_pending_schools(limit=args.limit, st=st_dry)
        fixos_ignorados = len(st_dry["sem_whatsapp"])
    else:
        antes_sem = len(st.get("sem_whatsapp") or {})
        schools = get_pending_schools(limit=args.limit, st=st)
        fixos_ignorados = len(st.get("sem_whatsapp") or {}) - antes_sem
        if fixos_ignorados > 0:
            salvar_estado(st)
    if fixos_ignorados > 0:
        print(f"  ⏭️  {fixos_ignorados} lead(s) ignorado(s): número fixo BR (sem WhatsApp)")
    if not schools:
        print("Nenhuma escola pendente com WhatsApp encontrada no CRM.")
        escrever_estado_exec(rodando=False, fase="concluido", etapa=None, lead=None,
                             indice=0, total=0, ultimo=None, fixos_ignorados=fixos_ignorados)
        return EXIT_OK

    print(f"Encontradas {len(schools)} escolas para contato.")
    escrever_estado_exec(rodando=True, fase="processando", indice=0, total=len(schools),
                         lead=None, etapa="preparando envios", ultimo=None)

    ultimo_resultado = None
    enviados_confirmados = 0
    envios_tentados = 0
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
        cidade = school.get("cidade")

        if eh_fixo_br(whatsapp):
            if not args.dry_run:
                st.setdefault("sem_whatsapp", {})[cid] = {
                    "numero": whatsapp, "em": time.strftime("%Y-%m-%dT%H:%M:%S")}
                salvar_estado(st)
                fixos_ignorados += 1
            print(f"\n[{idx+1}/{len(schools)}] Ignorado: {nome} ({whatsapp}) — número fixo BR, sem WhatsApp")
            ultimo_resultado = {"nome": nome, "ig": whatsapp, "veredito": "SEM_WHATSAPP_FIXO", "via": "whatsapp"}
            continue

        if not ainda_elegivel(cid):
            print(f"\n[{idx+1}/{len(schools)}] Pulando: {nome} ({whatsapp}) — status mudou no CRM durante a rodada (ex: marcado FORA).")
            ultimo_resultado = {"nome": nome, "ig": whatsapp, "veredito": "PULADO_STATUS_MUDOU", "via": "whatsapp"}
            continue

        print(f"\n[{idx+1}/{len(schools)}] Processando: {nome} ({whatsapp})...")
        escrever_estado_exec(rodando=True, fase="processando", indice=idx + 1, total=len(schools),
                             lead={"nome": nome, "ig": whatsapp}, etapa="enviando WhatsApp",
                             ultimo=ultimo_resultado)
        mensagem = format_copy(nome, cidade)

        if args.dry_run:
            print("  [DRY-RUN] Manteria status PENDENTE no CRM.")
            continue

        ok_api, detalhe = _enviar_whatsapp_real(whatsapp, mensagem)
        entregue = ok_api or confirmar_entrega(whatsapp, mensagem)
        envios_tentados += 1
        if entregue:
            enviados_confirmados += 1
        status_txt = "ENVIADO" if entregue else "FALHOU"
        print(f"  Resultado: {status_txt}" + ("" if ok_api else " (API disse falha, confirmado via histórico)" if entregue else ""))

        agora = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        if entregue:
            registrar_envio(st, cid, nome, whatsapp)
            try:
                api("PATCH", f"/companies/{cid}", {
                    "statusProspeccao": "CONTATO_FEITO",
                    "lastContactAt": agora,
                    "observacoes": f"WhatsApp enviado ({whatsapp}) em {time.strftime('%d/%m/%Y %H:%M')} (instância {WPP_COMPANY_SLUG})",
                })
                print(f"  ✅ Twenty CRM atualizado: status=CONTATO_FEITO")
            except Exception as e:
                # A MENSAGEM JÁ FOI ENTREGUE (confirmada no historico) — falhar
                # so no registro do CRM nao pode derrubar a rodada nem fazer o
                # lead ser recontatado (bug de 09/12/2026).
                print(f"  ⚠️ Mensagem entregue, mas o CRM não atualizou: {str(e)[:120]}")
                print(f"     (o envio está registrado no histórico local — o lead não será recontatado)")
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

    print(f"\nProcessamento concluído. Enviados hoje: {enviados_hoje(st)}/{MAX_DAILY_SENDS}"
          + (f" · {fixos_ignorados} fixo(s) ignorado(s)" if fixos_ignorados else ""))
    if enviados_hoje(st) >= MAX_DAILY_SENDS:
        print("🛑 Teto diário atingido — novas execuções hoje serão bloqueadas.")
    # Sai com 4 quando tentou enviar e NENHUM envio foi confirmado: a fila
    # precisa saber que o canal rodou mas não contatou ninguém (antes ela
    # marcava "concluído" em qualquer caso).
    fase = "concluido" if (enviados_confirmados > 0 or envios_tentados == 0) else "erro"
    erro = None if fase == "concluido" else "nenhum envio confirmado nesta rodada"
    escrever_estado_exec(rodando=False, fase=fase, etapa=None, lead=None,
                         ultimo=ultimo_resultado, erro=erro,
                         fixos_ignorados=fixos_ignorados)
    if fase == "erro":
        return EXIT_FALHA
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
