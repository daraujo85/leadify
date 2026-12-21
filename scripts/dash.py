#!/usr/bin/env python3
"""
Dashboard mínimo para gerenciar a validação de leads.

Sobe um servidor local que lê o progresso da validação e mostra:
  - placar por veredito
  - a fila de retentativa (TIMEOUT/INACESSIVEL)
  - a lista de leads com filtro por veredito e busca
  - o motivo de cada decisão

Sem dependência externa: só a biblioteca padrão.

Uso:
  python3 scripts/dash.py            # abre em http://localhost:8099
  python3 scripts/dash.py --porta 9000
"""
import argparse
import json
import sys
import time
import subprocess
import threading
import os
import signal
import hashlib
import re
import hmac
import secrets
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, urlencode
import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parent))
import fila_contato

AQUI = Path(__file__).resolve().parent.parent
PROGRESSO = AQUI / ".validacao-progresso.json"
CACHE = AQUI / ".cache-perfis.json"
VOCAB = AQUI / ".vocabulario.json"
GEOCACHE = AQUI / ".cache-geocoding.json"
DIST = AQUI / "dash-app" / "dist"
ESTADO = AQUI / ".validacao-estado.json"


def carregar(caminho, padrao=None):
    try:
        return json.loads(caminho.read_text())
    except Exception:
        return padrao if padrao is not None else {}


# ── autenticação ───────────────────────────────────────────────────────────
# Senha em LEADIFY_SENHA (env) ou ~/.claude/secrets/leadify.env.
# Sessão = cookie assinado, válido por 30 dias.
SESSAO_VALIDADE = 30 * 24 * 3600
_SESSOES = {}          # token -> expira_em

# Rate limit por IP: no máx. 5 tentativas por 15 min. Protege os 6 dígitos.
_TENTATIVAS = {}       # ip -> [timestamps]
MAX_TENTATIVAS = 5
JANELA_TENTATIVAS = 15 * 60


def _ip_cliente(req):
    # atrás do túnel Cloudflare, o IP real vem no CF-Connecting-IP
    return (req.headers.get("CF-Connecting-IP")
            or req.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or req.client_address[0])


def pode_tentar(ip):
    agora = time.time()
    hist = [t for t in _TENTATIVAS.get(ip, []) if agora - t < JANELA_TENTATIVAS]
    _TENTATIVAS[ip] = hist
    return len(hist) < MAX_TENTATIVAS


def registrar_tentativa(ip):
    _TENTATIVAS.setdefault(ip, []).append(time.time())


def limpar_tentativas(ip):
    _TENTATIVAS.pop(ip, None)


def _segredo():
    """Chave de assinatura das sessões. Persistida para sobreviver a restart."""
    arq = AQUI / ".leadify-segredo"
    if arq.exists():
        return arq.read_text().strip()
    seg = secrets.token_urlsafe(48)
    arq.write_text(seg)
    arq.chmod(0o600)
    return seg


def _env_leadify(chave):
    """Lê uma variável de ~/.claude/secrets/leadify.env (ou do ambiente)."""
    if os.environ.get(chave):
        return os.environ[chave].strip()
    arq = Path.home() / ".claude/secrets/leadify.env"
    if arq.exists():
        for linha in arq.read_text().splitlines():
            if linha.startswith(chave + "="):
                return linha.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _segredo_totp():
    return _env_leadify("LEADIFY_TOTP_SECRET")


def totp_atual(segredo=None, passo=None):
    """Código TOTP de 6 dígitos (RFC 6238, SHA-1, 30s) — só biblioteca padrão."""
    import struct as _st
    segredo = segredo or _segredo_totp()
    if not segredo:
        return None
    # padding do base32
    seg = segredo.upper()
    seg += "=" * (-len(seg) % 8)
    chave = base64.b32decode(seg)
    contador = int((passo if passo is not None else time.time()) // 30)
    msg = _st.pack(">Q", contador)
    h = hmac.new(chave, msg, hashlib.sha1).digest()
    offset = h[-1] & 0x0F
    codigo = _st.unpack(">I", h[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{codigo % 1_000_000:06d}"


def totp_valido(codigo, janela=1):
    """Aceita o código atual e ±1 passo (30s), tolerando relógio levemente fora."""
    codigo = (codigo or "").strip().replace(" ", "")
    if not re.fullmatch(r"\d{6}", codigo):
        return False
    agora = time.time()
    for desloc in range(-janela, janela + 1):
        esperado = totp_atual(passo=agora + desloc * 30)
        if esperado and hmac.compare_digest(codigo, esperado):
            return True
    return False


def criar_sessao():
    tok = secrets.token_urlsafe(32)
    _SESSOES[tok] = time.time() + SESSAO_VALIDADE
    return tok


def sessao_valida(req):
    cookie = req.headers.get("Cookie") or ""
    for parte in cookie.split(";"):
        if parte.strip().startswith("leadify_sess="):
            tok = parte.split("=", 1)[1].strip()
            exp = _SESSOES.get(tok)
            if exp and exp > time.time():
                return True
            _SESSOES.pop(tok, None)
    return False


_CRM_CACHE = {"em": 0, "por_id": {}, "scan": False}

# Cidades que falharam no Nominatim (rede/timeout) -> epoch da falha.
# Seguradas por 10min pra não gastar o teto de geocodificação da chamada.
_GEOCODE_FALHA = {}

# Varreduras em andamento: (alvo, cidade) -> Popen
# browser-harness controla UM único Chrome pessoal compartilhado: rodar duas
# varreduras ao mesmo tempo faz ambas disputarem a mesma aba/CDP e pode travar
# uma delas indefinidamente (nunca termina, nunca aparece erro). Por isso a
# fila é estritamente serial — nunca mais de uma varredura viva por vez.
VARREDURAS = {}
LOG_ATUAL = AQUI / ".varredura.log"

# Watchdog: se a varredura ativa ficar sem atualizar o estado por mais que
# isso, consideramos travada (Chrome preso, CDP sem resposta) e matamos a
# árvore de processos inteira — não só marcamos "interrompido" na tela.
WATCHDOG_SEGUNDOS = 8 * 60


def varreduras_ativas():
    """Processos vivos, limpando os que já terminaram."""
    vivos = {}
    for chave, p in list(VARREDURAS.items()):
        if p.poll() is None:
            vivos[chave] = p
        else:
            del VARREDURAS[chave]
    return vivos


def _matar_arvore(pid):
    """Mata o grupo de processos inteiro (o subprocesso pode ter filhos
    próprios, como o browser-harness). start_new_session=True no Popen
    garante que o pid é líder do seu próprio grupo."""
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except ProcessLookupError:
        pass
    except Exception:
        try:
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass


def verificar_watchdog():
    """Chamado a cada /api/dados: mata varredura travada (sem avanço há
    WATCHDOG_SEGUNDOS) e libera a fila para a próxima cidade."""
    estado = carregar(ESTADO, {})
    if not estado.get("rodando") or not estado.get("atualizado_em"):
        return
    import datetime
    try:
        t = datetime.datetime.strptime(estado["atualizado_em"], "%Y-%m-%dT%H:%M:%S")
    except Exception:
        return
    parado_ha = (datetime.datetime.now() - t).total_seconds()
    if parado_ha <= WATCHDOG_SEGUNDOS:
        return
    ativos = varreduras_ativas()
    for chave, p in list(ativos.items()):
        _matar_arvore(p.pid)
        VARREDURAS.pop(chave, None)
    estado["rodando"] = False
    estado["fase"] = "travado_morto_pelo_watchdog"
    estado["erro"] = f"sem avanço por {int(parado_ha)}s — processo morto automaticamente"
    tmp = ESTADO.with_suffix(".tmp")
    tmp.write_text(json.dumps(estado, ensure_ascii=False, indent=2))
    tmp.replace(ESTADO)


def iniciar_varredura(alvo, cidade, limite=None, pausa=3.0):
    """Dispara o orquestrador para UMA cidade/termo. Retorna id da varredura.

    Estritamente serial: se QUALQUER varredura estiver rodando (de qualquer
    cidade/termo), recusa iniciar uma nova — nunca duas ao mesmo tempo
    disputando o mesmo Chrome.

    Também recusa se a fila de contato (Instagram DM) estiver ativa: ambas
    controlam o MESMO Chrome pessoal via browser-harness, e rodar junto
    trava uma das duas (ver WATCHDOG_SEGUNDOS).

    RESILIENTE (decisão do Diego, 2026-11-26): "sempre quando apertar um play
    ali, ele tem que dar o jeito dele lá e executar" — antes de recusar por
    "já rodando", roda o watchdog pra destravar qualquer processo morto/
    travado sem avanço. Sem Claude Code no meio, o usuário não pode precisar
    clicar "Parar" manualmente antes de poder clicar "Iniciar" de novo.
    """
    verificar_watchdog()  # destrava sozinho se algo anterior travou

    ativos = varreduras_ativas()
    if ativos:
        chave_ativa = next(iter(ativos))
        return None, f"já existe uma varredura rodando ({chave_ativa}) — aguarde terminar"

    estado_contato = fila_contato.carregar_estado()
    if estado_contato.get("rodando"):
        return None, (f"fila de contato está ativa (canal: {estado_contato.get('canal_atual')}) "
                      "— ambas usam o mesmo Chrome, aguarde terminar")

    chave = f"{alvo}@{cidade}".lower()

    # Termo + cidade SEMPRE liga o minerador antes de validar (decisão do
    # Diego, 2026-11-26: "quando eu boto um termo ali e escolho uma cidade,
    # é pra ele ligar o minerador. Não é pra ele olhar nada numa base
    # nossa") — nunca só filtra o CRM existente; busca escolas novas na web
    # pra essa cidade primeiro (scripts/buscar_e_validar.py).
    if cidade:
        cmd = [sys.executable, "-u", str(AQUI / "scripts/buscar_e_validar.py"),
               "--alvo", alvo, "--cidade", cidade, "--pausa", str(pausa)]
        if limite:
            cmd += ["--limite", str(limite)]
    else:
        cmd = [sys.executable, "-u", str(AQUI / "scripts/orquestra_validacao.py"),
               "--alvo", alvo, "--pausa", str(pausa)]
        if limite:
            cmd += ["--limite", str(limite)]
    log = open(AQUI / f".varredura-{chave.replace('@','-')}.log", "ab", buffering=0)
    p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                         cwd=str(AQUI), start_new_session=True)
    VARREDURAS[chave] = p
    return chave, None


def parar_varredura(chave):
    p = VARREDURAS.get(chave)
    if not p or p.poll() is not None:
        VARREDURAS.pop(chave, None)
        return False, "não está rodando"
    _matar_arvore(p.pid)
    VARREDURAS.pop(chave, None)
    return True, None



# País conhecido pras cidades fora do Brasil que o projeto já minerou —
# sem isso o Nominatim desambigua mal nomes repetidos mundo afora (ex:
# "Santiago" sozinho resolve pra Santiago/Costa Rica, não Chile; bug
# encontrado 2026-11-30 ao expandir a prospecção pra LatAm hispana +
# Portugal/Espanha). Cidade fora deste mapa busca sem país (comportamento
# antigo, cobre o Brasil que é a maioria dos leads).
_PAIS_CIDADE = {
    "buenos aires": "Argentina",
    "santiago": "Chile",
    "bogota": "Colombia", "bogotá": "Colombia",
    "montevideo": "Uruguay", "montevidéu": "Uruguay",
    "lima": "Peru",
    "la paz": "Bolivia",
    "quito": "Ecuador",
    "caracas": "Venezuela",
    "asuncion": "Paraguay", "assunção": "Paraguay",
    "madrid": "España", "barcelona": "España", "sevilla": "España",
    "bilbao": "España", "malaga": "España", "málaga": "España",
    "zaragoza": "España", "valencia": "España",
    "lisboa": "Portugal", "porto": "Portugal",
    "cordoba": "Argentina", "córdoba": "Argentina",
    # cidades fora do mapa BR/pt que o Nominatim desambigua errado sem país
    "huachipato": "Chile",
    "andorra la vella": "Andorra",
    "oyala": "Equatorial Guinea",
}

def _geocodificar_cidades(cidades):
    """
    Resolve lat/lng de qualquer cidade sob demanda via Nominatim (OpenStreetMap,
    gratuito, sem chave), com cache permanente em disco — nunca geocodifica a
    mesma cidade duas vezes. Substitui a tabela fixa que só cobria a Região
    Serrana/RJ: o mapa agora funciona pra qualquer cidade nova (ex: Recife)
    sem precisar catalogar coordenada manualmente.
    Falha de rede/Nominatim é silenciosa — a cidade só fica de fora do mapa
    (já é o comportamento esperado hoje), nunca quebra o resto do dashboard.
    """
    cache = carregar(GEOCACHE, {})
    mudou = False
    # Política de uso do Nominatim: no máximo 1 requisição por segundo. Sem
    # espera, uma leva de cidades novas tomava 429 e a cidade ficava sem
    # coordenada silenciosamente.
    # TETO POR CHAMADA: com a paginação do CRM (fix de 08/12/2026) o painel
    # passou a ter ~81 cidades, ~20 delas sem coordenada. Resolver todas de
    # uma vez travava o /api/dados por meio minuto (o painel ficava em
    # branco). Resolve no máximo MAX_GEOCODIFICAR por chamada — as
    # restantes entram no poll seguinte (4s).
    MAX_GEOCODIFICAR = 4
    feitas = 0
    for cidade in cidades:
        chave = (cidade or "").strip().lower()
        if not chave or chave in cache:
            continue
        # cidade que já falhou por rede há pouco: não gasta slot do teto
        # (senão uma cidade com rede ruim trava a fila das outras)
        if time.time() - _GEOCODE_FALHA.get(chave, 0) < 600:
            continue
        if feitas >= MAX_GEOCODIFICAR:
            break
        feitas += 1
        try:
            import urllib.request as _ur
            import urllib.parse as _up
            # default Brasil (maioria dos leads) pras cidades fora do mapa
            # acima — sem NENHUM sufixo de país, nomes de cidade podem bater
            # coisa errada no Nominatim (ex: "Brasília" sozinho resolve pro
            # país "Brasil" inteiro, não a cidade; bug visto 2026-11-30).
            pais = _PAIS_CIDADE.get(chave, "Brasil")
            termo = f"{cidade}, {pais}"
            q = _up.urlencode({"q": termo, "format": "json", "limit": 1})
            req = _ur.Request(
                f"https://nominatim.openstreetmap.org/search?{q}",
                headers={"User-Agent": "leadify-dashboard/1.0 (uso interno)"},
            )
            with _ur.urlopen(req, timeout=8) as r:
                res = json.loads(r.read().decode("utf-8"))
            if res:
                cache[chave] = [float(res[0]["lat"]), float(res[0]["lon"])]
            else:
                cache[chave] = None  # não encontrado — não tenta de novo toda hora
            _GEOCODE_FALHA.pop(chave, None)
            mudou = True
        except Exception:
            # falha de rede/timeout: não grava no cache (tenta de novo depois),
            # mas segura a cidade por 10min pra não travar a fila do teto.
            _GEOCODE_FALHA[chave] = time.time()
        time.sleep(1.05)  # política do Nominatim: 1 req/s
    if mudou:
        # relê antes de gravar: outro processo (o painel + o warm-up) pode ter
        # geocodificado outra cidade no meio do caminho, e ela seria perdida.
        try:
            atual = carregar(GEOCACHE, {})
            atual.update(cache)
            cache = atual
        except Exception:
            pass
        tmp = GEOCACHE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2))
        tmp.replace(GEOCACHE)
    return cache


def _crm_scan_background():
    """Varre o CRM em SEGUNDO PLANO, uma página por vez.

    O orçamento do CRM (Twenty) é ~100 REGISTROS por minuto e o custo de
    cada request é o `limit` pedido — as 843 empresas do projeto custam
    ~8,5 minutos de budget. Fazer isso no meio do poll de 4s travava o
    painel (e o 429 derrubava o scan inteiro). Aqui a varredura roda numa
    thread, publica o progresso a cada página e nunca bloqueia quem lê.
    """
    import time as _t
    try:
        _sys.path.insert(0, str(AQUI / "scripts"))
        from sync_schools_crm import api, PROJECT_ID
        por_id = {}
        cursor = None
        while True:
            q = {"filter": f'projetoId[eq]:"{PROJECT_ID}"', "limit": 50}
            if cursor:
                q["starting_after"] = cursor
            res = api("GET", "/companies?" + urlencode(q))
            for c in res.get("data", {}).get("companies", []):
                dn = c.get("domainName") or {}
                site = dn.get("primaryLinkUrl") if isinstance(dn, dict) else None
                por_id[c["id"]] = {
                    "telefone": c.get("whatsappContato") or "",
                    "site": site or "",
                    "instagram": c.get("instagramContato") or "",
                    "email": c.get("emailContato") or "",
                    "cidade": c.get("cidade") or "",
                    "status": c.get("statusProspeccao") or "",
                }
            pi = res.get("pageInfo") or {}
            # publica o que já foi lido (o painel vai se preenchendo)
            _CRM_CACHE["por_id"] = dict(por_id)
            _CRM_CACHE["em"] = _t.time()
            if not pi.get("hasNextPage"):
                break
            cursor = pi.get("endCursor")
            if not cursor:
                break
            # ~50 registros por página: dentro do orçamento de 100/min
            time.sleep(1.2)
    except Exception as e:
        print(f"[dash] varredura do CRM parou: {str(e)[:120]}")
    finally:
        _CRM_CACHE["scan"] = False


def _contatos_crm():
    """Telefone, site, Instagram, e-mail, CIDADE e status do CRM.

    A varredura completa é cara (o CRM entrega ~100 registros/min) e por
    isso roda em segundo plano — o poll de 4s nunca espera por ela.
    """
    import time as _t
    if _t.time() - _CRM_CACHE["em"] < 60 and _CRM_CACHE["por_id"]:
        return _CRM_CACHE["por_id"]
    if not _CRM_CACHE.get("scan"):
        _CRM_CACHE["scan"] = True
        threading.Thread(target=_crm_scan_background, daemon=True).start()
    return _CRM_CACHE["por_id"]


_CONTATO_CACHE = {"em": 0, "pendentes": {"email": 0, "instagram": 0, "whatsapp": 0}}

# ── sessão do WhatsApp (instância devsync) pro painel ─────────────────────
# Se a sessão estiver fora, o painel tem que GRITAR isso — antes era só um
# "concluído" no estado e nada mais (o WhatsApp ficou 12 dias sem enviar
# nada e o painel dizia que tinha dado certo).
#
# Cache de 60s: a API do WPP limita getStatus a 100 req/min e o painel faz
# poll a cada 4s. Reusa as funções do sender, que já distinguem "cliente
# não inicializado" (precisa restart no host) de "deslogado" (precisa QR).
_WPP_CACHE = {"em": 0, "ok": True, "status": None, "dica": "", "qr_url": ""}


def _status_whatsapp():
    """Estado da sess��o do WhatsApp pro painel (ok, status, dica, url do QR)."""
    import time as _t
    if _t.time() - _WPP_CACHE["em"] < 60:
        return _WPP_CACHE
    _WPP_CACHE["em"] = _t.time()
    slug = os.environ.get("WPP_COMPANY_SLUG", "") or "devsync"
    qr_url = f"https://wpp.boletoazap.dev.br/{slug}/getQrCodeWpp"
    try:
        import whatsapp_direct_sender as _wpp
        status = _wpp._consultar_status_wpp()
        ok = status in _wpp._STATUS_OK
        dica = ""
        if not ok:
            if _wpp._consultar_cliente_wpp() is False:
                dica = _wpp.DICA_NAO_INICIALIZADA
            elif status == "notLogged":
                dica = _wpp.DICA_DESLOGADO
            else:
                dica = _wpp.DICA_NAO_VOLTOU
        _WPP_CACHE.update({"ok": ok, "status": status, "dica": dica, "qr_url": qr_url})
    except Exception as e:
        _WPP_CACHE.update({"ok": False, "status": None,
                           "dica": f"não deu pra consultar a sessão do WhatsApp: {e}"[:180],
                           "qr_url": qr_url})
    return _WPP_CACHE

# ── conta Instagram esperada (configurada pelo admin) ─────────────────────
# O dash NÃO roda browser-harness no GET (o Chrome é compartilhado e o poll
# é a cada 4s): só lê o status gravado pelo sender/funil em
# .ig-conta-status.json. Status de conta ANTIGA não vale após o admin trocar
# a conta esperada (comparação por `esperada`).
def _status_conta_instagram():
    try:
        import config_leadify
        import conta_instagram
        esperada = config_leadify.conta_instagram()
        st = conta_instagram.ler_status()
        verificada = bool(st) and st.get("esperada") == esperada
        return {
            "esperada": esperada,
            "verificada": verificada,
            "ok": bool(st.get("ok")) if verificada else True,
            "status": st.get("status") if verificada else "nao_verificada",
            "dica": (st.get("dica") or "") if verificada else "conta ainda não conferida — a próxima rodada confere",
            "em": st.get("em") if verificada else None,
        }
    except Exception as e:
        return {"esperada": "", "verificada": False, "ok": True,
                "status": "erro", "dica": str(e)[:160], "em": None}

# Status do CRM que significa "já entramos em contato com esse lead".
# CONTATO_FEITO é gravado pelo sender depois de CONFIRMAR a entrega;
# RESPONDEU é o lead que respondeu depois disso.
_STATUS_CONTATADO = ("CONTATO_FEITO", "RESPONDEU")
# Status em que o lead ainda NÃO foi contatado e é alcançável pela fila
# de prospecção — mesma lista que os senders usam (_STATUS_ELEGIVEL).
_STATUS_AGUARDA_1o_CONTATO = ("", "PENDENTE", "NOVO", "APROVADO")


def _progresso_contato(por_id):
    """Quantos leads já entramos em contato (por qualquer canal) e quantos
    ainda faltam para o PRIMEIRO contato.

    Fonte: statusProspeccao no CRM (é o sender que grava CONTATO_FEITO
    depois de confirmar a entrega). Reaproveita o MESMO cache de 60s da
    _contatos_crm() — o painel pede /api/dados a cada 4s, então não pode
    bater no CRM a cada poll.
    """
    ja = 0
    aguardam = 0
    com_canal = 0
    por_canal = {"email": 0, "instagram": 0, "whatsapp": 0}
    for c in (por_id or {}).values():
        status = (c.get("status") or "").strip().upper()
        canais = []
        if (c.get("telefone") or "").strip():
            canais.append("whatsapp")
        if (c.get("email") or "").strip():
            canais.append("email")
        if (c.get("instagram") or "").strip():
            canais.append("instagram")
        for k in canais:
            por_canal[k] += 1
        if not canais:
            continue
        com_canal += 1
        if status in _STATUS_CONTATADO:
            ja += 1
        elif status in _STATUS_AGUARDA_1o_CONTATO:
            aguardam += 1
    return {
        "ja_contatados": ja,
        "falta_primeiro_contato": aguardam,
        "total_com_canal": com_canal,
        "por_canal": por_canal,
    }


def _fixos_wpp_ignorados():
    try:
        import whatsapp_direct_sender as _wpp
        sem = _wpp.carregar_estado().get("sem_whatsapp") or {}
        return {"ignorados": len(sem)}
    except Exception:
        return {"ignorados": 0}

def status_contato():
    """Monta o bloco 'contato' consumido pelo painel de Iniciar Contato.
    Pendentes vêm de uma query ao CRM (cache de 30s — evita bater o Twenty
    a cada poll de 4s do dashboard)."""
    import time as _t
    if _t.time() - _CONTATO_CACHE["em"] > 30:
        try:
            _CONTATO_CACHE["pendentes"] = fila_contato.contar_pendentes()
            _CONTATO_CACHE["em"] = _t.time()
        except Exception:
            pass

    st = fila_contato.carregar_estado()
    # Usa carregar_estado() de cada sender (não o arquivo cru): o campo
    # "enviados" só é fisicamente zerado no disco quando o sender RODA de
    # novo depois de virar o dia — lendo o arquivo cru antes disso mostrava
    # o contador de ONTEM até a primeira execução real de hoje (bug achado
    # 2026-11-27: "Instagram diz 15/15 mas mandei iniciar agora de manhã").
    import email_direct_sender as _email_mod
    import ig_direct_sender as _ig_mod
    enviados_email = _email_mod.enviados_hoje(_email_mod.carregar_estado())
    enviados_ig = _ig_mod.enviados_hoje(_ig_mod.carregar_estado())
    enviados_wa = fila_contato.whatsapp_enviados_hoje(st)

    # Estado de execução AO VIVO escrito por email/ig/whatsapp_direct_sender.py
    # (qual escola está sendo processada agora, etapa, progresso, último
    # resultado) — pedido do Diego 2026-11-27: antes só mostrava "Enviando
    # via email…" sem nenhum detalhe do que de fato estava acontecendo.
    execucao = carregar(AQUI / ".fila-contato-execucao.json", {})

    return {
        "rodando": bool(st.get("rodando")),
        "canal_atual": st.get("canal_atual"),
        "execucao": execucao,
        "pendentes": _CONTATO_CACHE["pendentes"],
        "enviados_hoje": {"email": enviados_email, "instagram": enviados_ig, "whatsapp": enviados_wa},
        "tetos": {"email": 30, "instagram": 30, "whatsapp": fila_contato.MAX_DAILY_WHATSAPP},
        "erro": st.get("erro"),
        # progresso do contato (pedido do Diego 08/12/2026): quantos já
        # entramos em contato por qualquer canal e quantos faltam pro
        # primeiro contato. Sai do MESMO cache de 60s do _contatos_crm().
        "progresso": _progresso_contato(_contatos_crm()),
        # contador de ENVIOS: quantos já foram feitos e quantos restam
        # (pedido do Diego 09/12/2026 — o contador de contatos não mostrava
        # o que ainda tem para sair)
        "envios": fila_contato.contar_envios(),
        # sessão do WhatsApp: se estiver fora, o painel avisa em voz alta
        # (pedido do Diego 09/12/2026)
        "whatsapp_sessao": _status_whatsapp(),
        # conta Instagram configurada pelo admin + status da última conferência
        "instagram_conta": _status_conta_instagram(),
        # fixos BR ignorados (sem WhatsApp) — sender registra em sem_whatsapp
        "whatsapp_sem_numero": _fixos_wpp_ignorados(),
        # canais que rodaram sem conseguir contatar ninguém (bug de
        # 08/12/2026: antes entravam como "concluídos")
        "canais_concluidos": st.get("canais_concluidos") or [],
        "canais_bloqueados": st.get("canais_bloqueados") or {},
        "canais_com_erro": st.get("canais_com_erro") or {},
    }


# ── FUNIL DE VENDAS (leitura + classificação de respostas) ──────────────────

FUNIL_INTERACOES = AQUI / ".funil-interacoes.json"
FUNIL_EXEC = AQUI / ".funil-execucao.json"

_FUNIL_CACHE = {"em": 0, "etapas": {}}
_FUNIL_LOCK = threading.Lock()
_FUNIL_THREAD = {"thread": None}


def _salvar_funil_exec(**campos):
    """Estado ao vivo da leitura de respostas (mesmo padrão dos outros canais:
    tmp + replace, para não corromper o arquivo se o processo morrer)."""
    atual = {}
    try:
        if FUNIL_EXEC.exists():
            atual = json.loads(FUNIL_EXEC.read_text(encoding="utf-8"))
    except Exception:
        atual = {}
    atual.update(campos)
    atual["atualizado_em"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    tmp = FUNIL_EXEC.with_suffix(".tmp")
    tmp.write_text(json.dumps(atual, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(FUNIL_EXEC)


def status_funil():
    """
    Estado do funil: quantos leads estão em cada etapa (statusProspeccao no
    CRM), quantas interações já foram processadas, a última e se a leitura
    está rodando agora.
    """
    import time as _t
    if _t.time() - _FUNIL_CACHE["em"] > 60:
        try:
            _sys.path.insert(0, str(AQUI / "scripts"))
            from sync_schools_crm import api, PROJECT_ID
            res = api("GET", f'/companies?filter=projetoId[eq]:"{PROJECT_ID}"&limit=300')
            etapas = {}
            for c in res.get("data", {}).get("companies", []):
                s = (c.get("statusProspeccao") or "").strip().upper()
                if s:
                    etapas[s] = etapas.get(s, 0) + 1
            _FUNIL_CACHE.update({"em": _t.time(), "etapas": etapas})
        except Exception:
            pass

    inter = carregar(FUNIL_INTERACOES, {})
    total = 0
    ultima = None
    for cid, d in inter.items():
        ints = (d or {}).get("interacoes") or []
        total += len(ints)
        if ints:
            u = ints[-1]
            if ultima is None or (u.get("timestamp") or 0) > (ultima.get("timestamp") or 0):
                ultima = dict(u)
                ultima["company_id"] = cid

    return {
        "etapas": _FUNIL_CACHE["etapas"],
        "interacoes": total,
        "ultima": ultima,
        "execucao": carregar(FUNIL_EXEC, {}),
        "modulo_disponivel": (AQUI / "scripts" / "respostas_funil.py").exists(),
        "aprovacoes": _aprovacoes_pendentes(),
    }


def _aprovacoes_pendentes():
    """Respostas sugeridas pelo agente BANT aguardando aprovação do Diego.

    No shadow mode NADA sai pra escola sem passar por aqui: o Diego vê o
    texto integral de cada resposta sugerida e aprova por item (nunca em
    lote).
    """
    try:
        sys.path.insert(0, str(AQUI / "scripts"))
        from funil_interacoes import escalonamentos_pendentes
    except Exception:
        return []
    try:
        pendentes = escalonamentos_pendentes()
    except Exception:
        return []
    # Nome da escola vem do CRM (o estado local só tem o company_id).
    nomes = {}
    try:
        from sync_schools_crm import api, PROJECT_ID
        res = api("GET", f'/companies?filter=projetoId[eq]:"{PROJECT_ID}"&limit=300')
        for c in res.get("data", {}).get("companies", []):
            nomes[c.get("id")] = c.get("name") or ""
    except Exception:
        pass
    for p in pendentes:
        p["nome_escola"] = nomes.get(p.get("company_id")) or p.get("company_id")
    return pendentes


def iniciar_leitura_funil(dry_run: bool = False):
    """
    Dispara a leitura + classificação de respostas em background.

    Lê respostas nos 3 canais (WhatsApp, Instagram via Chrome, E-mail via
    IMAP), classifica a intenção via LLM e avança o lead no funil — sem
    nunca travar o painel: a thread escreve o estado em .funil-execucao.json
    e o front só mostra o que estiver lá.
    """
    import threading
    with _FUNIL_LOCK:
        th = _FUNIL_THREAD.get("thread")
        if th and th.is_alive():
            return False, "A leitura de respostas já está rodando."
        # A fila de contato (fila_contato._executar_fila_worker) também
        # chama respostas_funil.processar_todos automaticamente ao fim dos
        # 3 canais — nunca rodar os dois ao mesmo tempo (ambos usam o
        # mesmo Chrome via leitor_instagram_respostas, e disparam pro
        # mesmo CRM).
        if bool(fila_contato.carregar_estado().get("rodando")):
            return False, "Fila de contato está rodando — ela já lê o funil ao terminar; aguarde."

        def _worker():
            _salvar_funil_exec(rodando=True, fase="lendo", inicio=time.strftime("%Y-%m-%dT%H:%M:%S"),
                               resumo=None, erro=None)
            try:
                _sys.path.insert(0, str(AQUI / "scripts"))
                import respostas_funil
                desde = _funil_desde_ts()
                try:
                    resumo = respostas_funil.processar_todos(desde)
                except TypeError:
                    resumo = respostas_funil.processar_todos()
                _salvar_funil_exec(rodando=False, fase="concluido", resumo=resumo)
            except Exception as e:
                _salvar_funil_exec(rodando=False, fase="erro", erro=str(e)[:300])

        t = threading.Thread(target=_worker, name="FunilLeitura", daemon=True)
        t.start()
        _FUNIL_THREAD["thread"] = t
        return True, "Leitura de respostas iniciada."


def _funil_desde_ts() -> float:
    """Timestamp de referência: última execução do funil (ou 3 dias atrás,
    se nunca rodou). Evita reprocessar respostas antigas."""
    st = carregar(FUNIL_EXEC, {})
    ts = st.get("desde_ts")
    if ts:
        try:
            return float(ts)
        except Exception:
            pass
    return time.time() - 3 * 24 * 3600


def dados():
    verificar_watchdog()
    prog = carregar(PROGRESSO, {})
    concluidos = prog.get("concluidos", {})
    cache = carregar(CACHE, {})
    vocab = carregar(VOCAB, {})

    import re as _re

    def _escala100(txt):
        """Converte 'chave=0.99' para 'chave=99' no texto do motivo."""
        return _re.sub(r"=(0?\.\d+|1\.0+)\b",
                       lambda m: "=" + str(round(float(m.group(1)) * 100)), txt or "")

    contatos = _contatos_crm()
    contatados = fila_contato.obter_historico_contatados_por_canal()
    leads = []
    for _id, v in concluidos.items():
        ct = contatos.get(_id, {})
        leads.append({
            "id": _id,
            "telefone": ct.get("telefone", ""),
            "site": ct.get("site", ""),
            "instagram": ct.get("instagram", ""),
            "email": ct.get("email", ""),
            "cidade": ct.get("cidade", ""),
            "nome": v.get("nome") or "",
            "handle": v.get("handle") or "",
            "veredito": v.get("veredito") or "",
            "confianca": v.get("confianca") or 0,
            "via": v.get("via") or "",
            "motivo": _escala100(v.get("motivo") or ""),
            "status_crm": v.get("status_gravado") or "",
            "em": v.get("em") or "",
            "no_cache": (v.get("handle") or "").lower() in cache,
            "enviado_email": _id in contatados["email"],
            "enviado_instagram": _id in contatados["instagram"],
            "enviado_whatsapp": _id in contatados["whatsapp"],
        })
    leads.sort(key=lambda x: (x["veredito"], -x["confianca"]))

    placar = {}
    for l in leads:
        placar[l["veredito"]] = placar.get(l["veredito"], 0) + 1

    retentar = [l for l in leads if l["veredito"] in ("TIMEOUT", "INACESSIVEL")]
    vazios = [h for h, d in cache.items()
              if not (d.get("bio") or "").strip() and d.get("seguidores") is None]

    estado = carregar(ESTADO, {})
    # execução fica "velha" se o processo morreu sem fechar o estado
    if estado.get("rodando") and estado.get("atualizado_em"):
        import datetime
        try:
            t = datetime.datetime.strptime(estado["atualizado_em"], "%Y-%m-%dT%H:%M:%S")
            if (datetime.datetime.now() - t).total_seconds() > 300:
                estado["rodando"] = False
                estado["fase"] = "interrompido"
        except Exception:
            pass

    # série fixa de 24 horas do dia corrente (00h..23h): a barra preenche o
    # gráfico mesmo nos horários sem coleta, mostrando onde houve trabalho.
    hoje = time.strftime("%Y-%m-%d")
    contagem = {}
    for l in leads:
        em = l.get("em") or ""
        if em.startswith(hoje) and len(em) >= 13:
            contagem[em[11:13]] = contagem.get(em[11:13], 0) + 1
    serie = [{"hora": f"{h:02d}h", "n": contagem.get(f"{h:02d}", 0)} for h in range(24)]

    # distribuição por via de decisão
    por_via = {}
    for l in leads:
        v = l.get("via") or "?"
        por_via[v] = por_via.get(v, 0) + 1

    # faixas de confiança
    faixas = {"0.0-0.5": 0, "0.5-0.7": 0, "0.7-0.9": 0, "0.9-1.0": 0}
    for l in leads:
        c = float(l.get("confianca") or 0)
        k = ("0.0-0.5" if c < 0.5 else "0.5-0.7" if c < 0.7
             else "0.7-0.9" if c < 0.9 else "0.9-1.0")
        faixas[k] += 1

    # densidade por cidade — só conta leads ALVO (aprovados), pro mapa de calor
    por_cidade = {}
    # ...e o total de escolas LISTADAS por cidade (qualquer veredito). Sem
    # isso, uma cidade cujas escolas foram todas descartadas (Quito→FORA,
    # Huachipato→INCERTO) sumia do painel: o usuário via a escola na tabela
    # e a cidade não existia em lugar nenhum.
    por_cidade_listadas = {}
    for l in leads:
        cid = (l.get("cidade") or "").strip()
        if not cid:
            continue
        por_cidade_listadas[cid] = por_cidade_listadas.get(cid, 0) + 1
        if l.get("veredito") == "ALVO":
            por_cidade[cid] = por_cidade.get(cid, 0) + 1

    # Coordenadas de QUALQUER cidade com leads, geocodificadas sob demanda
    # (Nominatim) e cacheadas em disco — mapa nacional, não mais fixo no RJ.
    geocache = _geocodificar_cidades(por_cidade.keys())
    coordenadas_cidades = {
        cid.strip().lower(): geocache[cid.strip().lower()]
        for cid in por_cidade
        if geocache.get(cid.strip().lower())
    }

    return {
        "estado": estado,
        "placar": placar,
        "serie": serie,
        "varreduras": [
            {"chave": k, "pid": p.pid, "alvo": k.split("@")[0],
             "cidade": k.split("@")[-1]}
            for k, p in varreduras_ativas().items()
        ],
        "por_via": por_via,
        "faixas_confianca": faixas,
        "por_cidade": por_cidade,
        "por_cidade_listadas": por_cidade_listadas,
        "coordenadas_cidades": coordenadas_cidades,
        "contato": status_contato(),
        "funil": status_funil(),
        "total": len(leads),
        "leads": leads,
        "retentar": retentar,
        "cache": {"perfis": len(cache), "vazios": len(vazios), "vazios_handles": vazios[:20]},
        "vocabulario": {t: {"positivo": v.get("positivo") or [],
                            "negativo_forte": v.get("negativo_forte") or [],
                            "negativo_fraco": v.get("negativo_fraco") or [],
                            "gerado_por": v.get("_modelo") or v.get("_gerado_por") or "?",
                            "editado_por": v.get("_editado_por")}
                        for t, v in vocab.items()},
        "iniciado_em": prog.get("iniciado_em"),
    }


APP_JS = r"""
const $ = (s, raiz) => (raiz || document).querySelector(s);
const $$ = (s, raiz) => Array.from((raiz || document).querySelectorAll(s));
const esc = s => (s ?? "").toString().replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const fmt = n => (n || 0).toLocaleString("pt-BR");
// Capitaliza cada palavra (cidades vêm do CRM/geocoding em qualquer caixa:
// "recife", "NOVA FRIBURGO" etc. — sempre exibe com a 1ª letra maiúscula).
const capitalizarCidade = s => (s ?? "").toString().toLowerCase()
  .replace(/(^|\s|-)([a-zà-ú])/g, (_, pre, c) => pre + c.toUpperCase());

const ICONS = {
  search:'<svg viewBox="0 0 24 24"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>',
  refresh:'<svg viewBox="0 0 24 24"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>',
  play:'<svg viewBox="0 0 24 24"><polygon points="5 3 19 12 5 21 5 3"/></svg>',
  stop:'<svg viewBox="0 0 24 24"><rect x="6" y="6" width="12" height="12" rx="1"/></svg>',
  check:'<svg viewBox="0 0 24 24"><path d="M20 6 9 17l-5-5"/></svg>',
  x:'<svg viewBox="0 0 24 24"><path d="M18 6 6 18M6 6l12 12"/></svg>',
  help:'<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/><path d="M12 17h.01"/></svg>',
  zap:'<svg viewBox="0 0 24 24"><path d="M13 2 3 14h9l-1 8 10-12h-9l1-8z"/></svg>',
  brain:'<svg viewBox="0 0 24 24"><path d="M9 2a3 3 0 0 0-3 3v6a3 3 0 0 0 3 3 3 3 0 0 0 3-3v-1a3 3 0 0 1 3-3 3 3 0 0 1-3-3V5a3 3 0 0 0-3-3z"/></svg>',
  list:'<svg viewBox="0 0 24 24"><path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/></svg>',
  spline:'<svg viewBox="0 0 24 24"><path d="M3 12c3-9 6 9 9 0s6 9 9 0"/></svg>',
  lock:'<svg viewBox="0 0 24 24"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>',
  hand:'<svg viewBox="0 0 24 24"><path d="M11 20H5a2 2 0 0 1-2-2v-3l7-7a2 2 0 0 1 3 3L11 12h3a2 2 0 0 1 2 2v3"/></svg>',
  circle:'<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/></svg>',
  phone:'<svg viewBox="0 0 24 24"><path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6A19.79 19.79 0 0 1 2.08 4.18 2 2 0 0 1 4.06 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7A2 2 0 0 1 22 16.92z"/></svg>',
  globe:'<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><path d="M2 12h20M12 2a15.3 15.3 0 0 1 0 20 15.3 15.3 0 0 1 0-20z"/></svg>',
  ig:'<svg viewBox="0 0 24 24"><rect x="2" y="2" width="20" height="20" rx="5" ry="5"/><path d="M16 11.37A4 4 0 1 1 12.63 8 4 4 0 0 1 16 11.37z"/><line x1="17.5" y1="6.5" x2="17.51" y2="6.5"/></svg>',
  mail:'<svg viewBox="0 0 24 24"><rect x="2" y="4" width="20" height="16" rx="2"/><path d="m22 7-10 5L2 7"/></svg>',
  pin:'<svg viewBox="0 0 24 24"><path d="M20 10c0 6-8 12-8 12s-8-6-8-12a8 8 0 0 1 16 0z"/><circle cx="12" cy="10" r="3"/></svg>',
  ext:'<svg viewBox="0 0 24 24"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><path d="M15 3h6v6M10 14 21 3"/></svg>',
  save:'<svg viewBox="0 0 24 24"><path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><path d="M17 21v-8H7v8M7 3v5h8"/></svg>',
  reset:'<svg viewBox="0 0 24 24"><path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/></svg>',
  plus:'<svg viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>',
  up:'<svg viewBox="0 0 24 24"><path d="m18 15-6-6-6 6"/></svg>',
  down:'<svg viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></svg>',
  sort:'<svg viewBox="0 0 24 24"><path d="m3 11 9-9 9 9M3 21l9-9 9 9"/></svg>',
  hand2:'<svg viewBox="0 0 24 24"><path d="M18 11V6a2 2 0 0 0-2-2v0a2 2 0 0 0-2 2v0"/><path d="M14 10V4a2 2 0 0 0-2-2v0a2 2 0 0 0-2 2v2"/></svg>',
};

// ícones SVG via classe: <span class="ic">${ICONS[n]}</span>
const ic = (n) => `<span class="ic" aria-hidden="true">${ICONS[n] || ICONS.circle}</span>`;

// estado global
let D = null;
let filtro = "", busca = "", ordem = { campo: "", dir: 1 };
let formAlvo = "escola", formCidades = "", formLimite = "";
let contatoCanaisSel = { email: true, instagram: true, whatsapp: true };
let vocabTermo = "";
let vocabLocal = null;
let timer = null;

// ── login ─────────────────────────────────────────────────────
function telaLogin() {
  // sem sessão não faz sentido continuar pollando (cada tick só daria 401
  // e re-focaria o campo de login)
  if (timer) { clearInterval(timer); timer = null; }
  $("#app").hidden = true;
  $("#login").hidden = false;
  $("#codigo").value = "";
  $("#codigo").focus();
}
function telaApp() {
  $("#login").hidden = true;
  $("#app").hidden = false;
  // o poll de 4s nasce junto com o APP (não só no load): se a sessão expirou
  // e o usuário logou de novo, o painel volta a atualizar sozinho
  if (!timer) timer = setInterval(async () => { await carregar(); render(); }, 4000);
}

async function submeteLogin() {
  const codigo = $("#codigo").value.replace(/\D/g, "");
  if (codigo.length !== 6) return;
  $("#login-erro").textContent = "verificando…";
  try {
    const r = await fetch("/api/login", { method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ codigo }) });
    const d = await r.json();
    if (d.ok) { telaApp(); await carregar(); render(); }
    else { $("#login-erro").textContent = d.erro || "código inválido ou expirado"; $("#codigo").value = ""; $("#codigo").focus(); }
  } catch { $("#login-erro").textContent = "falha de conexão"; }
}
$("#form-login").addEventListener("submit", async (e) => {
  e.preventDefault();
  await submeteLogin();
});
$("#btn-login").addEventListener("click", () => submeteLogin());
$("#codigo").addEventListener("input", (e) => {
  e.target.value = e.target.value.replace(/\D/g, "").slice(0, 6);
  if (e.target.value.length === 6) submeteLogin();
});

$("#btn-sair") && 0;

// ── dados ─────────────────────────────────────────────────────
async function carregar() {
  let r;
  try { r = await fetch("/api/dados", { cache: "no-store" }); }
  catch (e) { return; }
  if (r.status === 401) { telaLogin(); return; }
  if (!r.ok) return;
  D = await r.json();
  if (!vocabTermo && D.vocabulario) vocabTermo = Object.keys(D.vocabulario)[0] || "";
  if (!vocabLocal && vocabTermo && D.vocabulario[vocabTermo]) {
    const v = D.vocabulario[vocabTermo];
    vocabLocal = { positivo: [...(v.positivo||[])], negativo_forte: [...(v.negativo_forte||[])], negativo_fraco: [...(v.negativo_fraco||[])] };
  }
}

// ── render ────────────────────────────────────────────────────
function segmento(n, max, altura) {
  const total = altura;
  const acesos = max ? Math.max(n ? 1 : 0, Math.round((n / max) * total)) : 0;
  let s = "";
  for (let k = 0; k < total; k++)
    s += `<i class="${k < acesos ? "on" : ""}"></i>`;
  return `<span class="seg-bar">${s}</span>`;
}

function horaBar() {
  const serie = D.serie || [];
  const max = Math.max(1, ...serie.map(x => x.n));
  const altura = 9;
  return serie.map(x => {
    const acesos = x.n ? Math.max(1, Math.round((x.n / max) * altura)) : 0;
    let segs = "";
    for (let k = 0; k < altura; k++)
      segs += `<i class="${k < acesos ? "on" : ""}"></i>`;
    return `<span class="hcol" title="${esc(x.hora)}: ${x.n}"><span class="seg-bar">${segs}</span></span>`;
  }).join("");
}

function viaCfg(v) {
  const map = {
    manual: ["hand2","manual","você"], jev: ["zap","jev","jev"],
    heuristica: ["list","regras","regras"], embeddings: ["spline","vetor","vetor"],
    acesso: ["lock","acesso","acesso"],
  };
  if (v && v.startsWith("ia:")) return ["brain","llm","llm"];
  return map[v] || ["circle","","?"];
}

function vereditoIcone(v) {
  return v === "ALVO" ? "check" : v === "FORA" ? "x" : v === "INCERTO" ? "help" : "circle";
}

function filtrarLeads() {
  const q = busca.trim().toLowerCase();
  const base = (D.leads || []).filter(l => {
    if (filtro && l.veredito !== filtro) return false;
    if (!q) return true;
    return (l.nome + " " + l.handle + " " + (l.cidade || "") + " " + (l.telefone || "")).toLowerCase().includes(q);
  });
  if (!ordem.campo) return base;
  const PESO = { ALVO: 0, FORA: 1, INCERTO: 2, TIMEOUT: 3, INACESSIVEL: 4 };
  const val = l =>
    ordem.campo === "veredito" ? (PESO[l.veredito] ?? 9)
    : ordem.campo === "confianca" ? Number(l.confianca || 0)
    : ordem.campo === "via" ? (l.via || "")
    : ordem.campo === "cidade" ? (l.cidade || "")
    : (l.nome || "").toLowerCase();
  const dir = ordem.dir;
  return [...base].sort((a, b) => {
    const va = val(a), vb = val(b);
    if (typeof va === "number" && typeof vb === "number") return (va - vb) * dir;
    return String(va).localeCompare(String(vb), "pt-BR") * dir;
  });
}

// ── mapa de calor por cidade (Leaflet + OpenStreetMap Grayscale) ──────────────
// Coordenadas geográficas reais das cidades mineradas (Região Serrana / RJ).
// Cidades não mapeadas nesta tabela são ignoradas no mapa visual sem estourar erro,
// mas continuam computadas no total geral e listadas no ranking à direita.
// Singleton e estado reativo do mapa: evita recriar instância Leaflet a cada 4s
let _mapaLeafletSingleton = null;
let _mapaContainerEl = null;
let _mapaMarkersLayer = null;
let _mapaUltimoDadosHash = "";
// Singleton do CARD inteiro (header + lista + mapa) — criado uma única vez e
// reinserido no slot a cada render(), nunca recriado via innerHTML (isso é
// o que causava o "piscar" e o mapa sobrepondo a lista durante o reflow).
let _mapaCalorCardEl = null;

// Mapa NACIONAL navegável (não fixo na Região Serrana/RJ): as coordenadas
// vêm do backend (D.coordenadas_cidades), geocodificadas sob demanda pra
// qualquer cidade — RJ aparece destacado naturalmente por ter mais pontos
// hoje, mas o usuário pode arrastar/zoom até Recife ou qualquer outra.
function sincronizarMapaLeaflet(dadosCidades, coordenadasCidades) {
  const mount = document.getElementById("mapa-osm-mount");
  if (!mount) return;

  // Se o script do Leaflet ainda não carregou do CDN, retenta no próximo tick
  if (typeof L === "undefined") {
    setTimeout(() => sincronizarMapaLeaflet(dadosCidades, coordenadasCidades), 50);
    return;
  }

  // 1. Mantém o elemento DIV container persistente na memória para reaproveitar
  // a mesma instância do Leaflet mesmo após innerHTML do render() resetar a árvore DOM.
  if (!_mapaContainerEl) {
    _mapaContainerEl = document.createElement("div");
    _mapaContainerEl.id = "mapa-leaf-canvas";
    _mapaContainerEl.className = "mapa-leaf-canvas";
  }

  // 2. Acopla o container persistente no slot atual recém-renderizado
  if (!mount.contains(_mapaContainerEl)) {
    mount.replaceChildren(_mapaContainerEl);
  }

  // 3. Inicializa o mapa UMA ÚNICA VEZ (lazy singleton), navegação liberada
  if (!_mapaLeafletSingleton) {
    _mapaLeafletSingleton = L.map(_mapaContainerEl, {
      center: [-14.2, -51.9],  // centro aproximado do Brasil
      zoom: 4,
      zoomControl: true,
      dragging: true,
      scrollWheelZoom: true,
      doubleClickZoom: true,
      boxZoom: true,
      keyboard: true,
      touchZoom: true,
      attributionControl: true,
      minZoom: 3,
      maxZoom: 16,
    });

    // Tiles OSM padrão (sempre gratuito, sem key, mantido pela comunidade
    // OpenStreetMap — CARTO dark foi tentado antes mas embute "API key
    // required" como pixel dentro do próprio tile acima de certo volume
    // sem conta, o que nem aparece como erro HTTP). Filtro CSS (.mapa-tiles
    // invert) escurece pra combinar com o tema do dashboard sem depender de
    // conta paga em nenhum provedor.
    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
      className: "mapa-tiles-escuro",
      maxZoom: 19,
    }).addTo(_mapaLeafletSingleton);

    _mapaMarkersLayer = L.layerGroup().addTo(_mapaLeafletSingleton);
  }

  // Força ajuste de viewport caso o card tenha sido remontado
  _mapaLeafletSingleton.invalidateSize();

  // 4. Reatividade: só limpa e redesenha marcadores se os dados mudaram de fato
  const dadosHash = JSON.stringify({ d: dadosCidades || {}, c: coordenadasCidades || {} });
  if (dadosHash === _mapaUltimoDadosHash) {
    return;
  }
  _mapaUltimoDadosHash = dadosHash;

  _mapaMarkersLayer.clearLayers();

  // PRNG determinístico (LCG) para dispersão estável de pontos por escola
  let seed = 42;
  const rnd = () => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return (seed / 0x7fffffff); };

  const coords = coordenadasCidades || {};
  const entradas = Object.entries(dadosCidades || {});
  const pontosValidos = [];

  entradas.forEach(([cidade, qtd]) => {
    const chave = cidade.trim().toLowerCase();
    const centro = coords[chave];
    if (!centro) return; // cidade ainda sem geocoding resolvido — pula silenciosamente

    const [lat, lng] = centro;
    for (let i = 0; i < qtd; i++) {
      const ang = rnd() * Math.PI * 2;
      const dist = Math.sqrt(rnd()) * 0.038; // desvio aleatório até ~0.038 graus (~4 km)
      const pLat = lat + Math.cos(ang) * dist;
      const pLng = lng + Math.sin(ang) * dist;
      pontosValidos.push([pLat, pLng]);

      // Pastilha retangular (mesma identidade visual do verde do dashboard),
      // não círculo — divIcon com pequeno border-radius em vez de circleMarker.
      L.marker([pLat, pLng], {
        icon: L.divIcon({
          className: "mapa-pastilha",
          html: "",
          iconSize: [7, 10],
          iconAnchor: [3.5, 5],
        }),
        interactive: false,
      }).addTo(_mapaMarkersLayer);
    }
  });

  // Visão NACIONAL por padrão (decisão do Diego): o RJ aparece destacado
  // naturalmente por ter mais pontos de densidade hoje — nunca pula o
  // zoom automático pra região dos leads. O usuário dá zoom manual pra
  // detalhar onde quiser (inclusive cidades novas como Recife).
}

// O card do mapa é um PLACEHOLDER FIXO no innerHTML geral (nunca recriado a
// cada poll de 4s) — só o header e a lista de cidades são atualizados via
// DOM direto em atualizarMapaCalor(), preservando a instância do Leaflet e
// o container do mapa intactos entre renders. Antes, o card inteiro era
// regenerado via innerHTML a cada 4s junto com o resto da página, causando
// o "piscar" visível e o mapa sobrepondo a lista durante o reflow.
function mapaCalorHtml() {
  return `
    <div class="mapa-calor-card">
      <div class="mapa-calor-header" id="mapa-calor-header"></div>
      <div class="mapa-corpo">
        <div class="mapa-osm-wrap" id="mapa-osm-mount"></div>
        <div class="mapa-grid" id="mapa-grid-lista"></div>
      </div>
    </div>
  `;
}

function atualizarMapaCalor() {
  const headerEl = document.getElementById("mapa-calor-header");
  const listaEl = document.getElementById("mapa-grid-lista");
  if (!headerEl || !listaEl) return; // card ainda não montado nesta renderização

  const dadosCidades = D?.por_cidade || {};
  const listadas = D?.por_cidade_listadas || {};
  const entradas = Object.entries(dadosCidades).sort((a, b) => b[1] - a[1]);
  const totalGeral = entradas.reduce((acc, cur) => acc + cur[1], 0);

  // Cidades que TÊM escolas listadas mas NENHUMA aprovada (FORA/INCERTO).
  // Antes elas sumiam do painel inteiro: o usuário via a escola na tabela e
  // a cidade não aparecia na lista de cidades (bug de 08/12/2026).
  const semAprovacao = Object.entries(listadas)
    .filter(([c]) => !dadosCidades[c])
    .sort((a, b) => b[1] - a[1]);

  if (!entradas.length && !semAprovacao.length) {
    headerEl.innerHTML = `
      <h3>${ic("pin")} Densidade por cidade</h3>
      <span class="meta-total">0 escolas mapeadas</span>
    `;
    listaEl.innerHTML = `
      <div class="vazio" style="padding: 18px 0; font-size: 12.5px;">
        Nenhuma escola aprovada (ALVO) categorizada por cidade até o momento.
      </div>
    `;
    return;
  }

  headerEl.innerHTML = `
    <h3>${ic("pin")} Densidade por cidade</h3>
    <span class="meta-total"><b>${fmt(totalGeral)}</b> escolas aprovadas em <b>${entradas.length}</b> municípios${semAprovacao.length ? ` · <b>${fmt(semAprovacao.length)}</b> cidade(s) sem aprovação` : ""}</span>
  `;

  const maxQtd = Math.max(1, entradas[0]?.[1] || 1);
  const SEGS_TOTAL = 14;

  const linhas = entradas.map(([cidade, qtd], idx) => {
    const pct = totalGeral ? Math.round((qtd / totalGeral) * 100) : 0;
    const acesos = Math.max(1, Math.round((qtd / maxQtd) * SEGS_TOTAL));
    const isLider = idx === 0;

    let segs = "";
    for (let k = 0; k < SEGS_TOTAL; k++) {
      const on = k < acesos;
      segs += `<i class="${on ? (isLider ? 'on top' : 'on') : ''}"></i>`;
    }

    return `
      <div class="mapa-item" title="${esc(capitalizarCidade(cidade))}: ${qtd} escola(s) (${pct}%)">
        <span class="rank">#${idx + 1}</span>
        <span class="cidade-nome">${ic("pin")} ${esc(capitalizarCidade(cidade))}</span>
        <span class="eq-bar">${segs}</span>
        <span class="cidade-val">${fmt(qtd)}</span>
        <span class="cidade-pct">${pct}%</span>
      </div>
    `;
  }).join("");

  // bloco muted no fim da lista: as cidades que só têm escolas descartadas
  const blocoSemAprovacao = semAprovacao.length ? `
    <div class="mapa-sem-aprov">
      <div class="mapa-sem-titulo">Cidades com escolas listadas, ainda sem aprovação</div>
      <div class="mapa-sem-lista">
        ${semAprovacao.map(([cidade, qtd]) => `
          <span class="mapa-sem-chip" title="${esc(capitalizarCidade(cidade))}: ${qtd} escola(s) listada(s), nenhuma aprovada">
            ${ic("pin")} ${esc(capitalizarCidade(cidade))} <b>${fmt(qtd)}</b>
          </span>`).join("")}
      </div>
    </div>` : "";

  listaEl.innerHTML = linhas + blocoSemAprovacao;

  sincronizarMapaLeaflet(dadosCidades, D?.coordenadas_cidades);
}

// ── painel de contato (e-mail / instagram / whatsapp) ───────────────────
// Todos os 3 canais são automáticos e resilientes desde 2026-11-26 (decisão
// do Diego): um clique em "Iniciar contato" dispara os canais marcados,
// cada um tentando lead a lead até bater seu teto diário, pulando quem
// falhar e seguindo pro próximo — sem precisar de aprovação manual nem de
// sessão de Claude Code no meio. WhatsApp usava fila de aprovação item a
// item antes dessa data; removida a pedido do Diego.
function painelContatoHtml() {
  const c = D?.contato || {
    rodando: false,
    canal_atual: null,
    pendentes: { email: 0, instagram: 0, whatsapp: 0 },
    enviados_hoje: { email: 0, instagram: 0, whatsapp: 0 },
    tetos: { email: 30, instagram: 15, whatsapp: 5 },
  };

  const pend = c.pendentes || { email: 0, instagram: 0, whatsapp: 0 };
  const env = c.enviados_hoje || { email: 0, instagram: 0, whatsapp: 0 };
  const tetos = c.tetos || { email: 30, instagram: 15, whatsapp: 5 };
  const rodando = !!c.rodando;
  const igConta = c.instagram_conta || {};
  const igContaOk = !(igConta.verificada && igConta.ok === false);
  const semNum = (c.whatsapp_sem_numero && c.whatsapp_sem_numero.ignorados) || 0;

  // Detalhe ao vivo da execução (qual escola, etapa, progresso, último
  // resultado) — escrito por email/ig/whatsapp_direct_sender.py em
  // .fila-contato-execucao.json e lido via D.contato.execucao. Antes só
  // mostrava "Enviando via email…" sem contexto nenhum.
  const exec = c.execucao || {};
  const execAoVivo = rodando && exec.canal === c.canal_atual && exec.rodando;

  const statusRodandoHtml = rodando ? (execAoVivo ? `
    <div class="contato-exec-live">
      <div class="contato-exec-top">
        <span class="dot live"></span>
        <span class="ttl">Enviando via <b>${esc(c.canal_atual)}</b></span>
        <span class="meta">${exec.indice || 0} de ${exec.total || 0}</span>
        <button class="btn" id="btn-contato-parar" style="padding:4px 8px;font-size:11px;margin-left:auto">${ic("stop")} Parar</button>
      </div>
      ${exec.lead ? `
        <div class="contato-exec-agora"><b>${esc(exec.lead.nome || "")}</b>
          <span class="h">${esc(exec.lead.ig || "")}</span></div>
      ` : ""}
      ${exec.etapa ? `<div class="contato-exec-etapa">${esc(exec.etapa)}…</div>` : ""}
      ${exec.ultimo ? `<div class="contato-exec-ultimo">Anterior: ${esc(exec.ultimo.nome)} →
        <b>${esc(exec.ultimo.veredito)}</b></div>` : ""}
    </div>
  ` : `
    <div class="contato-status-live">
      <span class="dot live"></span>
      <span>Enviando via <b>${esc(c.canal_atual || "processando")}</b>…</span>
      <button class="btn" id="btn-contato-parar" style="padding:4px 8px;font-size:11px;margin-left:6px">${ic("stop")} Parar</button>
    </div>
  `) : (c.erro ? `
    <div class="contato-aviso-erro">${ic("help")} ${esc(c.erro)}</div>
  ` : "");

  const canalBox = (chave, icone, rotulo, chk) => {
    // canal do WhatsApp com a sessão fora: marca na hora (não dá pra
    // descobrir o problema só depois de mandar enviar)
    const alertaWpp = (chave === "whatsapp" && !wppOk)
      ? `<span class="canal-alerta" title="${esc(wppSess.dica || "sessão fora do ar")}">${ic("help")} sessão fora do ar</span>`
      : "";
    const alertaIg = (chave === "instagram" && !igContaOk)
      ? `<span class="canal-alerta" title="${esc(igConta.dica || "conta logada não confere")}">${ic("help")} conta não confere</span>`
      : "";
    const chipFixos = (chave === "whatsapp" && semNum)
      ? `<span class="canal-alerta" title="Números fixos BR não têm WhatsApp — ignorados e não retentados">${ic("phone")} ${fmt(semNum)} fixo(s) ignorado(s)</span>`
      : "";
    return `
    <div class="canal-box ${contatoCanaisSel[chave] ? 'ativo' : ''}">
      <div class="canal-info">
        <label class="canal-toggle-label">
          <input type="checkbox" id="${chk}" ${contatoCanaisSel[chave] ? 'checked' : ''} ${rodando ? 'disabled' : ''}/>
          ${ic(icone)} ${rotulo}
        </label>
        <span class="canal-stats">
          <b>${fmt(pend[chave])}</b> pendentes · <b>${fmt(env[chave])}/${fmt(tetos[chave])}</b> hoje
        </span>
        ${alertaWpp}${alertaIg}${chipFixos}
      </div>
      <div class="canal-limite-wrap">
        <label>Teto do dia</label>
        <span class="canal-teto-fixo" title="Sempre envia até completar o teto diário — não é por rodada.">${fmt(tetos[chave])}</span>
      </div>
    </div>`;
  }

  const algumSelecionado = contatoCanaisSel.email || contatoCanaisSel.instagram || contatoCanaisSel.whatsapp;

  // ── sessão do WhatsApp: se estiver fora, tem que ser OBVIO ────────────
  // Pedido do Diego 09/12/2026: "se o wpp tiver com problema isso precisa
  // ficar evidente". Antes o painel só mostrava o contador 0/5 e nada
  // dizia que o canal estava fora do ar.
  const wppSess = c.whatsapp_sessao || {};
  const wppOk = wppSess.ok !== false;
  const wppAvisoHtml = wppOk ? "" : `
    <div class="wpp-aviso">
      <span class="wpp-aviso-ico">${ic("phone")}</span>
      <div class="wpp-aviso-corpo">
        <b>WhatsApp indisponível — nada vai ser enviado por esse canal</b>
        <div class="wpp-aviso-detalhe">status=${esc(wppSess.status || "?")} · ${esc(wppSess.dica || "sessão fora do ar")}</div>
        ${wppSess.qr_url ? `<a class="wpp-aviso-link" href="${esc(wppSess.qr_url)}" target="_blank" rel="noopener">Reconectar escaneando o QR ↗</a>` : ""}
      </div>
    </div>`;

  // ── conta Instagram: logada ≠ configurada tem que ser OBVIO ───────────
  const igContaAvisoHtml = igContaOk ? "" : `
    <div class="wpp-aviso">
      <span class="wpp-aviso-ico">${ic("ig")}</span>
      <div class="wpp-aviso-corpo">
        <b>Instagram — a conta logada no Chrome não confere — nada será enviado por DM</b>
        <div class="wpp-aviso-detalhe">esperada: @${esc(igConta.esperada || "?")} · status=${esc(igConta.status || "?")} · ${esc(igConta.dica || "")}</div>
      </div>
    </div>`;

  const igContaConfigHtml = `
    <div class="contato-config">
      <label class="canal-toggle-label" for="ig-conta-input">${ic("ig")} Conta Instagram esperada</label>
      <input id="ig-conta-input" value="${esc(igConta.esperada || "")}" placeholder="ex: devsyncoficial" autocomplete="off"/>
      <button class="btn" id="btn-ig-conta-salvar">Salvar</button>
      <span class="h" title="Última conferência da conta logada no Chrome">${igConta.verificada
        ? (igConta.ok ? "✓ confere" : "✗ não confere") + (igConta.em ? " (" + esc(String(igConta.em).slice(11, 16)) + ")" : "")
        : "não conferida ainda"}</span>
    </div>`;

  // ── progresso do contato (pedido do Diego 08/12/2026) ──────────────────
  // "quantos já entramos em contato por qualquer canal" e "quantos ainda
  // faltam pra entrar em contato pela primeira vez".
  const prog = c.progresso || {};
  const pcCanal = prog.por_canal || {};
  const progressoHtml = `
    <div class="contato-progresso">
      <div class="contato-progresso-stats">
        <div class="cp-stat" title="Leads que já receberam contato (e-mail, Instagram ou WhatsApp)">
          <b>${fmt(prog.ja_contatados || 0)}</b><span>já contatados</span>
        </div>
        <div class="cp-stat destaque" title="Leads com canal de contato que ainda NUNCA foram contatados">
          <b>${fmt(prog.falta_primeiro_contato || 0)}</b><span>falta 1º contato</span>
        </div>
        <div class="cp-stat" title="Leads que têm pelo menos um canal de contato cadastrado">
          <b>${fmt(prog.total_com_canal || 0)}</b><span>com canal</span>
        </div>
      </div>
      <div class="contato-progresso-canais">
        <span title="Leads com WhatsApp cadastrado">${ic("phone")} WhatsApp <b>${fmt(pcCanal.whatsapp || 0)}</b></span>
        <span title="Leads com e-mail cadastrado">${ic("mail")} E-mail <b>${fmt(pcCanal.email || 0)}</b></span>
        <span title="Leads com Instagram cadastrado">${ic("ig")} Instagram <b>${fmt(pcCanal.instagram || 0)}</b></span>
      </div>
    </div>`;

  // ── contador de ENVIOS: feitos × restantes ───────────────────────────────
  // O contador de contatos (acima) responde "quantos leads já foram
  // contatados"; este responde "quantos ENVIOs já saíram e quantos ainda
  // têm que sair" — o que a fila realmente tem pela frente, por canal.
  const envC = c.envios || {};
  const feitosPorCanal = envC.feitos_por_canal || {};
  const restantePorCanal = envC.restante_por_canal || {};
  const rotuloCanal = (k) => (k === "email" ? "E-mail" : k === "instagram" ? "Instagram" : "WhatsApp");
  const enviosHoje = c.enviados_hoje || {};
  const enviosHtml = `
    <div class="contato-envios">
      <div class="contato-envios-topo">
        <h4>${ic("zap")} Envios</h4>
        <span class="contato-envios-total">
          <span class="ce-nums"><b>${fmt(envC.feitos_total || 0)}</b><span class="rot">feitos</span></span>
          <span class="ce-nums"><b class="ce-restam">${fmt(envC.envios_restantes || 0)}</b><span class="rot">restantes</span></span>
        </span>
      </div>
      <div class="contato-envios-canais">
        ${[["email", "E-mail", "mail"], ["instagram", "Instagram", "ig"], ["whatsapp", "WhatsApp", "phone"]].map(([k, rot, ico]) => `
          <div class="ce-canal">
            <span class="ce-nome">${ic(ico)} ${rot}</span>
            <span class="ce-nums"><b>${fmt(feitosPorCanal[k] || 0)}</b><span class="rot">feitos</span></span>
            <span class="ce-bar"><i style="width:${Math.min(100, Math.round(100 * (feitosPorCanal[k] || 0) / Math.max(1, (feitosPorCanal[k] || 0) + (restantePorCanal[k] || 0))))}%"></i></span>
            <span class="ce-nums"><b class="ce-restam">${fmt(restantePorCanal[k] || 0)}</b><span class="rot">restantes</span></span>
          </div>`).join("")}
      </div>
      <div class="contato-envios-hoje">
        Hoje: ${["email", "instagram", "whatsapp"].map(k => `${rotuloCanal(k)} <b>${fmt(enviosHoje[k] || 0)}</b>`).join(" · ")}
        <span class="hint">(de ${["email", "instagram", "whatsapp"].map(k => `<b>${fmt(tetos[k] || 0)}</b>`).join(" · ")} de teto)</span>
      </div>
    </div>`;

  // Situação de cada canal na última rodada: ok / bloqueado / com erro.
  // Bug de 08/12/2026: canal que rodou sem contatar ninguém entrava como
  // "concluído" e a falha ficava invisível.
  const canaisStatusHtml = (() => {
    const ok = c.canais_concluidos || [];
    const bloq = c.canais_bloqueados || {};
    const err = c.canais_com_erro || {};
    const partes = [];
    if (ok.length) {
      partes.push(`<span class="cs-chip ok" title="Rodaram sem erro">${ic("check")} ${esc(ok.join(", "))}</span>`);
    }
    for (const [canal, motivo] of Object.entries(bloq)) {
      partes.push(`<span class="cs-chip bloq" title="${esc(motivo)}">${ic("help")} ${esc(canal)}: ${esc(String(motivo).slice(0, 90))}</span>`);
    }
    for (const [canal, motivo] of Object.entries(err)) {
      partes.push(`<span class="cs-chip err" title="${esc(motivo)}">${ic("x")} ${esc(canal)}: ${esc(String(motivo).slice(0, 90))}</span>`);
    }
    return partes.length ? `<div class="contato-canais-status">${partes.join("")}</div>` : "";
  })();

  return `
    <div class="contato-painel">
      <div class="contato-topo">
        <h3>${ic("zap")} Iniciar contato</h3>
        ${statusRodandoHtml}
      </div>

      ${wppAvisoHtml}
      ${igContaAvisoHtml}
      ${igContaConfigHtml}
      ${progressoHtml}
      ${enviosHtml}
      ${canaisStatusHtml}

      <div class="canais-grid canais-grid-3">
        ${canalBox("email", "mail", "E-mail", "chk-contato-email")}
        ${canalBox("instagram", "ig", "Instagram DM", "chk-contato-ig")}
        ${canalBox("whatsapp", "phone", "WhatsApp", "chk-contato-wa")}
      </div>

      <div class="contato-acoes-bar">
        <button class="btn pri" id="btn-contato-iniciar" ${rodando || !algumSelecionado ? 'disabled' : ''}>
          ${ic("play")} Iniciar contato
        </button>
      </div>

      ${funilHtml()}
    </div>
  `;
}

// ── painel do funil de vendas (leitura de respostas) ───────────────────────
function funilHtml() {
  const f = D?.funil || {};
  const etapas = f.etapas || {};
  const ex = f.execucao || {};
  const ult = f.ultima || {};

  const ETAPAS = [
    ["RESPONDEU", "respondeu"],
    ["EM_CONVERSA", "em conversa"],
    ["CONTATO_INDICADO", "contato indicado"],
    ["REUNIAO_SOLICITADA", "reunião pedida"],
    ["GANHO", "ganho"],
  ];
  const chips = ETAPAS.map(([k, r]) => {
    const n = etapas[k] || 0;
    return `<span class="funil-chip ${n ? "on" : ""}"><b>${fmt(n)}</b> ${esc(r)}</span>`;
  }).join("");

  const statusEx = ex.rodando
    ? `<div class="funil-status live">Lendo respostas… ${ex.fase ? esc(ex.fase) : ""}</div>`
    : (ex.erro ? `<div class="funil-status erro">${ic("help")} ${esc(ex.erro)}</div>`
    : (ex.resumo ? `<div class="funil-status">Última leitura: ${fmt(ex.resumo.processadas || 0)} resposta(s),
        ${fmt(ex.resumo.avancaram || 0)} avançaram, ${fmt(ex.resumo.novos_contatos || 0)} novo(s) contato(s)</div>` : ""));

  const ultTxt = ult.texto ? `<div class="funil-ultima">
      <b>${esc(ult.canal || "")}</b> · ${esc((ult.classificacao && ult.classificacao.resumo) || ult.texto || "").slice(0, 160)}
      <span class="h">${esc(ult.em || "")}</span></div>` : "";

  const aviso = f.modulo_disponivel === false
    ? `<div class="funil-status erro">${ic("help")} módulo do funil ainda não instalado</div>` : "";

  // Fila de aprovação: no shadow mode o agente BANT NADA envia sozinho —
  // cada resposta sugerida aparece aqui, com o texto integral, e só sai
  // depois da aprovação individual do Diego.
  const aprov = f.aprovacoes || [];
  const aprovHtml = aprov.length ? `
    <div class="funil-aprov">
      <div class="funil-status">${ic("help")} ${aprov.length} resposta(s) sugerida(s) aguardando sua aprovação — nada foi enviado</div>
      ${aprov.map((a, i) => `
        <div class="aprov-item" data-cid="${esc(a.company_id || "")}">
          <div class="aprov-topo">
            <b>${esc(a.nome_escola || a.company_id || "")}</b>
            <span class="h">${esc(a.contexto?.canal || "")} · ${esc(a.em || "")}</span>
          </div>
          <div class="aprov-motivo">${esc(a.motivo || "")}</div>
          ${a.resposta_sugerida
            ? `<pre class="aprov-texto">${esc(a.resposta_sugerida)}</pre>`
            : `<div class="aprov-texto aprov-texto-vazio">${ic("help")} O agente não gerou resposta — provavelmente a pergunta da escola saiu do que o KB cobre, ou a mensagem era automática. Escreva o texto manualmente em "Editar e enviar", ou descarte.</div>`}
          ${a.bant ? `<div class="aprov-bant">BANT — autoridade: ${esc(a.bant.authority || "?")} · necessidade: ${esc(a.bant.need || "?")} · orçamento: ${esc(a.bant.budget || "?")} · prazo: ${esc(a.bant.timeline || "?")}</div>` : ""}
          <div class="aprov-acoes">
            <button class="btn" data-aprovar="${esc(a.company_id || "")}" ${a.resposta_sugerida ? "" : "disabled"}>${ic("check")} Aprovar e enviar</button>
            <button class="btn" data-editar="${esc(a.company_id || "")}">${ic("edit")} Editar e enviar</button>
            <button class="btn" data-recusar="${esc(a.company_id || "")}">${ic("x")} Descartar</button>
          </div>
        </div>`).join("")}
    </div>` : "";

  return `
    <div class="funil-box">
      <div class="funil-topo">
        <h4>${ic("spline")} Funil de vendas</h4>
        <button class="btn" id="btn-funil-ler" ${(ex.rodando || f.modulo_disponivel === false) ? 'disabled' : ''}>
          ${ic("refresh")} Ler respostas agora
        </button>
      </div>
      <div class="funil-chips">${chips}</div>
      ${statusEx}
      ${ultTxt}
      ${aprovHtml}
      ${aviso}
    </div>
  `;
}

// ── foco/cursor sobrevive ao re-render ─────────────────────────
// O render() reescreve #app.innerHTML INTEIRO a cada poll de 4s. Isso
// destrói o input em foco: o foco cai no <body> e o cursor (caret) volta
// pro fim — o usuário digita "Teresópolis" e o texto embaralha/ some no
// meio da digitação. Snapshot do id+seleção antes do swap e restore no
// nó recriado logo depois resolve (vale para todos os inputs da tela).
function focoAtual() {
  const a = document.activeElement;
  if (!a || a === document.body) return null;
  const tag = (a.tagName || "").toUpperCase();
  if (tag !== "INPUT" && tag !== "TEXTAREA") return null;
  if (!a.closest("#app")) return null;      // fora do container re-renderizado
  const id = a.id || "";
  const dataAdd = a.dataset ? (a.dataset.add || "") : "";
  if (!id && !dataAdd) return null;
  let ini = null, fim = null;
  try { ini = a.selectionStart; fim = a.selectionEnd; } catch {}
  return { id, dataAdd, ini, fim };
}

function restauraFoco(f) {
  if (!f) return;
  const el = f.id ? document.getElementById(f.id)
                   : $(`.vocab-add input[data-add="${f.dataAdd}"]`);
  if (!el) return;
  try { el.focus({ preventScroll: true }); } catch { try { el.focus(); } catch {} }
  if (f.ini !== null && f.fim !== null) {
    try { el.setSelectionRange(f.ini, f.fim); } catch {}
  }
}

// ── scroll sobrevive ao re-render ─────────────────────────────
// Bug de 08/12/2026: "ao pesquisar o nome da cidade a página fica movendo".
// O render() reescreve #app.innerHTML INTEIRO a cada poll de 4s e o card do
// mapa — que fica ACIMA dos campos de entrada — é destruído junto e só
// reinserido alguns ms depois (replaceChildren). Nesse intervalo a altura
// do documento acima do input em foco muda pelo tamanho do card; o
// scroll anchoring do Chrome compensa e joga a viewport pra baixo por essa
// altura exata (medido: 2184px a cada 4s) — o campo que o usuário está
// digitando sai da tela. Snapshot do scrollY antes do swap + restore depois
// resolve (vale pra qualquer scroll da página).
function restauraScroll(y) {
  if (y === null || y === undefined) return;
  const aplica = () => {
    if (Math.abs(window.scrollY - y) > 1) window.scrollTo(0, y);
  };
  aplica();
  // o ajuste do scroll anchoring acontece no layout seguinte (assíncrono):
  // refaz no próximo frame pra não deixar o salto pra trás
  requestAnimationFrame(aplica);
}

function render() {
  if (!D) return;
  // snapshot do SCROLL antes do swap do DOM (ver restauraScroll): o card do
  // mapa é destruído junto com o #app e reinserido alguns ms depois, o que
  // muda a altura do documento acima do campo em foco e faz o scroll
  // anchoring do Chrome pular a viewport. Fica FORA do try porque é usado
  // depois do catch (escopo de bloco do try não vazaria pra lá).
  const scrollAntes = window.scrollY;
  try {
  const p = D.placar || {};
  const tot = D.total || 1;
  const estado = D.estado || {};
  const aoVivo = estado.rodando && estado.fase === "processando";

  // ── execução ao vivo ─────────────────────────────────────────
  let exec = "";
  if (aoVivo) {
    const pct = estado.total ? Math.round(100 * (estado.indice - 1) / estado.total) : 0;
    const segs = Array.from({ length: 60 }, (_, k) =>
      `<i class="${k < Math.round(pct / 100 * 60) ? "on" : ""}"></i>`).join("");
    exec = `
      <div class="exec on">
        <div class="top"><span class="dot live"></span>
          <span class="ttl">Coletando agora</span>
          <span class="meta">${estado.indice} de ${estado.total} · ${pct}%</span></div>
        <div class="agora"><b>${esc(estado.lead?.nome || "")}</b>
          <span class="h">@${esc(estado.lead?.ig || "")}</span></div>
        <div class="etapa">${esc(estado.etapa || "")}…</div>
        <div class="prog">${segs}</div>
        ${estado.ultimo ? `<div class="ultimo">Anterior: ${esc(estado.ultimo.nome)} →
          <b>${esc(estado.ultimo.veredito)}</b> ${Math.round((estado.ultimo.confianca || 0) * 100)}
          <span style="opacity:.65">via ${esc(estado.ultimo.via || "")}</span></div>` : ""}
      </div>`;
  } else {
    const fase = estado.fase === "concluido" ? "Última execução concluída"
               : estado.fase === "interrompido" ? "Execução interrompida" : "Parado";
    exec = `<div class="exec"><div class="top"><span class="dot"></span>
      <span class="ttl">${fase}</span><span class="meta">${estado.duracao_min ? estado.duracao_min + " min" : ""}</span></div>
      ${estado.atualizado_em ? `<div class="ultimo">Atualizado em ${esc(String(estado.atualizado_em).replace("T"," "))}</div>` : ""}</div>`;
  }

  // ── KPIs ─────────────────────────────────────────────────────
  const itens = [
    ["ALVO", "Aprovados", "var(--verde)"], ["FORA", "Descartados", "var(--vermelho)"],
    ["INCERTO", "Revisar", "var(--ambar)"], ["TIMEOUT", "Timeout", ""],
    ["INACESSIVEL", "Inacessível", ""],
  ];
  const kpis = itens.map(([k, lbl, cor]) => {
    const n = p[k] || 0, pct = Math.round(100 * n / tot);
    const segs = Array.from({ length: 12 }, (_, i) =>
      `<i class="${i < Math.round(pct / 100 * 12) ? "on" : ""}"></i>`).join("");
    return `<div class="kpi ${n === 0 ? "zero" : ""}" style="color:${cor || "#fafafa"}">
      <div class="tl">${lbl}</div>
      <div class="nr"><span class="n">${fmt(n)}</span><span class="pc">${pct}%</span></div>
      <div class="seg-bar h">${segs}</div></div>`;
  }).join("");

  // ── avisos ───────────────────────────────────────────────────
  const avisos = [];
  if ((D.retentar || []).length)
    avisos.push(`<b>${D.retentar.length} lead(s)</b> precisam de nova tentativa.`);
  if (D.cache?.vazios)
    avisos.push(`<b>${D.cache.vazios} perfil(is)</b> com leitura vazia — reprocessar sem cache.`);
  const aviso = avisos.length ? `<div class="aviso">${avisos.join("<br>")}</div>` : "";

  // ── controle ─────────────────────────────────────────────────
  const ve = D.varreduras || [];
  const controle = `
    <div class="controles">
      <div class="campo"><label>Termo</label>
        <input id="c-alvo" value="${esc(formAlvo)}" placeholder="escola"/></div>
      <div class="campo flex1"><label>Cidades <span>(vírgula)</span></label>
        <input id="c-cidades" value="${esc(formCidades)}" placeholder="Teresópolis, Petrópolis"/></div>
      <div class="campo"><label>Limite</label>
        <input id="c-limite" value="${esc(formLimite)}" placeholder="todos" inputmode="numeric"/></div>
      <button class="btn pri" id="btn-iniciar">${ic("play")} Iniciar</button>
    </div>
    ${ve.length ? `<div class="varreduras">${ve.map(vx => `
      <div class="v"><span class="dot live"></span>
        <b>${esc(vx.alvo)}</b><span class="em">em ${esc(vx.cidade)}</span>
        <span class="pid">pid ${vx.pid}</span>
        <button class="btn" data-parar="${esc(vx.chave)}">${ic("stop")} Parar</button>
      </div>`).join("")}</div>` : ""}`;

  // ── gráficos ─────────────────────────────────────────────────
  const serie = D.serie || [];
  const max = Math.max(1, ...serie.map(x => x.n));
  const via = D.por_via || {};
  const maxVia = Math.max(1, ...Object.values(via));
  const viaHtml = Object.entries(via).sort((a,b)=>b[1]-a[1]).map(([v,n]) => `
    <div class="row-via"><span class="nm">${esc(v)}</span>${segmento(n, maxVia, 12)}<span class="val">${n}</span></div>`).join("");
  const faixas = D.faixas_confianca || {};
  const maxF = Math.max(1, ...Object.values(faixas));
  const faixaHtml = Object.entries(faixas).map(([k, n]) => `
    <div class="row-via"><span class="nm">${esc(k)}</span>${segmento(n, maxF, 12)}<span class="val">${n}</span></div>`).join("");
  const grafico = `
    <div class="secoes">
      <div class="grafico"><h3>Ritmo por hora</h3>
        <div class="hcols">${horaBar()}</div>
        <div class="hrot">${serie.filter((_,i)=>i%3===0).map(x=>`<span>${esc(x.hora)}</span>`).join("")}</div>
      </div>
      <div class="grafico"><h3>Como cada lead foi decidido</h3>${viaHtml}</div>
      <div class="grafico"><h3>Faixa de confiança</h3>${faixaHtml}</div>
    </div>`;

  // ── vocabulário ──────────────────────────────────────────────
  const vocab = D.vocabulario || {};
  const termos = Object.keys(vocab);
  if (!vocabTermo || !vocab[vocabTermo]) vocabTermo = termos[0] || "";
  const v = vocab[vocabTermo] || {};
  const vocabHtml = termos.length ? (() => {
    const loc = vocabLocal = vocabLocal || {
      positivo: [...(v.positivo || [])], negativo_forte: [...(v.negativo_forte || [])],
      negativo_fraco: [...(v.negativo_fraco || [])],
    };
    const lista = (key, titulo) => `
      <div><h4>${titulo} <span class="n">${(loc[key] || []).length}</span></h4>
        <div class="vocab-termos">${(loc[key] || []).map(t => `
          <span class="termo">${esc(t)}<button data-rm="${esc(t)}" data-lista="${key}" title="remover">${ic("x")}</button></span>`).join("")}</div>
        <div class="vocab-add"><input data-add="${key}" placeholder="adicionar termo…"/>
          <button class="btn" data-add-btn="${key}">${ic("plus")}</button></div></div>`;
    return `
    <div class="controles" style="margin-bottom:13px">
      <div class="campo"><label>Vocabulário</label>
        <select id="v-termo">${termos.map(t => `<option value="${esc(t)}" ${t === vocabTermo ? "selected" : ""}>${esc(t)}</option>`).join("")}</select></div>
      <span class="gen">gerado por ${esc(v.gerado_por || "?")}${v.editado_por === "manual" ? " · editado à mão" : ""}</span>
      <div class="ml-auto" style="display:flex;gap:8px">
        <button class="btn" id="v-desfazer">${ic("reset")} Desfazer</button>
        <button class="btn pri" id="v-salvar">${ic("save")} Salvar</button>
      </div>
    </div>
    <div class="grafico vocab-box">
      <div class="vocab-listas">
        ${lista("positivo","Indica que É o alvo")}
        ${lista("negativo_forte","Indica que NÃO é (forte)")}
        ${lista("negativo_fraco","Ambíguo")}
      </div>
    </div>`;
  })() : "";

  // ── tabela ───────────────────────────────────────────────────
  const rows = filtrarLeads();
  const th = (campo, lbl, largura, cls) => {
    const on = ordem.campo === campo;
    const icone = on ? (ordem.dir === 1 ? ic("up") : ic("down")) : ic("sort");
    return `<th class="${cls || ""} ${on ? "sorted" : ""}" style="${largura ? `width:${largura};` : ""}" onclick="ordenaPor('${campo}')">${lbl}${icone}</th>`;
  };
  const chips = [["","Todos",tot]].concat([
    ["ALVO","Aprovados",p.ALVO || 0],["FORA","Descartados",p.FORA || 0],["INCERTO","Revisar",p.INCERTO || 0]]);
  const tabela = `
    <div class="legenda">
      <span><i style="background:#34d399;border-radius:50%"></i> dentro</span>
      <span><i style="background:#fb7185;border-radius:2px"></i> fora</span>
      <span><i style="background:#fbbf24;border-radius:2px;transform:rotate(45deg)"></i> revisar</span>
    </div>
    <table class="leads"><thead><tr>
      ${th("veredito","Veredito","92px")}
      ${th("lead","Lead","","")}
      ${th("confianca","Confiança","110px","")}
      ${th("via","Via","92px","")}
      <th>Motivo</th>
      <th class="txt-r" style="width:92px">Decidir</th>
    </tr></thead><tbody id="tbody">
    ${rows.length ? rows.map(linha).join("") : `<tr><td colspan="6" class="vazio">${busca ? "Nenhum lead com \"" + esc(busca) + "\"" : "Nenhum lead neste filtro"}</td></tr>`}
    </tbody></table>`;

  // ── montagem ─────────────────────────────────────────────────
  // snapshot do foco/cursor ANTES do swap: o innerHTML abaixo destrói o
  // input em foco (cursor volta pro fim e as teclas digitadas se perdem).
  const foco = focoAtual();
  $("#app").innerHTML = `
    <header>
      <div class="brand">
        <svg viewBox="0 0 32 32" fill="#fafafa"><rect x="3" y="3" width="6" height="6" rx="1.2"/><rect x="3" y="13" width="6" height="6" rx="1.2"/><rect x="3" y="23" width="6" height="6" rx="1.2"/><rect x="13" y="23" width="6" height="6" rx="1.2"/><rect x="23" y="23" width="6" height="6" rx="1.2"/><g opacity="0.2"><rect x="13" y="3" width="6" height="6" rx="1.2"/><rect x="23" y="3" width="6" height="6" rx="1.2"/><rect x="13" y="13" width="6" height="6" rx="1.2"/><rect x="23" y="13" width="6" height="6" rx="1.2"/></g></svg>
        <div><h1>Leadify</h1><p class="sub">${fmt(D.total)} leads processados${D.iniciado_em ? " · desde " + esc(String(D.iniciado_em).replace("T"," ")) : ""}</p></div>
      </div>
      <div style="display:flex;gap:8px">
        <button class="btn" id="btn-refresh">${ic("refresh")} Atualizar</button>
        <button class="btn" id="btn-sair">Sair</button>
      </div>
    </header>
    ${exec}
    <div class="kpis">${kpis}</div>
    <div id="mapa-calor-slot"></div>
    ${aviso}
    ${controle}
    ${painelContatoHtml()}
    ${grafico}
    ${vocabHtml}
    <div class="controles" style="margin-top:18px">
      <div class="campo flex1"><input id="busca" placeholder="buscar nome, @handle, cidade ou telefone…" value="${esc(busca)}"/></div>
      <div class="chips">${chips.map(([k,l,n]) => `<button class="btn ${k === filtro ? "pri" : ""}" data-chip="${k}">${l} <span class="cn">${fmt(n)}</span></button>`).join("")}</div>
    </div>
    ${tabela}
    <p class="rodape">Atualiza a cada 4s · ${fmt(rows.length)} exibido(s)</p>
  `;
  restauraFoco(foco);

  } catch (e) {
    const el = document.getElementById("app");
    if (el) el.innerHTML = "<pre style='color:#fb7185;background:#200;padding:14px;white-space:pre-wrap;font-size:11px'>" + (e.stack || e.message || String(e)).slice(0, 450) + "</pre>";
    return;
  }
  // O card do mapa é criado UMA ÚNICA VEZ (singleton no DOM) e reinserido
  // no slot vazio recriado pelo innerHTML — nunca é destruído/recriado,
  // preservando a instância do Leaflet e evitando o "piscar"/reflow visível
  // que acontecia quando o card inteiro era regenerado a cada poll de 4s.
  const slotMapa = document.getElementById("mapa-calor-slot");
  if (slotMapa) {
    if (!_mapaCalorCardEl) {
      _mapaCalorCardEl = document.createElement("div");
      _mapaCalorCardEl.innerHTML = mapaCalorHtml();
      _mapaCalorCardEl = _mapaCalorCardEl.firstElementChild;
    }
    if (!slotMapa.contains(_mapaCalorCardEl)) {
      slotMapa.replaceChildren(_mapaCalorCardEl);
    }
    atualizarMapaCalor();
  }
  // devolve a viewport ao ponto de antes do swap (senão o scroll anchoring
  // do Chrome joga a tela pra baixo pelo tamanho do card do mapa)
  restauraScroll(scrollAntes);

  // ── eventos ──────────────────────────────────────────────────
  $$("button[data-chip]").forEach(b => b.addEventListener("click", () => { filtro = b.dataset.chip; vocabLocal = null; render(); }));
  $("#btn-refresh")?.addEventListener("click", () => carregar().then(render));
  $("#btn-sair")?.addEventListener("click", async () => { await fetch("/api/logout", { method: "POST" }); telaLogin(); });
  $("#btn-iniciar")?.addEventListener("click", iniciar);
  $("#c-cidades")?.addEventListener("keydown", e => { if (e.key === "Enter") iniciar(); });
  $("#c-alvo")?.addEventListener("input", e => { formAlvo = e.target.value; });
  $("#c-cidades")?.addEventListener("input", e => { formCidades = e.target.value; });
  $("#c-limite")?.addEventListener("input", e => { formLimite = e.target.value; });
  $("#busca")?.addEventListener("input", e => { busca = e.target.value; renderTabela(); });
  $$("button[data-parar]").forEach(b => b.addEventListener("click", async () => {
    b.disabled = true;
    await fetch("/api/varredura", { method: "POST",
      headers: {"Content-Type":"application/json"},
      body: JSON.stringify({ acao: "parar", chave: b.dataset.parar }) });
    carregar().then(render);
  }));

  // ── painel de contato (e-mail / instagram / whatsapp) ──────────────────
  // Todos os 3 canais são automáticos e resilientes (ver painelContatoHtml):
  // um clique dispara os marcados até bater o teto diário de cada um.
  $("#chk-contato-email")?.addEventListener("change", e => { contatoCanaisSel.email = e.target.checked; render(); });
  $("#chk-contato-ig")?.addEventListener("change", e => { contatoCanaisSel.instagram = e.target.checked; render(); });
  $("#chk-contato-wa")?.addEventListener("change", e => { contatoCanaisSel.whatsapp = e.target.checked; render(); });

  $("#btn-contato-iniciar")?.addEventListener("click", async () => {
    // O "limite" enviado ao backend é sempre o TETO DIÁRIO CHEIO (não
    // "quanto falta enviar hoje"): o backend (pode_enviar) já compara
    // enviados-hoje contra esse teto e para sozinho quando bate. Isso evita
    // o usuário ter que subtrair manualmente as vagas restantes — passar
    // o teto cheio sempre significa "envia até completar o dia".
    const tetos = (D.contato && D.contato.tetos) || { email: 30, instagram: 15, whatsapp: 5 };
    const canais = [];
    const limites = {};
    if (contatoCanaisSel.email) {
      canais.push("email");
      limites.email = tetos.email || 30;
    }
    if (contatoCanaisSel.instagram) {
      canais.push("instagram");
      limites.instagram = tetos.instagram || 15;
    }
    if (contatoCanaisSel.whatsapp) {
      canais.push("whatsapp");
      limites.whatsapp = tetos.whatsapp || 5;
    }
    if (!canais.length) return;

    // ── WhatsApp fora do ar: não pode passar batido ──────────────────────
    // Pedido do Diego 09/12/2026: "se o wpp tiver com problema isso precisa
    // ficar evidente ... se eu mandar enviar pelo wpp". Se o WhatsApp está
    // marcado e a sessão está caída, o usuário tem que VER isso na hora de
    // mandar enviar — não descobrir depois que nada saiu.
    if (contatoCanaisSel.whatsapp) {
      const s = (D.contato && D.contato.whatsapp_sessao) || {};
      if (s.ok === false) {
        const detalhe = `status: ${s.status || "?"}\n${s.dica || ""}`
          + (s.qr_url ? `\nReconecte escaneando o QR: ${s.qr_url}` : "");
        const soWhatsapp = !contatoCanaisSel.email && !contatoCanaisSel.instagram;
        if (soWhatsapp) {
          alert("WhatsApp indisponível — nada seria enviado.\n\n" + detalhe);
          return;
        }
        if (!confirm("WhatsApp indisponível — nada será enviado por esse canal.\n\n"
          + detalhe + "\n\nOs outros canais continuam normalmente.\n\nEnviar mesmo assim?")) {
          return;
        }
      }
    }

    // Conta Instagram logada não confere com a configurada: bloqueia DM
    if (contatoCanaisSel.instagram) {
      const ic = (D.contato && D.contato.instagram_conta) || {};
      if (ic.verificada && ic.ok === false) {
        const detalhe = `esperada: @${ic.esperada || "?"}\n${ic.dica || ""}`;
        const soIg = !contatoCanaisSel.email && !contatoCanaisSel.whatsapp;
        if (soIg) {
          alert("Conta Instagram não confere — nada seria enviado.\n\n" + detalhe);
          return;
        }
        if (!confirm("Conta Instagram não confere — nada será enviado por DM.\n\n"
          + detalhe + "\n\nOs outros canais continuam normalmente.\n\nEnviar mesmo assim?")) {
          return;
        }
      }
    }

    $("#btn-contato-iniciar")?.setAttribute("disabled", "");
    try {
      await fetch("/api/contato", { method: "POST",
        headers: {"Content-Type":"application/json"},
        body: JSON.stringify({ acao: "iniciar", canais, limites }) });
    } finally { await carregar(); render(); }
  });

  $("#btn-ig-conta-salvar")?.addEventListener("click", async () => {
    const inp = $("#ig-conta-input");
    const conta = (inp?.value || "").trim();
    if (!conta) return;
    try {
      const r = await fetch("/api/config", { method: "POST",
        headers: {"Content-Type":"application/json"},
        body: JSON.stringify({ instagram_conta: conta }) });
      const j = await r.json().catch(() => ({}));
      if (!j.ok && j.erro) alert(j.erro);
    } finally { await carregar(); render(); }
  });

  $("#btn-contato-parar")?.addEventListener("click", async () => {
    $("#btn-contato-parar")?.setAttribute("disabled", "");
    try {
      await fetch("/api/contato", { method: "POST",
        headers: {"Content-Type":"application/json"},
        body: JSON.stringify({ acao: "parar" }) });
    } finally { await carregar(); render(); }
  });

  // ── funil de vendas: ler respostas e avançar o lead ──────────────────────
  $("#btn-funil-ler")?.addEventListener("click", async () => {
    $("#btn-funil-ler")?.setAttribute("disabled", "");
    try {
      const r = await fetch("/api/funil", { method: "POST",
        headers: {"Content-Type":"application/json"},
        body: JSON.stringify({ acao: "rodar" }) });
      const j = await r.json().catch(() => ({}));
      if (!j.ok && j.erro) alert(j.erro);
    } finally { await carregar(); render(); }
  });

  // ── aprovação das respostas sugeridas pelo agente BANT ──────────────────
  // Shadow mode: nada saiu sozinho. Aprovar é por item.
  $$("button[data-aprovar]").forEach(b => b.addEventListener("click", async () => {
    b.disabled = true;
    const r = await fetch("/api/funil/aprovar", { method: "POST",
      headers: {"Content-Type":"application/json"},
      body: JSON.stringify({ company_id: b.dataset.aprovar, texto_final: null }) });
    const j = await r.json().catch(() => ({}));
    if (!j.ok && j.erro) alert(j.erro);
    await carregar(); render();
  }));
  $$("button[data-editar]").forEach(b => b.addEventListener("click", async () => {
    const item = b.closest(".aprov-item");
    const texto = prompt("Texto a enviar (deixe vazio para usar o sugerido):",
      item?.querySelector(".aprov-texto")?.textContent || "");
    if (texto === null) return;
    b.disabled = true;
    const r = await fetch("/api/funil/aprovar", { method: "POST",
      headers: {"Content-Type":"application/json"},
      body: JSON.stringify({ company_id: b.dataset.editar, texto_final: texto }) });
    const j = await r.json().catch(() => ({}));
    if (!j.ok && j.erro) alert(j.erro);
    await carregar(); render();
  }));
  $$("button[data-recusar]").forEach(b => b.addEventListener("click", async () => {
    if (!confirm("Descartar essa resposta sugerida? Nada será enviado.")) return;
    b.disabled = true;
    await fetch("/api/funil/aprovar", { method: "POST",
      headers: {"Content-Type":"application/json"},
      body: JSON.stringify({ company_id: b.dataset.recusar, recusar: true }) });
    await carregar(); render();
  }));

  $$("button[data-decidir]").forEach(b => b.addEventListener("click", async () => {
    b.disabled = true;
    await fetch("/api/override", { method: "POST",
      headers: {"Content-Type":"application/json"},
      body: JSON.stringify({ handle: b.dataset.h, veredito: b.dataset.decidir }) });
    carregar().then(render);
  }));
  $("#v-termo")?.addEventListener("change", e => { vocabTermo = e.target.value; vocabLocal = null; if (D.vocabulario[vocabTermo]) { const v2 = D.vocabulario[vocabTermo]; vocabLocal = { positivo: [...(v2.positivo||[])], negativo_forte: [...(v2.negativo_forte||[])], negativo_fraco: [...(v2.negativo_fraco||[])] }; } render(); });
  $("#v-salvar")?.addEventListener("click", async () => {
    const v3 = vocabLocal; if (!v3) return;
    $("#v-salvar")?.setAttribute("disabled","");
    await fetch("/api/vocabulario", { method: "POST",
      headers: {"Content-Type":"application/json"},
      body: JSON.stringify({ termo: vocabTermo, ...v3 }) });
    vocabLocal = null; carregar().then(render);
  });
  $("#v-desfazer")?.addEventListener("click", () => { vocabLocal = null; render(); });
  $$(".vocab-add input").forEach(inp => inp.addEventListener("keydown", e => {
    if (e.key !== "Enter") return;
    const d = inp.dataset.add; const t = inp.value.trim().toLowerCase(); if (!t) return;
    const vv = vocabLocal; if (!vv[d]) vv[d] = [];
    if (!vv[d].includes(t)) vv[d].push(t);
    inp.value = ""; render();
    setTimeout(() => $(`.vocab-add input[data-add="${d}"]`)?.focus(), 0);
  }));
  $$("[data-add-btn]").forEach(b => b.addEventListener("click", () => {
    const d = b.dataset.addBtn;
    const inp = $(`.vocab-add input[data-add="${d}"]`);
    const t = (inp?.value || "").trim().toLowerCase(); if (!t) return;
    const vv = vocabLocal; if (!vv[d]) vv[d] = [];
    if (!vv[d].includes(t)) vv[d].push(t);
    render();
    setTimeout(() => $(`.vocab-add input[data-add="${d}"]`)?.focus(), 0);
  }));
  $$("[data-rm]").forEach(b => b.addEventListener("click", () => {
    const d = b.dataset.lista;
    const vv = vocabLocal; if (!vv[d]) return;
    vv[d] = vv[d].filter(x => x !== b.dataset.rm);
    render();
  }));
}

function linha(l) {
  const pct = Math.round((Number(l.confianca) || 0) * 100);
  const segs = Array.from({ length: 5 }, (_, k) => `<i class="${pct >= (k + 1) * 20 ? "on" : ""}"></i>`).join("");
  const [svgV, clsV, rotV] = viaCfg(l.via);
  const iconeV = l.veredito === "ALVO" ? "check" : l.veredito === "FORA" ? "x" : l.veredito === "INCERTO" ? "help" : "circle";
  const tel = l.telefone ? `<a href="tel:${l.telefone.replace(/\D/g, "")}">${ic("phone")}${esc(l.telefone)}</a>` : "";
  const site = l.site ? `<a href="${esc(l.site.startsWith("http") ? l.site : "https://" + l.site)}" target="_blank" rel="noopener">${ic("globe")}${ic("ext")}</a>` : "";
  const eml = l.email ? `<a href="mailto:${esc(l.email)}">${ic("mail")}${esc(l.email)}</a>` : "";
  const cid = l.cidade ? `<span class="cidade">${ic("pin")}${esc(l.cidade)}</span>` : "";
  const envio = (chave, icone, rotulo) => {
    const feito = !!l[chave];
    return `<span class="canal-envio ${feito ? "feito" : ""}" title="${rotulo}: ${feito ? "já enviado" : "não enviado"}">${ic(icone)}</span>`;
  };
  const canaisEnvio = `<span class="canais-status">
    ${envio("enviado_email", "mail", "E-mail")}
    ${envio("enviado_instagram", "ig", "Instagram")}
    ${envio("enviado_whatsapp", "phone", "WhatsApp")}
  </span>`;
  const bt = (cls, vis, titulo, espaco) => `
    <button class="${l.veredito === vis ? cls : ""}" data-decidir="${vis}" data-h="${esc(l.handle)}" title="${titulo}">${espaco}</button>`;
  return `<tr>
    <td><span class="veredito v-${l.veredito}"><span class="shape"></span>${l.veredito === "ALVO" ? "dentro" : l.veredito === "FORA" ? "fora" : l.veredito === "INCERTO" ? "revisar" : l.veredito.toLowerCase()}</span></td>
    <td><div><a href="https://instagram.com/${esc(l.handle)}" target="_blank" rel="noopener" style="color:#fafafa">${esc(l.nome)}</a>${canaisEnvio}</div>
      <div class="contatos">
        <a href="https://instagram.com/${esc(l.handle)}" target="_blank" rel="noopener">${ic("ig")}@${esc(l.handle)}</a>
        ${tel}${site}${eml}${cid}
      </div></td>
    <td><span class="conf"><span class="seg-bar">${segs}</span><span class="num">${pct}</span></span></td>
    <td><span class="via ${clsV}" title="${esc(l.via)}">${ic(svgV)}${esc(rotV)}</span></td>
    <td style="color:var(--muted);font-size:12.5px">${esc(l.motivo)}</td>
    <td class="txt-r"><span class="decidir">
      ${bt("on-a","ALVO","Incluir na lista",ic("check"))}
      ${bt("on-i","INCERTO","Marcar para revisar",ic("help"))}
      ${bt("on-f","FORA","Descartar",ic("x"))}
    </span></td>
  </tr>`;
}

function renderTabela() {
  const rows = filtrarLeads();
  const tbody = $("#tbody");
  if (!tbody) return;
  tbody.innerHTML = rows.length ? rows.map(linha).join("") : `<tr><td colspan="6" class="vazio">${busca ? "Nenhum lead com \"" + esc(busca) + "\"" : "Nenhum lead neste filtro"}</td></tr>`;
  $$("button[data-decidir]").forEach(b => b.addEventListener("click", async () => {
    b.disabled = true;
    await fetch("/api/override", { method: "POST",
      headers: {"Content-Type":"application/json"},
      body: JSON.stringify({ handle: b.dataset.h, veredito: b.dataset.decidir }) });
    carregar().then(render);
  }));
  const p = $(".rodape");
  if (p) p.textContent = `Atualiza a cada 4s · ${fmt(rows.length)} exibido(s)`;
}

function iniciar() {
  const cidades = formCidades.split(",").map(c => c.trim()).filter(Boolean);
  if (!cidades.length) return;
  fetch("/api/varredura", { method: "POST",
    headers: {"Content-Type":"application/json"},
    body: JSON.stringify({ acao: "iniciar", alvo: formAlvo || "escola",
                           cidades, limite: formLimite ? Number(formLimite) : null }) })
    .then(r => r.json()).then(() => { formCidades = ""; carregar().then(render); })
    .catch(() => {});
}

function ordenaPor(campo) {
  ordem = { campo, dir: ordem.campo === campo ? -ordem.dir : 1 };
  render();
}

// ── boot ──────────────────────────────────────────────────────
async function renderizarQR() {
  try {
    const r = await fetch("/api/qr");
    const d = await r.json();
    const el = document.getElementById("qr");
    const seg = document.getElementById("segredo");
    if (!el) return;
    const uri = encodeURIComponent(d.uri);
    el.innerHTML = '<img src="/api/qr-img.svg?d=' + uri + '" width="180" height="180" alt="QR Code de cadastro"/>';
    if (seg) seg.textContent = d.segredo || "";
  } catch (e) {}
}

(async () => {
  await renderizarQR();
  try {
    const r = await fetch("/api/dados", { cache: "no-store" });
    if (r.status === 401) { telaLogin(); return; }
    if (!r.ok) { telaLogin(); return; }
    D = await r.json();
    telaApp();
    render();
  } catch (e) { telaLogin(); }
})();
"""

# Cache-busting: o Cloudflare na frente do túnel ignora o Cache-Control que o
# backend manda pra /app.js e aplica cache agressivo próprio (max-age padrão
# dele por extensão .js), fazendo o navegador do usuário ficar com JS velho
# por horas mesmo após hard reload. Em vez de depender de purge manual, a URL
# do script muda sozinha a cada deploy (hash do conteúdo), então é sempre uma
# URL "nova" pro Cloudflare/navegador, nunca servida do cache antigo.
_APP_JS_VERSAO = hashlib.sha256(APP_JS.encode("utf-8")).hexdigest()[:10]

HTML = """<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<meta name="color-scheme" content="dark"/>
<title>Leadify</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg"/>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" integrity="sha384-sHL9NAb7lN7rfvG5lfHpm643Xkcjzp4jFvuavGOndn6pjVqS6ny56CAt3nsEVT4H" crossorigin="anonymous"/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" integrity="sha384-cxOPjt7s7Iz04uaHJceBmS+qpjv2JkIHNVcuOrM+YHwZOmJGBXI00mdUXEq65HTH" crossorigin="anonymous"></script>
<style>

  :root{
    --bg:#0a0a0a; --card:#111111; --line:#262626; --cream:#fafafa;
    --muted:#8a8a8a; --verde:#34d399; --vermelho:#fb7185; --ambar:#fbbf24; --azul:#38bdf8; --violeta:#c084fc;
    --cinza-claro:#a3a3a3;
  }
  *{box-sizing:border-box;margin:0;padding:0}
  /* Trava scroll horizontal da página inteira — o mapa Leaflet (agora
     navegável/arrastável) propagava gestos de drag/scroll do trackpad pro
     body quando o cursor chegava perto da borda do mapa, deslocando a
     página inteira pra direita e "cortando" cabeçalho/colunas à esquerda
     (sem barra de scroll visível no macOS, parecia bug de layout). */
  html, body{max-width:100%;overflow-x:hidden}
  body{background:var(--bg);color:var(--cream);
       font:14.5px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
       -webkit-font-smoothing:antialiased}
  a{color:inherit;text-decoration:none}
  button{font-family:inherit;cursor:pointer}
  input,select{font-family:inherit}

  .wrap{max-width:1180px;margin:0 auto;padding:26px 22px 60px}
  header{display:flex;align-items:center;justify-content:space-between;gap:14px;margin-bottom:22px}
  .brand{display:flex;align-items:center;gap:10px}
  .brand h1{font-size:19px;font-weight:700;letter-spacing:-.02em}
  .brand svg{width:26px;height:26px}
  .sub{color:var(--muted);font-size:12.5px;margin-top:3px}
  .btn{display:inline-flex;align-items:center;gap:6px;background:transparent;
       border:1px solid var(--line);color:var(--cream);border-radius:7px;
       padding:7px 12px;font-size:12.5px;transition:border-color .15s,background .15s}
  .btn:hover{border-color:#404040;background:#161616}
  .btn.pri{background:#fafafa;color:#0a0a0a;border-color:#fafafa;font-weight:600}
  .btn.pri:hover{background:#e5e5e5;border-color:#e5e5e5}
  .btn:disabled{opacity:.35;cursor:not-allowed}
  .btn svg{width:13px;height:13px}

  .exec{background:var(--card);border:1px solid var(--line);border-radius:9px;
        padding:14px 18px;margin-bottom:20px}
  .exec.on{border-color:#3a3a3a}
  .exec .top{display:flex;align-items:center;gap:10px}
  .dot{width:9px;height:9px;border-radius:50%;background:#555;flex:0 0 auto}
  .dot.live{background:#fafafa;animation:pulse 1.3s infinite}
  @keyframes pulse{0%,100%{opacity:1}50%{opacity:.3}}
  .exec .ttl{font-weight:650;font-size:13.5px}
  .exec .meta{color:var(--muted);font-size:12px;margin-left:auto;font-variant-numeric:tabular-nums}
  .exec .agora{margin-top:10px;font-size:14.5px}
  .exec .etapa{color:var(--cinza-claro);font-size:12.5px;margin-top:3px}
  .exec .ultimo{margin-top:10px;padding-top:10px;border-top:1px solid #1e1e1e;
                color:var(--muted);font-size:12px}

  .prog{display:flex;gap:2px;margin-top:14px}
  .prog i{flex:1;height:9px;border-radius:1px;background:#1c1c1c}
  .prog i.on{background:#fafafa}

  .kpis{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin-bottom:18px}
  .kpi{background:var(--card);border:1px solid var(--line);border-radius:9px;padding:13px 14px}
  .kpi.zero{opacity:.45}
  .kpi .l{font-size:10.5px;font-weight:600;text-transform:uppercase;letter-spacing:.06em;
          color:var(--muted)}
  .kpi .row{display:flex;align-items:baseline;gap:6px;margin-top:5px}
  .kpi .n{font-size:24px;font-weight:700;font-variant-numeric:tabular-nums}
  .kpi .nr{display:flex;align-items:baseline;gap:7px;margin-top:5px}
  .kpi .pc{font-size:11px;color:var(--muted);font-variant-numeric:tabular-nums}
  .kpi .p{font-size:11px;color:var(--muted);font-variant-numeric:tabular-nums}
  .kpi .segs{display:flex;gap:2px;margin-top:9px}
  .kpi .segs i{flex:1;height:7px;border-radius:1px;background:#222}
  .kpi .segs i.on{background:currentColor}

  .aviso{background:rgba(251,191,36,.07);border:1px solid rgba(251,191,36,.25);
         border-radius:9px;padding:12px 16px;margin-bottom:18px;font-size:13px;line-height:1.6}
  .aviso b{color:var(--ambar)}

  .controles{display:flex;flex-wrap:wrap;gap:9px;align-items:flex-end;margin-bottom:16px}
  .campo label{display:block;font-size:10.5px;color:var(--muted);margin-bottom:5px;
               text-transform:uppercase;letter-spacing:.06em}
  .campo input,.campo select{background:var(--card);border:1px solid var(--line);color:var(--cream);
          border-radius:7px;padding:8px 10px;font-size:13px;outline:none;width:100%}
  .campo input:focus,.campo select:focus{border-color:#404040;box-shadow:0 0 0 2px rgba(250,250,250,.07)}
  .campo input::placeholder{color:#4a4a4a}

  .varreduras{display:flex;flex-direction:column;gap:7px;margin-top:12px;padding-top:12px;
              border-top:1px solid #1e1e1e}
  .varreduras .v{display:flex;align-items:center;gap:9px;font-size:12.5px}
  .varreduras .v .dot{animation:pulse 1.3s infinite;background:#fafafa}
  .varreduras .v .pid{color:var(--muted);font-size:11px;margin-left:6px}
  .varreduras .v .btn{margin-left:auto}

  .secoes{display:grid;grid-template-columns:1.15fr 1fr 1fr;gap:12px;margin-bottom:22px}
  .grafico{background:var(--card);border:1px solid var(--line);border-radius:9px;padding:15px 16px}
  .grafico h3{font-size:10.5px;font-weight:600;text-transform:uppercase;letter-spacing:.07em;
              color:var(--muted);margin-bottom:12px}

  .idioma{display:flex;align-items:center;gap:8px;margin-bottom:7px;font-size:12px}
  .idioma:last-child{margin-bottom:0}
  .idioma .nm{width:78px;flex:0 0 auto;color:var(--cinza-claro)}
  .idioma .val{width:28px;flex:0 0 auto;text-align:right;font-variant-numeric:tabular-nums;
               color:var(--muted)}

  .barra-seg{display:flex;gap:2px;flex:1}
  .barra-seg i{flex:1;height:9px;border-radius:1px;background:#222}
  .barra-seg i.on{background:#fafafa}

  table.leads{width:100%;border-collapse:collapse;background:var(--card);
              border:1px solid var(--line);border-radius:9px;overflow:hidden}
  th{text-align:left;font-size:10.5px;text-transform:uppercase;letter-spacing:.07em;
     color:var(--muted);padding:9px 11px;border-bottom:1px solid var(--line);font-weight:600;
     white-space:nowrap;cursor:pointer;user-select:none}
  th:hover{color:var(--cream)}
  th svg{width:11px;height:11px;vertical-align:-2px;margin-left:3px;opacity:.5}
  th.sorted svg{opacity:1}
  td{padding:9px 11px;border-bottom:1px solid #1c1c1c;font-size:13px;vertical-align:top}
  tr:last-child td{border-bottom:none}
  tr:hover td{background:#151515}

  .veredito{display:inline-flex;align-items:center;gap:6px;font-size:10.5px;
            font-weight:700;text-transform:uppercase;letter-spacing:.05em}
  .veredito .shape{width:8px;height:8px;flex:0 0 auto}
  .v-ALVO .shape{border-radius:50%;background:#34d399}
  .v-FORA .shape{border-radius:2px;background:#fb7185}
  .v-INCERTO .shape{border-radius:2px;background:#fbbf24;transform:rotate(45deg)}
  .v-TIMEOUT .shape,.v-INACESSIVEL .shape{border-radius:50%;background:#555}

  .conf{display:flex;align-items:center;gap:7px}
  .conf .segs{display:flex;gap:2px}
  .conf .segs i{width:4px;height:11px;border-radius:1px;background:#222}
  .conf .segs i.on{background:#fafafa}
  .conf .n{font-variant-numeric:tabular-nums;font-size:12px;color:var(--cinza-claro)}

  .via{display:inline-flex;align-items:center;gap:5px;font-size:11.5px}
  .via svg{width:13px;height:13px;flex:0 0 auto}
  .via.manual{color:#c084fc} .via.jev{color:#38bdf8}
  .via.llm{color:#fbbf24} .via.regras{color:#34d399}
  .via.vetor{color:#2dd4bf} .via.acesso{color:var(--muted)}

  .contatos{display:flex;flex-wrap:wrap;gap:7px;margin-top:4px;font-size:11.5px}
  .contatos a,.contatos span{display:inline-flex;align-items:center;gap:3px;
          color:var(--cinza-claro)}
  .contatos a:hover{color:#fafafa}
  .contatos svg{width:11px;height:11px}
  .cidade{color:var(--muted)}

  .canais-status{display:inline-flex;gap:5px;margin-left:8px;vertical-align:middle}
  .canal-envio{display:inline-flex;align-items:center;justify-content:center;
          opacity:.3;filter:grayscale(1);transition:opacity .2s ease,filter .2s ease}
  .canal-envio svg{width:12px;height:12px}
  .canal-envio.feito{opacity:1;filter:none;color:var(--verde)}

  .decidir{display:inline-flex;border:1px solid var(--line);border-radius:6px;overflow:hidden}
  .decidir button{background:transparent;border:none;color:var(--muted);padding:5px 8px;
                  display:flex;align-items:center;justify-content:center;
                  transition:background .12s,color .12s}
  .decidir button:hover{background:#1c1c1c;color:#fafafa}
  .decidir button.on-a{background:rgba(52,211,153,.22);color:#34d399}
  .decidir button.on-i{background:rgba(251,191,36,.22);color:#fbbf24}
  .decidir button.on-f{background:rgba(251,113,133,.22);color:#fb7185}
  .decidir button:disabled{cursor:default}
  .decidir button+button{border-left:1px solid var(--line)}
  .decidir svg{width:13px;height:13px}

  .vocab-listas{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}
  .vocab-listas h4{font-size:10.5px;text-transform:uppercase;letter-spacing:.06em;
        color:var(--muted);margin-bottom:9px;display:flex;align-items:baseline;gap:6px}
  .vocab-listas h4 .n{color:#555;font-weight:400}
  .vocab-termos{display:flex;flex-wrap:wrap;gap:5px;margin-bottom:9px}
  .termo{display:inline-flex;align-items:center;gap:5px;background:#161616;
         border:1px solid #242424;border-radius:6px;padding:3px 6px;font-size:11.5px}
  .termo button{background:none;border:none;color:#555;line-height:1;padding:0 1px}
  .termo button:hover{color:#fb7185}
  .termo svg{width:10px;height:10px}
  .vocab-add input{flex:1;background:#161616;border:1px solid #242424;color:var(--cream);
                   border-radius:6px;padding:5px 8px;font-size:11.5px;outline:none}
  .vocab-add input:focus{border-color:#3a3a3a}
  .vocab-add{display:flex;gap:6px}

  [hidden]{display:none !important}
  .login{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px}
  .qr{background:#fff;padding:14px;border-radius:12px;margin:0 auto 14px;width:max-content;line-height:0}
  .qr canvas,.qr table{display:block}
  .segredo{display:none;margin-top:10px;font-size:10.5px;letter-spacing:.04em;color:#555;word-break:break-all;text-align:center}
  .login .toggle-segredo{display:block;margin:8px auto 0;color:var(--muted);font-size:11px;background:none;border:none;text-decoration:underline;cursor:pointer}
  .login-card{width:100%;max-width:330px}
  .login svg{width:44px;height:44px;margin-bottom:14px}
  .login h1{font-size:19px;font-weight:700;letter-spacing:-.02em;margin-bottom:5px}
  .login p{color:var(--muted);font-size:12.5px;margin-bottom:22px}
  .codigo{width:100%;background:var(--card);border:1px solid var(--line);color:#fafafa;
        border-radius:9px;padding:14px;font-size:26px;text-align:center;letter-spacing:.45em;
        font-variant-numeric:tabular-nums;outline:none;caret-color:#fff;font-family:inherit}
  .codigo:focus{border-color:#404040;box-shadow:0 0 0 2px rgba(250,250,250,.06)}
  .login .err{color:#fb7185;text-align:center;font-size:12px;margin-top:10px;min-height:16px}
  .login .btn{width:100%;justify-content:center;margin-top:12px;padding:10px;font-size:13.5px}
  .login .nota{text-align:center;color:#545454;font-size:11px;margin-top:16px}

  .barrinha{display:flex;gap:2px}
  .barrinha i{height:11px;flex:1;border-radius:1px;background:#222}
  .barrinha i.on{background:#fafafa}
  .barra-rot{display:flex;justify-content:space-between;font-size:9.5px;
             color:var(--muted);margin-top:6px;font-variant-numeric:tabular-nums}

  .vazio{color:var(--muted);text-align:center;padding:30px 0;font-size:13px}
  .legenda{display:flex;gap:14px;flex-wrap:wrap;font-size:11px;color:var(--muted);margin-bottom:14px}
  .legenda span{display:inline-flex;align-items:center;gap:5px}
  .legenda i{width:8px;height:8px;border-radius:2px;display:inline-block}

  @media(max-width:900px){
    .kpis{grid-template-columns:repeat(2,1fr)}
    .secoes{grid-template-columns:1fr}
    .vocab-listas{grid-template-columns:1fr}
  }

  .ic svg{width:14px;height:14px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round;vertical-align:-2px;display:inline-flex}
  .ic{display:inline-flex;align-items:center;justify-content:center}
  .ic svg{width:13px;height:13px}
  button .ic svg{width:13px;height:13px}
  .seg-bar{display:flex;gap:2px;align-items:center}
  .seg-bar i{flex:0 0 auto;height:9px;width:5px;border-radius:1px;background:#1c1c1c}
  .seg-bar i.on{background:#fafafa}
  .seg-bar.h i{height:7px;width:5px}
  .hcols{display:flex;gap:2px;align-items:flex-end;height:52px}
  .hcol{flex:1;height:100%;display:flex;align-items:flex-end}
  .hcol .seg-bar{flex-direction:column-reverse;gap:2px;width:100%}
  .hcol .seg-bar i{width:100%;flex:0 0 auto;height:4px}
  .hrot{display:flex;justify-content:space-between;font-size:9px;color:var(--muted);margin-top:6px;font-variant-numeric:tabular-nums}
  .row-via{display:flex;align-items:center;gap:8px;margin-bottom:7px;font-size:12px}
  .row-via .nm{width:78px;flex:0 0 auto;color:var(--cinza-claro);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .row-via .val{width:28px;flex:0 0 auto;text-align:right;font-variant-numeric:tabular-nums;color:var(--muted)}
  .vocab-box{display:block}
  .gen{color:var(--muted);font-size:12px;padding-bottom:8px}
  .chips{display:flex;gap:7px;flex-wrap:wrap}
  .chips .cn{opacity:.55}
  .rodape{color:var(--muted);font-size:11.5px;margin-top:14px}
  .h{color:var(--muted);margin-left:4px}
  .txt-r{text-align:right}
  .txt-r .decidir{margin-left:auto;display:inline-flex}
  th.txt-r{text-align:right}
  .via .ic{display:inline-flex;vertical-align:-2px}

  /* barra-seg de 24h: largura automatica, icone ao lado */
  .barra-seg{display:flex;gap:2px;align-items:center}
  .barra-seg i{flex:1;height:9px;border-radius:1px;background:#1c1c1c}
  .barra-seg i.on{background:#fafafa}

  /* ==================== mapa de calor por cidade (Leaflet + OSM) ==================== */
  .mapa-calor-card{background:var(--card);border:1px solid var(--line);border-radius:9px;
                   padding:16px 18px;margin-bottom:18px;
                   /* altura FIXA do miolo do card: antes a altura dependia do
                      nº de cidades (a lista esticava o grid e o mapa
                      "crescia" junto), então o card mudava de tamanho a
                      cada poll — o que fazia a página inteira pular. */
                   --mapa-h: clamp(280px, 38vh, 520px)}
  .mapa-calor-header{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:14px}
  .mapa-calor-header h3{font-size:11px;font-weight:650;text-transform:uppercase;letter-spacing:.07em;
                        color:var(--muted);display:inline-flex;align-items:center;gap:6px;margin:0}
  .mapa-calor-header .meta-total{font-size:12px;color:var(--cinza-claro);font-variant-numeric:tabular-nums}
  .mapa-calor-header .meta-total b{color:var(--cream);font-weight:650}
  /* align-items:start impede o mapa de esticar até a altura da lista
     (era o que o transformava num palito de 539x2100px). */
  .mapa-corpo{display:grid;grid-template-columns:1fr 1fr;gap:20px;align-items:start}
  .mapa-corpo > *{min-height:0}

  .mapa-osm-wrap{background:#0d0d0d;border:1px solid var(--line);border-radius:8px;
                 overflow:hidden;position:relative;z-index:1;width:100%;height:var(--mapa-h)}
  .mapa-leaf-canvas{width:100%;height:100%;background:#0a0a0a}

  /* Inverte e escurece o tile OSM padrão (claro) pra combinar com o tema
     dark do dashboard, sem depender de provedor de tile "dark" de
     terceiro que pode passar a exigir conta/chave sem aviso. */
  .mapa-tiles-escuro{
    filter:invert(1) hue-rotate(180deg) brightness(.92) contrast(.9) saturate(.6);
  }

  /* Pastilha retangular (identidade visual verde do dashboard) em vez de
     círculo — cada uma é uma escola ALVO, disperso ao redor do centro
     geocodificado da cidade. */
  .mapa-pastilha{
    width:7px;height:10px;border-radius:2px;
    background:var(--verde);
    box-shadow:0 0 0 1px rgba(52,211,153,.35);
    pointer-events:none;
  }

  /* Controles de zoom e atribuição, estilo escuro combinando com o dashboard */
  .mapa-osm-wrap .leaflet-control-zoom a{
    background:#141414 !important;color:var(--cream) !important;
    border:1px solid var(--line) !important;
  }
  .mapa-osm-wrap .leaflet-control-zoom a:hover{background:#1c1c1c !important}
  .mapa-osm-wrap .leaflet-control-attribution{
    background:rgba(10,10,10,.78) !important;
    color:var(--muted) !important;
    font-size:9.5px !important;
    padding:2px 6px !important;
    border-top-left-radius:5px;
    backdrop-filter:blur(4px);
  }
  .mapa-osm-wrap .leaflet-control-attribution a{
    color:var(--cinza-claro) !important;
    text-decoration:none !important;
  }
  .mapa-osm-wrap .leaflet-control-attribution a:hover{
    text-decoration:underline !important;
  }

  @media(max-width:900px){
    .mapa-corpo{grid-template-columns:1fr}
    .mapa-osm-wrap{height:auto;aspect-ratio:16/9;min-height:280px}
  }

  /* altura fixa + scroll interno: a lista de cidades não estica mais o
     card (e o mapa não vira um palito). */
  .mapa-grid{display:grid;grid-template-columns:1fr;gap:9px 18px;align-content:start;
             height:var(--mapa-h);min-height:0;overflow-y:auto;padding-right:6px;
             position:relative;z-index:2}
  .mapa-grid::-webkit-scrollbar{width:6px}
  .mapa-grid::-webkit-scrollbar-track{background:transparent}
  .mapa-grid::-webkit-scrollbar-thumb{background:var(--line);border-radius:3px}
  .mapa-grid::-webkit-scrollbar-thumb:hover{background:#3a3a3a}
  .mapa-item{display:flex;align-items:center;gap:10px;font-size:12.5px;padding:4px 0}
  .mapa-item .rank{font-size:10px;color:var(--muted);width:18px;flex:0 0 auto;
                   font-variant-numeric:tabular-nums;font-weight:600}
  .mapa-item .cidade-nome{width:105px;flex:0 0 auto;color:var(--cream);white-space:nowrap;
                          overflow:hidden;text-overflow:ellipsis;display:inline-flex;align-items:center;gap:4px}
  .mapa-item .cidade-nome svg{width:12px;height:12px;color:var(--muted);flex:0 0 auto}
  .mapa-item .eq-bar{display:flex;gap:2px;flex:1;align-items:center}
  .mapa-item .eq-bar i{flex:1;height:9px;border-radius:1px;background:#1c1c1c;transition:background .2s ease}
  .mapa-item .eq-bar i.on{background:var(--verde)}
  .mapa-item .eq-bar i.on.top{background:var(--cream)}
  .mapa-item .cidade-val{min-width:28px;flex:0 0 auto;text-align:right;font-weight:650;
                         color:var(--cream);font-variant-numeric:tabular-nums}
  .mapa-item .cidade-pct{min-width:34px;flex:0 0 auto;text-align:right;font-size:11px;
                         color:var(--muted);font-variant-numeric:tabular-nums}

  /* cidades que TÊM escolas listadas mas nenhuma aprovada — antes ficavam
     invisíveis no painel (bug de 08/12/2026). Bloco muted no fim da lista. */
  .mapa-sem-aprov{grid-column:1/-1;border-top:1px solid var(--line);margin-top:4px;padding-top:11px}
  .mapa-sem-titulo{font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:.06em;
                   color:var(--muted);margin-bottom:8px}
  .mapa-sem-lista{display:flex;flex-wrap:wrap;gap:6px}
  .mapa-sem-chip{display:inline-flex;align-items:center;gap:5px;font-size:11.5px;
                 color:var(--cinza-claro);background:rgba(250,250,250,.04);
                 border:1px solid var(--line);border-radius:6px;padding:3px 8px;white-space:nowrap}
  .mapa-sem-chip svg{width:11px;height:11px;color:var(--muted);flex:0 0 auto}
  .mapa-sem-chip b{color:var(--cream);font-weight:650;font-variant-numeric:tabular-nums}
  @media(max-width:768px){ .mapa-grid{grid-template-columns:1fr} }

  .contato-config{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:10px 0 4px;font-size:12px}
  .contato-config input{background:#111;border:1px solid #333;border-radius:6px;color:#fafafa;padding:5px 8px;font-size:12px;width:180px}
  /* ==================== painel de contato (e-mail/instagram/whatsapp) ==================== */
  .contato-painel{background:var(--card);border:1px solid var(--line);border-radius:9px;
                  padding:16px 18px;margin-bottom:20px}
  .contato-topo{display:flex;align-items:flex-start;flex-wrap:wrap;justify-content:space-between;gap:12px;margin-bottom:14px}
  .contato-topo h3{font-size:11px;font-weight:650;text-transform:uppercase;letter-spacing:.07em;
                   color:var(--muted);display:inline-flex;align-items:center;gap:6px;margin:0}
  .contato-status-live{display:inline-flex;align-items:center;gap:8px;background:rgba(52,211,153,.08);
                       border:1px solid rgba(52,211,153,.25);border-radius:7px;padding:5px 10px;
                       font-size:12px;color:var(--verde)}
  .contato-status-live .dot.live{background:var(--verde)}

  /* ── progresso do contato (08/12/2026) ───────────────────────────────
     "quantos já entramos em contato por qualquer canal" + "quantos
     faltam pro primeiro contato". */
  .contato-progresso{background:rgba(250,250,250,.03);border:1px solid var(--line);
                     border-radius:8px;padding:11px 13px;margin-bottom:10px}
  .contato-progresso-stats{display:flex;gap:20px;flex-wrap:wrap}
  .cp-stat{display:flex;flex-direction:column;gap:3px;line-height:1.1}
  .cp-stat b{font-size:21px;font-weight:650;color:var(--cream);
             font-variant-numeric:tabular-nums}
  .cp-stat span{font-size:10px;font-weight:600;text-transform:uppercase;
                letter-spacing:.06em;color:var(--muted)}
  .cp-stat.destaque b{color:var(--verde)}
  .contato-progresso-canais{display:flex;gap:15px;flex-wrap:wrap;margin-top:10px;
                             font-size:11.5px;color:var(--cinza-claro)}
  .contato-progresso-canais span{display:inline-flex;align-items:center;gap:5px}
  .contato-progresso-canais svg{width:12px;height:12px;color:var(--muted)}
  .contato-progresso-canais b{color:var(--cream);font-weight:650;
                               font-variant-numeric:tabular-nums}
  /* situação de cada canal na última rodada */
  /* ── WhatsApp fora do ar: precisa ser OBVIO (pedido 09/12/2026) ───── */
  .wpp-aviso{display:flex;gap:11px;align-items:flex-start;margin-bottom:12px;
              padding:11px 13px;border-radius:8px;
              background:rgba(251,113,133,.09);border:1px solid rgba(251,113,133,.45)}
  .wpp-aviso-ico{display:inline-flex;align-items:center;justify-content:center;
                 width:26px;height:26px;flex:0 0 auto;border-radius:6px;
                 background:rgba(251,113,133,.16);color:var(--vermelho)}
  .wpp-aviso-ico svg{width:14px;height:14px}
  .wpp-aviso-corpo{display:flex;flex-direction:column;gap:3px;min-width:0}
  .wpp-aviso-corpo b{font-size:12.5px;font-weight:650;color:var(--vermelho)}
  .wpp-aviso-detalhe{font-size:11.5px;color:var(--cinza-claro);line-height:1.45}
  .wpp-aviso-link{font-size:11.5px;color:var(--ambar);text-decoration:underline;
                  text-underline-offset:2px;margin-top:2px}
  .canal-alerta{display:inline-flex;align-items:center;gap:4px;font-size:10.5px;
                color:var(--vermelho);border:1px solid rgba(251,113,133,.4);
                background:rgba(251,113,133,.1);border-radius:5px;padding:1px 6px;
                white-space:nowrap}
  .canal-alerta svg{width:11px;height:11px}

  /* ── contador de ENVIOS: feitos × restantes (09/12/2026) ─────────────── */
  .contato-envios{background:rgba(250,250,250,.03);border:1px solid var(--line);
                  border-radius:8px;padding:11px 13px;margin-bottom:12px}
  .contato-envios-topo{display:flex;align-items:center;justify-content:space-between;
                       gap:12px;margin-bottom:10px}
  .contato-envios-topo h4{font-size:10px;font-weight:650;text-transform:uppercase;
                          letter-spacing:.07em;color:var(--muted);display:inline-flex;
                          align-items:center;gap:6px;margin:0}
  .contato-envios-total{font-size:12px;color:var(--cinza-claro);font-variant-numeric:tabular-nums}
  .contato-envios-total b{color:var(--cream);font-weight:650;font-size:13.5px}
  .contato-envios-total b.restam{color:var(--verde)}
  .contato-envios-canais{display:flex;flex-direction:column;gap:7px}
  /* Colunas FIXAS: o layout não se distorce com o valor numérico (3 vs
     496) — os números ficam sempre na mesma coluna, alinhados à direita. */
  .ce-canal{display:grid;grid-template-columns:104px 68px minmax(40px,1fr) 80px;
            align-items:center;gap:10px;font-size:11.5px}
  .ce-nome{display:inline-flex;align-items:center;gap:5px;color:var(--cinza-claro);
           white-space:nowrap}
  .ce-nome svg{width:12px;height:12px;color:var(--muted)}
  .ce-nums{display:inline-flex;align-items:baseline;justify-content:flex-end;gap:5px;
           color:var(--muted);font-variant-numeric:tabular-nums;white-space:nowrap}
  .ce-nums b{color:var(--cream);font-weight:650;min-width:34px;text-align:right}
  .ce-nums b.ce-restam{color:var(--verde)}
  .ce-nums .rot{font-size:10px;letter-spacing:.03em;opacity:.85}
  .ce-bar{height:5px;border-radius:3px;background:#1c1c1c;overflow:hidden;
          display:block}
  .ce-bar i{display:block;height:100%;background:var(--verde);border-radius:3px}
  .contato-envios-total{display:inline-flex;align-items:baseline;gap:16px;
                        font-variant-numeric:tabular-nums}
  .contato-envios-hoje{margin-top:10px;font-size:11px;color:var(--muted);
                       border-top:1px solid var(--line);padding-top:8px}
  .contato-envios-hoje b{color:var(--cream);font-weight:650;
                         font-variant-numeric:tabular-nums}
  .contato-envios-hoje .hint{margin-left:6px;opacity:.75}

  .contato-canais-status{display:flex;gap:7px;flex-wrap:wrap;margin-bottom:12px}
  .cs-chip{display:inline-flex;align-items:center;gap:5px;font-size:11px;
           padding:3px 8px;border-radius:6px;border:1px solid var(--line);
           color:var(--cinza-claro);background:rgba(250,250,250,.04);max-width:100%}
  .cs-chip svg{width:11px;height:11px;flex:0 0 auto}
  .cs-chip.ok{color:var(--verde)}
  .cs-chip.ok svg{color:var(--verde)}
  .cs-chip.bloq{color:var(--ambar)}
  .cs-chip.bloq svg{color:var(--ambar)}
  .cs-chip.err{color:var(--vermelho)}
  .cs-chip.err svg{color:var(--vermelho)}

  /* Bloco detalhado de execução ao vivo (qual escola, etapa, progresso) —
     substitui o status inline curto quando há detalhe disponível. */
  .contato-exec-live{width:100%;background:rgba(52,211,153,.06);
                     border:1px solid rgba(52,211,153,.2);border-radius:8px;
                     padding:10px 12px;margin-top:4px;font-size:12.5px}
  .contato-exec-top{display:flex;align-items:center;gap:8px;color:var(--verde);font-size:12px}
  .contato-exec-top .ttl b{font-weight:700}
  .contato-exec-top .meta{color:var(--muted);font-size:11.5px}
  .contato-exec-agora{margin-top:6px;color:var(--cream)}
  .contato-exec-agora .h{color:var(--muted);font-size:11.5px;margin-left:6px}
  .contato-exec-etapa{margin-top:3px;color:var(--cinza-claro);font-size:11.5px}
  .contato-exec-ultimo{margin-top:6px;padding-top:6px;border-top:1px solid rgba(255,255,255,.06);
                       color:var(--muted);font-size:11px}
  .contato-exec-ultimo b{color:var(--cinza-claro)}
  .contato-aviso-erro{display:inline-flex;align-items:center;gap:8px;background:rgba(251,191,36,.08);
                       border:1px solid rgba(251,191,36,.25);border-radius:7px;padding:5px 10px;
                       font-size:11.5px;color:var(--ambar)}

  /* ==================== funil de vendas (respostas) ==================== */
  .funil-box{margin-top:16px;padding:14px 16px;border:1px solid var(--line);border-radius:9px;
             background:linear-gradient(180deg,rgba(124,92,247,.06),transparent 70%)}
  .funil-topo{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:10px}
  .funil-topo h4{font-size:11px;font-weight:650;text-transform:uppercase;letter-spacing:.07em;
                 color:var(--muted);display:inline-flex;align-items:center;gap:6px;margin:0}
  .funil-chips{display:flex;flex-wrap:wrap;gap:6px}
  .funil-chip{font-size:11px;padding:3px 8px;border-radius:20px;border:1px solid var(--line);
              color:var(--muted);background:rgba(255,255,255,.02)}
  .funil-chip b{color:var(--cinza-claro);font-weight:650}
  .funil-chip.on{border-color:rgba(124,92,247,.45);background:rgba(124,92,247,.10)}
  .funil-chip.on b{color:var(--violeta)}
  .funil-status{margin-top:9px;font-size:11.5px;color:var(--cinza-claro)}
  .funil-status.live{color:var(--verde)}
  .funil-status.erro{color:var(--ambar)}
  .funil-aprov{margin-top:10px;display:flex;flex-direction:column;gap:9px}
  .aprov-item{border:1px solid rgba(124,92,247,.35);border-radius:8px;padding:10px 12px;
              background:rgba(124,92,247,.05)}
  .aprov-topo{display:flex;align-items:baseline;justify-content:space-between;gap:10px}
  .aprov-topo b{font-size:12.5px;color:var(--cinza-claro)}
  .aprov-topo .h{font-size:10.5px;color:var(--muted)}
  .aprov-motivo{font-size:11px;color:var(--ambar);margin:4px 0 6px}
  .aprov-texto{white-space:pre-wrap;word-break:break-word;font-size:11.5px;
               line-height:1.5;color:var(--cinza-claro);background:rgba(0,0,0,.25);
               border-radius:6px;padding:8px 10px;margin:0 0 6px;
               font-family:inherit;max-height:220px;overflow:auto}
  .aprov-texto-vazio{color:var(--ambar);font-family:inherit;white-space:normal;
                      display:flex;align-items:flex-start;gap:6px}
  .aprov-bant{font-size:10.5px;color:var(--muted);margin-bottom:8px}
  .aprov-acoes{display:flex;gap:7px;flex-wrap:wrap}
  .funil-ultima{margin-top:6px;font-size:11.5px;color:var(--muted);
                border-top:1px solid rgba(255,255,255,.06);padding-top:6px}
  .funil-ultima b{color:var(--violeta);text-transform:uppercase;font-size:10.5px;letter-spacing:.05em}
  .funil-ultima .h{margin-left:6px;font-size:10.5px}
  .contato-aviso-erro svg{width:12px;height:12px;flex:0 0 auto}
  .canais-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:14px}
  .canais-grid-3{grid-template-columns:1fr 1fr 1fr}
  .canal-box{background:#141414;border:1px solid var(--line);border-radius:8px;padding:12px 14px;
            display:flex;align-items:center;justify-content:space-between;gap:10px}
  .canal-box.ativo{border-color:#383838}
  .canal-info{display:flex;flex-direction:column;gap:3px}
  .canal-toggle-label{display:inline-flex;align-items:center;gap:8px;font-size:13.5px;
                      font-weight:600;cursor:pointer;user-select:none}
  .canal-toggle-label input[type="checkbox"]{accent-color:var(--cream);width:15px;height:15px;cursor:pointer}
  .canal-stats{font-size:11.5px;color:var(--muted);padding-left:23px}
  .canal-stats b{color:var(--cinza-claro);font-weight:500}
  .canal-limite-wrap{display:flex;flex-direction:column;align-items:flex-end;gap:4px}
  .canal-limite-wrap label{font-size:10px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
  .canal-teto-fixo{background:var(--bg);border:1px solid var(--line);color:var(--cream);
                   border-radius:6px;min-width:36px;padding:6px 10px;font-size:13px;
                   text-align:right;font-weight:650}
  .contato-acoes-bar{display:flex;align-items:center;gap:10px;padding-bottom:14px;border-bottom:1px solid var(--line)}
  .contato-acoes-bar .btn.pri{padding:8px 16px;font-size:13px}
  @media(max-width:768px){ .canais-grid{grid-template-columns:1fr} .canais-grid-3{grid-template-columns:1fr} }

</style></head><body>
<div class="login" id="login" hidden>
  <div class="login-card">
    <svg viewBox="0 0 32 32" fill="#fafafa"><rect x="3" y="3" width="6" height="6" rx="1.2"/><rect x="3" y="13" width="6" height="6" rx="1.2" fill="#fafafa"/><rect x="3" y="23" width="6" height="6" rx="1.2" fill="#fafafa"/><rect x="13" y="23" width="6" height="6" rx="1.2" fill="#fafafa"/><rect x="23" y="23" width="6" height="6" rx="1.2" fill="#fafafa"/></svg>
    <h1>Leadify</h1>
    <p>Digite o código do Google Authenticator</p>
    <div id="qr" class="qr"></div>
    <p class="segredo" id="segredo-wrap"><span id="segredo">…</span></p>
    <div id="form-login">
      <input class="codigo" id="codigo" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="000000" autofocus/>
      <div class="err" id="login-erro"></div>
      <button class="btn pri" id="btn-login" type="button">Entrar</button>
    </div>
    <div class="nota">sessão de 30 dias · protegido por TOTP</div>
  </div>
</div>
<div class="wrap" id="app" hidden></div>
<script src="/app.js?v=__APP_JS_VERSAO__"></script>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        rota = urlparse(self.path).path
        if rota == "/favicon.svg":
            # mesmo glifo em grade usado no cartão de login — fundo escuro
            # (combina com o tema dark do dashboard) pro ícone não ficar
            # "flutuando" em branco na aba do navegador.
            corpo = (
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                '<rect width="32" height="32" rx="6" fill="#111"/>'
                '<rect x="3" y="3" width="6" height="6" rx="1.2" fill="#fafafa"/>'
                '<rect x="3" y="13" width="6" height="6" rx="1.2" fill="#fafafa"/>'
                '<rect x="3" y="23" width="6" height="6" rx="1.2" fill="#fafafa"/>'
                '<rect x="13" y="23" width="6" height="6" rx="1.2" fill="#fafafa"/>'
                '<rect x="23" y="23" width="6" height="6" rx="1.2" fill="#fafafa"/>'
                '</svg>'
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(corpo)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(corpo)
            return

        if rota == "/app.js":
            corpo = APP_JS.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(corpo)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(corpo)
            return

        if rota == "/api/qr-img.svg":
            from urllib.parse import parse_qs, urlparse as _u
            q = _u(self.path).query
            d = parse_qs(q)
            texto = (d.get("d") or [""])[0]
            if not texto:
                self._json({"ok": False, "erro": "d ausente"}, 400); return
            import qrcode
            from qrcode.image.svg import SvgImage
            qr = qrcode.QRCode(border=2, box_size=6,
                              error_correction=qrcode.constants.ERROR_CORRECT_M)
            qr.add_data(texto)
            qr.make(fit=True)
            img = qr.make_image(image_factory=SvgImage)
            corpo = img.to_string(encoding="utf-8")
            if isinstance(corpo, str):      # qrcode < 8 devolve str; 8.x devolve bytes
                corpo = corpo.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
            self.send_header("Content-Length", str(len(corpo)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(corpo)
            return
        if rota == "/api/qr":
            # URI para o Google Authenticator — renderizada pela página
            # via uma pequena biblioteca de QR no navegador (CDN).
            import urllib.parse
            seg = _env_leadify("LEADIFY_TOTP_SECRET")
            uri = (f"otpauth://totp/Leadify:devsync?secret={seg}&issuer=Leadify&digits=6&period=30")
            self._json({"uri": uri, "segredo": seg})
            return
        if rota in ("/api/qr", "/api/qr-img.svg"):
            pass  # público por definição (tela de login precisa dele)
        # health público (usado pelo tunnel/launchd para saber se está de pé)
        if rota == "/api/health":
            self._json({"ok": True, "auth_configurada": bool(_segredo_totp())})
            return
        if rota != "/api/qr" and rota != "/api/qr-img.svg" and rota != "/api/health" \
              and rota.startswith("/api/") and not sessao_valida(self):
            self._json({"ok": False, "erro": "não autenticado"}, 401)
            return
        if rota == "/municipios-rj.json":
            # Contorno vetorial dos municípios do RJ (fonte: tbrugz/geodata-br,
            # domínio público). Servido localmente — zero dependência de CDN de
            # terceiro, zero risco de bloqueio por Referer/API key no futuro.
            arq = AQUI / ".rj-municipios.json"
            if not arq.exists():
                self._json({"ok": False, "erro": "geojson não encontrado"}, 404)
                return
            corpo = arq.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(corpo)))
            self.send_header("Cache-Control", "public, max-age=86400, immutable")
            self.end_headers()
            self.wfile.write(corpo)
            return
        if rota == "/api/dados":
            corpo = json.dumps(dados(), ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)
            return
        # JS estático servido inline (o harness não roda <script src="/app.js"></script> inline)
        # interface: HTML embutido no Python (sem dependência de build/node)
        if rota in ("/", ""):
            corpo = HTML.replace("__APP_JS_VERSAO__", _APP_JS_VERSAO).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(corpo)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(corpo)
            return
        if DIST.exists():
            arq = DIST / (rota.lstrip("/") or "index.html")
            if rota in ("/", "") or not arq.exists() or arq.is_dir():
                arq = DIST / "index.html"      # SPA: rotas desconhecidas caem no index
            if arq.exists() and arq.is_file():
                if arq.suffix == ".html":
                    # crossorigin exige CORS explícito e trava módulos same-origin
                    conteudo = arq.read_bytes().decode("utf-8")
                    conteudo = conteudo.replace(' crossorigin', '')
                    corpo_html = conteudo.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(corpo_html)))
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(corpo_html)
                    return
                tipos = {".html": "text/html; charset=utf-8",
                         ".js": "text/javascript; charset=utf-8",
                         ".css": "text/css; charset=utf-8",
                         ".svg": "image/svg+xml", ".png": "image/png",
                         ".json": "application/json", ".ico": "image/x-icon"}
                corpo = arq.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type",
                                 tipos.get(arq.suffix, "application/octet-stream"))
                self.send_header("Content-Length", str(len(corpo)))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(corpo)
                return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        rota = urlparse(self.path).path
        if rota == "/api/login":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                corpo = json.loads(self.rfile.read(n).decode() or "{}")
            except Exception:
                self._json({"ok": False, "erro": "payload inválido"}, 400); return
            if not _segredo_totp():
                self._json({"ok": False,
                            "erro": "defina LEADIFY_TOTP_SECRET em ~/.claude/secrets/leadify.env"}, 503)
                return
            ip = _ip_cliente(self)
            if not pode_tentar(ip):
                self._json({"ok": False,
                            "erro": "muitas tentativas — aguarde 15 minutos"}, 429)
                return
            if not totp_valido(corpo.get("codigo") or corpo.get("senha") or ""):
                registrar_tentativa(ip)
                time.sleep(1.0)
                restam = max(0, MAX_TENTATIVAS - len(_TENTATIVAS.get(ip, [])))
                self._json({"ok": False,
                            "erro": f"código inválido ou expirado ({restam} tentativa(s) restante(s))"},
                           401)
                return
            limpar_tentativas(ip)
            tok = criar_sessao()
            self._json({"ok": True}, extra_headers=[
                ("Set-Cookie",
                 f"leadify_sess={tok}; Path=/; Max-Age={SESSAO_VALIDADE}; "
                 "HttpOnly; SameSite=Lax")])
            return
        if rota == "/api/logout":
            cookie = self.headers.get("Cookie") or ""
            for parte in cookie.split(";"):
                if parte.strip().startswith("leadify_sess="):
                    _SESSOES.pop(parte.split("=", 1)[1].strip(), None)
            self._json({"ok": True},
                       extra_headers=[("Set-Cookie", "leadify_sess=; Path=/; Max-Age=0")])
            return
        if rota.startswith("/api/") and not sessao_valida(self):
            self._json({"ok": False, "erro": "não autenticado"}, 401); return
        if rota == "/api/varredura":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                corpo = json.loads(self.rfile.read(n).decode() or "{}")
            except Exception:
                self._json({"ok": False, "erro": "payload inválido"}, 400); return
            acao = (corpo.get("acao") or "").strip()
            if acao == "iniciar":
                alvo = (corpo.get("alvo") or "escola").strip()
                cidades = corpo.get("cidades") or []
                if isinstance(cidades, str):
                    cidades = [c.strip() for c in cidades.split(",") if c.strip()]
                if not cidades:
                    self._json({"ok": False, "erro": "informe ao menos uma cidade"}, 400); return
                iniciados, erros = [], []
                for cid in cidades:
                    chave, erro = iniciar_varredura(alvo, cid,
                                                    limite=corpo.get("limite"),
                                                    pausa=float(corpo.get("pausa") or 3))
                    if chave:
                        iniciados.append(chave)
                    else:
                        erros.append(f"{cid}: {erro}")
                self._json({"ok": bool(iniciados), "iniciados": iniciados,
                            "erros": erros})
                return
            if acao == "parar":
                chave = (corpo.get("chave") or "").strip().lower()
                alvos = [chave] if chave else list(varreduras_ativas().keys())
                parados = []
                for k in alvos:
                    ok, _ = parar_varredura(k)
                    if ok:
                        parados.append(k)
                self._json({"ok": True, "parados": parados})
                return
            self._json({"ok": False, "erro": "ação desconhecida"}, 400); return

        if rota == "/api/contato":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                corpo = json.loads(self.rfile.read(n).decode() or "{}")
            except Exception:
                self._json({"ok": False, "erro": "payload inválido"}, 400); return
            acao = (corpo.get("acao") or "").strip()

            if acao == "iniciar":
                canais = corpo.get("canais") or []
                limites = corpo.get("limites") or {}
                # mesmo Chrome pessoal do browser-harness: Instagram e a
                # varredura (orquestra_validacao.py) nunca podem rodar juntos
                if "instagram" in [c.strip().lower() for c in canais] and varreduras_ativas():
                    self._json({"ok": False,
                                "erro": "uma varredura está ativa — ambas usam o mesmo Chrome, aguarde terminar"},
                               409)
                    return
                ok, msg = fila_contato.iniciar_fila(canais, limites)
                self._json({"ok": ok, "erro": None if ok else msg})
                return

            if acao == "parar":
                ok, msg = fila_contato.parar_fila()
                self._json({"ok": ok, "erro": None if ok else msg})
                return

            self._json({"ok": False, "erro": "ação desconhecida"}, 400); return

        if rota == "/api/config":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                corpo = json.loads(self.rfile.read(n).decode() or "{}")
            except Exception:
                self._json({"ok": False, "erro": "payload inválido"}, 400); return
            if "instagram_conta" not in corpo:
                self._json({"ok": False, "erro": "campo esperado: instagram_conta"}, 400); return
            import config_leadify
            conta = config_leadify.normalizar_conta(corpo.get("instagram_conta"))
            if not conta:
                self._json({"ok": False,
                            "erro": "conta inválida (use só letras, números, ponto e _ — 2 a 30 chars)"}, 400)
                return
            config_leadify.salvar(instagram_conta=conta)
            # invalida o status antigo: força conferir de novo antes de enviar
            try:
                (AQUI / ".ig-conta-status.json").unlink()
            except FileNotFoundError:
                pass
            self._json({"ok": True, "instagram_conta": conta})
            return

        if rota == "/api/funil":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                corpo = json.loads(self.rfile.read(n).decode() or "{}")
            except Exception:
                self._json({"ok": False, "erro": "payload inválido"}, 400); return
            acao = (corpo.get("acao") or "").strip()

            if acao == "rodar":
                # A leitura de Instagram usa o mesmo Chrome do browser-harness
                # que a varredura — nunca os dois ao mesmo tempo.
                if varreduras_ativas():
                    self._json({"ok": False,
                                "erro": "uma varredura está ativa — ambas usam o mesmo Chrome, aguarde terminar"},
                               409)
                    return
                if not (AQUI / "scripts" / "respostas_funil.py").exists():
                    self._json({"ok": False,
                                "erro": "módulo do funil ainda não instalado (scripts/respostas_funil.py)"},
                               503)
                    return
                ok, msg = iniciar_leitura_funil()
                self._json({"ok": ok, "erro": None if ok else msg})
                return

            if acao == "status":
                self._json({"ok": True, "funil": status_funil()})
                return

            self._json({"ok": False, "erro": "ação desconhecida"}, 400); return

        if rota == "/api/funil/aprovar":
            # Aprovação INDIVIDUAL de uma resposta sugerida pelo agente BANT.
            # Nada sai pra escola sem passar por aqui (shadow mode).
            try:
                n = int(self.headers.get("Content-Length") or 0)
                corpo = json.loads(self.rfile.read(n).decode() or "{}")
            except Exception:
                self._json({"ok": False, "erro": "payload inválido"}, 400); return
            cid = (corpo.get("company_id") or "").strip()
            if not cid:
                self._json({"ok": False, "erro": "company_id obrigatório"}, 400); return

            sys.path.insert(0, str(AQUI / "scripts"))
            from funil_interacoes import (escalonamento_pendente,
                                          resolver_escalonamento)

            pend = escalonamento_pendente(cid)
            if not pend:
                self._json({"ok": False,
                            "erro": "não há resposta pendente para esse lead"}, 404)
                return

            if corpo.get("recusar"):
                resolver_escalonamento(cid, aprovado=False)
                self._json({"ok": True, "enviado": False, "motivo": "descartada"})
                return

            texto_final = corpo.get("texto_final")
            sugerida_original = pend.get("resposta_sugerida") or ""
            # "sem edição" = o Diego aprovou como estava (não mandou texto_final,
            # ou mandou o mesmo texto). Qualquer texto diferente é edição e zera
            # o contador de validação do shadow mode.
            editado = texto_final is not None and texto_final.strip() != sugerida_original.strip()
            if texto_final is None:
                texto_final = sugerida_original
            if not texto_final:
                self._json({"ok": False,
                            "erro": "não há texto para enviar"}, 400); return

            try:
                import respostas_funil as rf
                por_id = {}
                try:
                    from sync_schools_crm import api, PROJECT_ID
                    res = api("GET",
                              f'/companies?filter=projetoId[eq]:"{PROJECT_ID}"&limit=300')
                    por_id = {c["id"]: c for c in
                              res.get("data", {}).get("companies", [])}
                except Exception:
                    pass
                canais = rf._enviar_aprovado(cid, por_id, pend, texto_final)
                resolver_escalonamento(cid, aprovado=True, texto_final=texto_final)

                aviso_validacao = None
                try:
                    from shadow_validacao import registrar_aprovacao
                    v = registrar_aprovacao(cid, editado=editado)
                    if v.get("_atingiu_agora"):
                        # Desligamento automático (decisão do Diego, 2026-12-02):
                        # 10 aprovações sem edição seguidas = shadow mode desliga
                        # sozinho (_shadow_ativo() em respostas_funil.py checa
                        # shadow_validacao.ja_desligou()). Isto é um AVISO, não
                        # um pedido de confirmação — nada espera resposta do Diego.
                        aviso_validacao = (
                            "Shadow mode do agente BANT desligado automaticamente: "
                            "10 respostas aprovadas sem edição seguidas. A partir "
                            "de agora o agente envia direto, sem passar pela fila "
                            "de aprovação — os gatilhos de risco continuam "
                            "escalando normalmente.")
                        try:
                            from escalonamento_wpp import notificar_diego
                            notificar_diego("__shadow_meta__", "Agente BANT",
                                           "validação concluída", aviso_validacao)
                        except Exception:
                            pass
                except Exception:
                    pass

                resp = {"ok": True, "enviado": bool(canais), "canais": canais}
                if aviso_validacao:
                    resp["aviso_validacao"] = aviso_validacao
                self._json(resp)
            except Exception as e:
                self._json({"ok": False, "erro": str(e)[:200]}, 500)
            return

        if rota == "/api/vocabulario":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                corpo = json.loads(self.rfile.read(n).decode() or "{}")
            except Exception:
                self._json({"ok": False, "erro": "payload inválido"}, 400); return
            termo = (corpo.get("termo") or "").strip().lower()
            if not termo:
                self._json({"ok": False, "erro": "termo obrigatório"}, 400); return
            vocab = carregar(VOCAB, {})
            item = vocab.get(termo)
            if item is None:
                self._json({"ok": False, "erro": f"termo '{termo}' não existe"}, 404); return
            for lista in ("positivo", "negativo_forte", "negativo_fraco"):
                if isinstance(corpo.get(lista), list):
                    limpos, vistos = [], set()
                    for t in corpo[lista]:
                        t = (t or "").strip().lower()
                        if t and t not in vistos:
                            vistos.add(t); limpos.append(t)
                    item[lista] = limpos
            item["_editado_em"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            item["_editado_por"] = "manual"
            vocab[termo] = item
            tmp = VOCAB.with_suffix(".tmp")
            tmp.write_text(json.dumps(vocab, ensure_ascii=False, indent=2, sort_keys=True))
            tmp.replace(VOCAB)
            self._json({"ok": True})
            return

        """Override manual: o usuário decide o veredito final de um lead."""
        if rota != "/api/override":
            self.send_response(404); self.end_headers(); return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            corpo = json.loads(self.rfile.read(n).decode() or "{}")
        except Exception:
            self._json({"ok": False, "erro": "payload inválido"}, 400); return

        handle = (corpo.get("handle") or "").strip().lower()
        veredito = (corpo.get("veredito") or "").strip().upper()
        if veredito not in ("ALVO", "FORA", "INCERTO"):
            self._json({"ok": False, "erro": "veredito inválido"}, 400); return

        prog = carregar(PROGRESSO, {})
        concluidos = prog.get("concluidos", {})
        alvo_id, alvo_reg = None, None
        for cid, v in concluidos.items():
            if (v.get("handle") or "").lower() == handle:
                alvo_id, alvo_reg = cid, v
                break
        if not alvo_reg:
            self._json({"ok": False, "erro": "lead não encontrado"}, 404); return

        antes = alvo_reg.get("veredito")
        alvo_reg["veredito"] = veredito
        alvo_reg["via"] = "manual"
        alvo_reg["motivo"] = f"decisão manual do usuário (era {antes})"
        alvo_reg["confianca"] = 1.0

        # grava no CRM de verdade
        status_crm = {"ALVO": "APROVADO", "FORA": "DESCARTADO",
                      "INCERTO": "REVISAR"}[veredito]
        ok_crm, erro_crm = True, None
        try:
            from sync_schools_crm import api
            from sync_schools_crm import PROJECT_ID as _pid
            atual = api("GET", f"/companies/{alvo_id}")
            anterior = (next(iter(atual.get("data", {}).values()), {}) or {}).get("observacoes") or ""
            nota = (f"[manual] {time.strftime('%d/%m/%Y %H:%M')}: "
                    f"usuário definiu {veredito} (antes: {antes})")
            obs = (anterior + "\n" + nota).strip() if anterior else nota
            api("PATCH", f"/companies/{alvo_id}",
                {"statusProspeccao": status_crm, "observacoes": obs[:1000]})
            alvo_reg["status_gravado"] = status_crm
        except Exception as e:
            ok_crm, erro_crm = False, str(e)[:120]

        tmp = PROGRESSO.with_suffix(".tmp")
        tmp.write_text(json.dumps(prog, ensure_ascii=False, indent=2))
        tmp.replace(PROGRESSO)

        self._json({"ok": ok_crm, "veredito": veredito, "status_crm": status_crm,
                    "erro": erro_crm})

    def _json(self, obj, code=200, extra_headers=None):
        corpo = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        for nome, valor in (extra_headers or []):
            self.send_header(nome, valor)
        self.end_headers()
        self.wfile.write(corpo)

    def log_message(self, *a):
        pass   # silencia o log de cada request


def main():
    ap = argparse.ArgumentParser(description="Dashboard de validação de leads")
    ap.add_argument("--porta", type=int, default=8099)
    args = ap.parse_args()
    if not PROGRESSO.exists():
        sys.exit(f"Sem progresso em {PROGRESSO}. Rode a validação antes.")
    # ThreadingHTTPServer: o navegador abre várias conexões e mantém
    # keep-alive; um servidor single-thread trava na primeira delas.
    srv = ThreadingHTTPServer(("127.0.0.1", args.porta), Handler)
    print(f"Dashboard em http://localhost:{args.porta}  (Ctrl+C para parar)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nencerrado.")


if __name__ == "__main__":
    main()
