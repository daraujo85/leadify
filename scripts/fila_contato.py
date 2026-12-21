#!/usr/bin/env python3
"""
Módulo de Orquestração de Fila Serial Única de Contato (E-mail, Instagram e WhatsApp).

REGRAS ESTRITAS DE ARQUITETURA:
1. SERIALIZAÇÃO REAL: Disparos entre canais NUNCA rodam em paralelo (risco de
   bloqueio de IP/SMTP ou ban/shadowban de conta no Instagram). Cada canal
   executa isoladamente via subprocess bloqueante antes de iniciar o próximo.
2. TODOS OS CANAIS SÃO AUTOMÁTICOS E RESILIENTES (decisão do Diego,
   2026-11-26): e-mail, Instagram e WhatsApp seguem o mesmo padrão —
   tenta um lead, se falhar segue pro próximo, para sozinho ao bater o
   teto diário de cada canal (30/15/5). Nenhum canal fica travado
   esperando ação manual; o clique em "Iniciar contato" tem que resolver
   sozinho até completar o teto do dia ou esgotar os pendentes. WhatsApp
   usava fila de aprovação manual item a item antes dessa data — removida
   a pedido do Diego, que não roda mais sessão de Claude Code no meio do
   fluxo. A lógica de envio real do WhatsApp vive em
   scripts/whatsapp_direct_sender.py (mesmo padrão de email_direct_sender.py
   / ig_direct_sender.py).
3. ATUALIZAÇÃO NO CRM E ESTADO ATÔMICO: Gravação de estado persistente via
   arquivos temporários com rename atômico (.fila-contato-estado.json) e
   sincronização de status com o Twenty CRM (CONTATO_FEITO).
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any

# Garante acesso aos módulos de scripts e raiz do projeto
AQUI = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(AQUI))
sys.path.insert(0, str(AQUI / "scripts"))

try:
    from scripts.sync_schools_crm import api, PROJECT_ID, listar_companies, listar_companys_elegiveis
except ImportError:
    from sync_schools_crm import api, PROJECT_ID, listar_companies, listar_companys_elegiveis

# Arquivos de estado
STATE_FILE = AQUI / ".fila-contato-estado.json"
EMAIL_STATE_FILE = AQUI / ".email-send-state.json"
IG_STATE_FILE = AQUI / ".send-state.json"
WHATSAPP_STATE_FILE = AQUI / ".whatsapp-send-state.json"

# Estado ao vivo da etapa do funil (leitura de respostas + classificação +
# avanço), consumido pelo dashboard (mesmo padrão de .fila-contato-execucao.json
# dos 3 canais de envio, mas em arquivo separado — status_funil() em dash.py
# já lê .funil-execucao.json).
FUNIL_EXEC_FILE = AQUI / ".funil-execucao.json"


def escrever_estado_exec_funil(**campos) -> None:
    """Grava o estado ao vivo da etapa do funil (tmp + replace, mesmo padrão
    dos *_direct_sender.py)."""
    atual = {}
    try:
        if FUNIL_EXEC_FILE.exists():
            atual = json.loads(FUNIL_EXEC_FILE.read_text(encoding="utf-8"))
    except Exception:
        atual = {}
    atual.update(campos)
    atual["atualizado_em"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    tmp = FUNIL_EXEC_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(atual, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(FUNIL_EXEC_FILE)


# Controle em memória de thread e subprocesso ativo
_FILA_LOCK = threading.Lock()
_WORKER_THREAD: Optional[threading.Thread] = None
_THREAD_STOP_EVENT = threading.Event()
_SUBPROCESSO_ATUAL: Optional[subprocess.Popen] = None


def _hoje() -> str:
    return time.strftime("%Y-%m-%d")


# Tempo máximo sem o estado se mover antes de considerar a fila travada e
# destravar sozinha. Precisa ser maior que a maior pausa legítima entre
# disparos do Instagram (até 300s por mensagem) — 15min dá margem folgada.
FILA_TRAVADA_SEGUNDOS = 15 * 60


def carregar_estado() -> Dict[str, Any]:
    """
    Lê o estado da fila de contato (.fila-contato-estado.json).
    Se corrompido ou inexistente, inicializa estrutura vazia segura.

    Autocura: se "rodando" ficou True mas nem o processo filho (pid) nem a
    thread worker em memória estão vivos — típico de quando o servidor do
    dash foi reiniciado (deploy, crash, launchctl kickstart) no meio de uma
    execução — e o estado não se move há FILA_TRAVADA_SEGUNDOS, destrava
    sozinho. Sem isso o botão "Iniciar contato" fica desabilitado pra
    sempre, porque o front só olha "rodando" e nunca teria como saber que
    o processo de verdade já morreu.
    """
    if not STATE_FILE.exists():
        return _estado_padrao()
    try:
        st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return _estado_padrao()

    # Garante campos obrigatórios
    st.setdefault("rodando", False)
    st.setdefault("canal_atual", None)
    st.setdefault("pid", None)
    st.setdefault("fila_whatsapp_pendente", [])
    st.setdefault("historico", {})
    st.setdefault("iniciado_em", None)
    st.setdefault("atualizado_em", None)
    st.setdefault("canais_planejados", [])
    st.setdefault("canais_concluidos", [])
    st.setdefault("canais_bloqueados", {})
    st.setdefault("canais_com_erro", {})
    st.setdefault("erro", None)

    if st.get("rodando"):
        thread_viva = bool(_WORKER_THREAD and _WORKER_THREAD.is_alive())
        processo_vivo = _processo_vivo(st.get("pid"))
        if not thread_viva and not processo_vivo:
            parado_ha = None
            if st.get("atualizado_em"):
                try:
                    import datetime
                    t = datetime.datetime.strptime(st["atualizado_em"], "%Y-%m-%dT%H:%M:%S")
                    parado_ha = (datetime.datetime.now() - t).total_seconds()
                except Exception:
                    pass
            # sem atualizado_em pra comparar, ou já passou do limite: destrava
            if parado_ha is None or parado_ha > FILA_TRAVADA_SEGUNDOS:
                st["rodando"] = False
                st["canal_atual"] = None
                st["pid"] = None
                st["erro"] = ("Fila foi destravada automaticamente: processo anterior "
                              "não respondia mais (provável reinício do servidor).")
                salvar_estado(st)
    return st


def _estado_padrao() -> Dict[str, Any]:
    return {
        "rodando": False,
        "canal_atual": None,
        "pid": None,
        "fila_whatsapp_pendente": [],
        "historico": {},
        "iniciado_em": None,
        "atualizado_em": None,
        "canais_planejados": [],
        "canais_concluidos": [],
        "canais_bloqueados": {},
        "canais_com_erro": {},
        "erro": None,
    }


# ── resultado de um canal ─────────────────────────────────────────────
# Código de saída que os senders (email/ig/whatsapp_direct_sender.py)
# devolvem — contrato definido lá:
#   0 = rodou (mandou >=1, ou não havia nada pendente)
#   3 = bloqueado por condição externa (teto diário / fora do horário)
#   4 = falha operacional (sessão caiu, nenhum envio confirmado)
EXIT_OK = 0
EXIT_BLOQUEADO = 3
EXIT_FALHA = 4


def _classificar_resultado_canal(canal: str, returncode: Optional[int], motivo: str) -> Tuple[str, Optional[str]]:
    """Traduz o código de saída do sender em (status, motivo).

    BUG de 08/12/2026: antes o canal entrava em "canais_concluidos" SEMPRE
    que o subprocesso terminava — inclusive com ZERO envios (bloqueado por
    teto/horário, ou com a sessão do WhatsApp caída). O estado dizia que o
    contato tinha sido feito e a falha ficava invisível: o WhatsApp ficou
    12 dias sem enviar nada e o painel dizia "concluído".
    """
    if returncode == EXIT_OK:
        return "concluido", None
    if returncode == EXIT_BLOQUEADO:
        return "bloqueado", motivo or "bloqueado (teto/horário)"
    return "erro", motivo or f"sender terminou com código {returncode}"


def _ler_erro_execucao(canal: str) -> str:
    """Lê o motivo da falha no estado de execução que o sender escreve
    (.fila-contato-execucao.json) — é de onde sai a dica de remediação
    (ex: "cliente WPP não inicializado — reiniciar o worker no host")."""
    try:
        p = AQUI / ".fila-contato-execucao.json"
        if not p.exists():
            return ""
        dados = json.loads(p.read_text(encoding="utf-8"))
        if dados.get("canal") != canal:
            return ""
        return (dados.get("erro") or "").strip()
    except Exception:
        return ""


def salvar_estado(st: Dict[str, Any]) -> None:
    """
    Gravação atômica (tmp + replace) para prevenir corrupção em caso de kill/crash.
    """
    st["atualizado_em"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def _processo_vivo(pid: Optional[int]) -> bool:
    """Verifica se processo ainda existe no SO."""
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _matar_arvore(pid: Optional[int]) -> None:
    """
    Mata a árvore de processos inteira. start_new_session=True no Popen
    garante que o PID informado seja o líder do seu grupo.
    """
    if not pid or pid <= 0:
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except ProcessLookupError:
        pass
    except Exception:
        try:
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass


def _carregar_historico_externo(caminho_arquivo: Path) -> Dict[str, Any]:
    """Carrega com segurança o histórico de senders específicos (e-mail ou IG)."""
    if not caminho_arquivo.exists():
        return {}
    try:
        dados = json.loads(caminho_arquivo.read_text(encoding="utf-8"))
        return dados.get("historico", {})
    except Exception:
        return {}


def obter_historico_contatados_por_canal(st: Optional[Dict[str, Any]] = None) -> Dict[str, set]:
    """
    Retorna conjuntos de IDs contatados separados por canal:
    {"email": set(), "instagram": set(), "whatsapp": set(), "todos": set()}
    """
    if st is None:
        st = carregar_estado()

    email_hist = _carregar_historico_externo(EMAIL_STATE_FILE)
    ig_hist = _carregar_historico_externo(IG_STATE_FILE)
    wpp_hist = _carregar_historico_externo(WHATSAPP_STATE_FILE)

    email_ids = set(email_hist.keys())
    ig_ids = set(ig_hist.keys())
    wpp_ids = set(wpp_hist.keys())

    for cid, info in st.get("historico", {}).items():
        ch = info.get("canal") if isinstance(info, dict) else None
        if ch == "email":
            email_ids.add(cid)
        elif ch == "instagram":
            ig_ids.add(cid)
        elif ch == "whatsapp":
            wpp_ids.add(cid)

    todos = email_ids | ig_ids | wpp_ids | set(st.get("historico", {}).keys())
    return {
        "email": email_ids,
        "instagram": ig_ids,
        "whatsapp": wpp_ids,
        "todos": todos,
    }


# ── SELEÇÃO E CONTAGEM DE LEADS ──────────────────────────────────────────────

def contar_envios() -> Dict[str, Any]:
    """Quantos contatos JÁ foram feitos (histórico, por canal) e quantos
    ainda RESTAM para o primeiro contato.

    O contador do painel (pedido do Diego 09/12/2026) precisa dos dois
    números: os FEITOS (histórico consolidado dos 3 canais + o estado
    unificado da fila) e os RESTANTES (pendentes por canal, o que sobra
    depois do que já saiu).

    "Restantes" é o que a fila realmente tem para enviar agora — não é
    "total de empresas no CRM menos contatados", porque lead sem canal
    preenchido (ou já contatado em OUTRO canal) não entra na fila.
    """
    st = carregar_estado()
    hist = obter_historico_contatados_por_canal(st)
    pend = contar_pendentes()

    feitos_por_canal = {
        "email": len(hist["email"]),
        "instagram": len(hist["instagram"]),
        "whatsapp": len(hist["whatsapp"]),
    }
    # total de envios feitos (lead pode ter sido contatado em mais de um
    # canal — aí conta como 1 contato, não 2)
    contatos_unicos = len(hist["todos"])

    # o que ainda resta: pendente por canal. Um lead com os 3 canais
    # preenchidos aparece nos 3 — então o "restante total" é a soma
    # (são 3 envios possíveis), mas o total de PESSAS a contatar é
    # distinto; o painel mostra os dois.
    restante_por_canal = dict(pend)
    envios_restantes = sum(pend.values())

    return {
        "feitos_por_canal": feitos_por_canal,
        "feitos_total": sum(feitos_por_canal.values()),
        "contatos_unicos": contatos_unicos,
        "restante_por_canal": restante_por_canal,
        "envios_restantes": envios_restantes,
    }


def contar_pendentes() -> Dict[str, int]:
    """
    Conta quantos leads com veredito ALVO (statusProspeccao == 'APROVADO' no CRM)
    estão pendentes de contato para cada canal (email, instagram, whatsapp).
    Garante que só conta quem tem o dado do canal preenchido e ainda não foi
    contatado naquele canal nem no histórico geral.
    """
    # lista PAGINADA (limit=300 na API do Twenty devolve so os 200
    # primeiros — limit maior e ignorado; sem paginar a contagem ignorava
    # 2/3 do funil). O CACHE de 15min do listar_companies evita repetir a
    # varredura a cada contagem: o orcamento do CRM e ~100 registros/min
    # e a varredura das 843 empresas custa ~8,5 min de budget (bug de
    # 09/12/2026: o painel e a fila competiam pelo budget e os senders
    # tomavam 429 no meio da rodada).
    companies = []
    for canal in ("email", "instagram", "whatsapp"):
        # elegibilidade POR CANAL: o statusProspeccao e' compartilhado, e um
        # DM_INDISPONIVEL (artefato do Instagram) nao pode impedir o contato
        # por WhatsApp/e-mail (bug de 09/12/2026).
        for c in listar_companys_elegiveis(canal, PROJECT_ID):
            companies.append(c)

    st = carregar_estado()
    contatados = obter_historico_contatados_por_canal(st)

    pendentes = {"email": 0, "instagram": 0, "whatsapp": 0}

    for c in companies:
        status = (c.get("statusProspeccao") or "").strip().upper()
        # Apenas leads com veredito ALVO (APROVADO no CRM) entram no escopo
        if status != "APROVADO":
            continue

        cid = c.get("id")
        if not cid:
            continue

        email = (c.get("emailContato") or "").strip()
        ig = (c.get("instagramContato") or "").strip()
        whatsapp = (c.get("whatsappContato") or "").strip()

        # E-mail pendente
        if email and cid not in contatados["email"] and cid not in contatados["todos"]:
            pendentes["email"] += 1

        # Instagram pendente
        if ig and ig != "-" and cid not in contatados["instagram"] and cid not in contatados["todos"]:
            pendentes["instagram"] += 1

        # WhatsApp pendente — fixo BR (sem WhatsApp) e os já registrados em
        # sem_whatsapp pelo sender não contam (não serão retentados).
        if whatsapp and cid not in contatados["whatsapp"] and cid not in contatados["todos"]:
            sem_wpp = _wa_mod.carregar_estado().get("sem_whatsapp") or {}
            if cid not in sem_wpp and not _wa_mod.eh_fixo_br(whatsapp):
                pendentes["whatsapp"] += 1

    return pendentes


# ── ORQUESTRAÇÃO SERIAL DE DISPARO (EMAIL E INSTAGRAM) ──────────────────────

def _sincronizar_historico_apos_canal(canal: str) -> None:
    """Lê o histórico do sender finalizado e consolida no estado unificado."""
    st = carregar_estado()
    hist_unificado = st.setdefault("historico", {})

    if canal == "email":
        dados = _carregar_historico_externo(EMAIL_STATE_FILE)
        for cid, ts in dados.items():
            if cid not in hist_unificado:
                hist_unificado[cid] = {"canal": "email", "em": ts}
    elif canal == "instagram":
        dados = _carregar_historico_externo(IG_STATE_FILE)
        for cid, ts in dados.items():
            if cid not in hist_unificado:
                hist_unificado[cid] = {"canal": "instagram", "em": ts}
    elif canal == "whatsapp":
        dados = _carregar_historico_externo(WHATSAPP_STATE_FILE)
        for cid, ts in dados.items():
            if cid not in hist_unificado:
                hist_unificado[cid] = {"canal": "whatsapp", "em": ts}

    salvar_estado(st)


def _executar_fila_worker(canais: List[str], limite_por_canal: Dict[str, int]) -> None:
    """
    Função de trabalho em thread dedicada.
    Executa cada canal sequencialmente via subprocess bloqueante (wait).
    """
    global _SUBPROCESSO_ATUAL
    st = carregar_estado()
    st["rodando"] = True
    st["canal_atual"] = None
    st["pid"] = None
    st["iniciado_em"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    st["canais_planejados"] = canais
    st["canais_concluidos"] = []
    # chaves da rodada anterior não podem encostar na rodada nova: antes só
    # canais_concluidos era zerado e o painel mostrava erro/bloqueio velho
    # mesmo com todos os canais concluídos (achado 21/12/2026).
    st["canais_bloqueados"] = {}
    st["canais_com_erro"] = {}
    st["erro"] = None
    salvar_estado(st)

    try:
        for canal in canais:
            if _THREAD_STOP_EVENT.is_set():
                break

            limite = limite_por_canal.get(canal, 5)
            if canal == "email":
                script_path = AQUI / "scripts" / "email_direct_sender.py"
            elif canal == "instagram":
                script_path = AQUI / "scripts" / "ig_direct_sender.py"
            elif canal == "whatsapp":
                script_path = AQUI / "scripts" / "whatsapp_direct_sender.py"
            else:
                continue

            cmd = [sys.executable, "-u", str(script_path), "--limit", str(limite)]
            log_path = AQUI / f".fila-contato-{canal}.log"
            log_file = open(log_path, "a", encoding="utf-8", buffering=1)

            st = carregar_estado()
            st["canal_atual"] = canal
            salvar_estado(st)

            # Subprocesso em nova sessão de processo para permitir killpg
            proc = subprocess.Popen(
                cmd,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                cwd=str(AQUI),
                start_new_session=True,
            )
            _SUBPROCESSO_ATUAL = proc

            st = carregar_estado()
            st["pid"] = proc.pid
            salvar_estado(st)

            # Bloqueio síncrono DENTRO da thread até o término deste canal
            proc.wait()
            log_file.close()
            _SUBPROCESSO_ATUAL = None

            if _THREAD_STOP_EVENT.is_set():
                break

            _sincronizar_historico_apos_canal(canal)

            # Só entra em "concluídos" se o sender de fato rodou bem. Canal
            # que rodou mas não contatou ninguém (sessão caída, todos os
            # envios falharam) fica marcado como erro/bloqueado — com o
            # motivo — em vez de sumir como se tivesse dado certo.
            motivo = _ler_erro_execucao(canal)
            status_canal, motivo_final = _classificar_resultado_canal(
                canal, proc.returncode, motivo)

            st = carregar_estado()
            if status_canal == "concluido":
                st.setdefault("canais_concluidos", []).append(canal)
            elif status_canal == "bloqueado":
                st.setdefault("canais_bloqueados", {})[canal] = motivo_final
            else:
                st.setdefault("canais_com_erro", {})[canal] = motivo_final
                st["erro"] = f"{canal}: {motivo_final}"
            salvar_estado(st)

        # Depois de email/instagram/whatsapp terem rodado, lê respostas nos
        # 3 canais e avança o funil (classificação via LLM, troca de
        # contato, disparo automático pro novo indicado). Protegido por
        # try/except: uma falha aqui NUNCA derruba os envios que já
        # aconteceram acima — o funil é best-effort (ver design, Anti-goals).
        if not _THREAD_STOP_EVENT.is_set():
            try:
                import respostas_funil
                desde = st.get("iniciado_em")
                import time as _time
                desde_ts = _time.time() - 3 * 24 * 3600  # janela segura: 3 dias
                escrever_estado_exec_funil(rodando=True, fase="lendo_respostas")
                resumo = respostas_funil.processar_todos(desde_ts)
                escrever_estado_exec_funil(rodando=False, fase="concluido", resumo=resumo)
            except Exception as e:
                escrever_estado_exec_funil(rodando=False, fase="erro", erro=str(e)[:300])

    except Exception as e:
        st = carregar_estado()
        st["erro"] = str(e)
        salvar_estado(st)
    finally:
        _SUBPROCESSO_ATUAL = None
        st = carregar_estado()
        st["rodando"] = False
        st["canal_atual"] = None
        st["pid"] = None
        if _THREAD_STOP_EVENT.is_set():
            st["interrompido_em"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        else:
            st["finalizado_em"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        salvar_estado(st)


def iniciar_fila(canais: List[str], limite_por_canal: Optional[Dict[str, int]] = None) -> Tuple[bool, str]:
    """
    Inicia execução serial dos canais indicados (email, instagram e/ou
    whatsapp). Automático desde 2026-11-26: decisão explícita do Diego —
    antes WhatsApp exigia aprovação manual item a item; agora segue o mesmo
    padrão resiliente de email/Instagram (tenta, se falhar segue pro
    próximo, para sozinho no teto diário). Executa em background thread
    gerenciada, retornando imediatamente.
    """
    global _WORKER_THREAD
    limite_por_canal = limite_por_canal or {}

    canais_validos = [c.strip().lower() for c in canais if c.strip().lower() in ("email", "instagram", "whatsapp")]
    if not canais_validos:
        return False, "Nenhum canal válido informado (aceita 'email', 'instagram' e/ou 'whatsapp')."

    with _FILA_LOCK:
        st = carregar_estado()
        pid_atual = st.get("pid")

        # Verifica se já há fila ativa
        if st.get("rodando"):
            if pid_atual and _processo_vivo(pid_atual):
                return False, f"Já existe uma fila em execução (PID {pid_atual}, canal: {st.get('canal_atual')})."
            elif _WORKER_THREAD and _WORKER_THREAD.is_alive():
                return False, "Já existe uma thread de fila em execução."
            else:
                # Recupera de crash/morte abrupta anterior
                st["rodando"] = False
                st["pid"] = None
                st["canal_atual"] = None
                salvar_estado(st)

        _THREAD_STOP_EVENT.clear()
        _WORKER_THREAD = threading.Thread(
            target=_executar_fila_worker,
            args=(canais_validos, limite_por_canal),
            name="FilaContatoThread",
            daemon=True,
        )
        _WORKER_THREAD.start()

        return True, f"Fila iniciada com sucesso para os canais: {', '.join(canais_validos)}"


def parar_fila() -> Tuple[bool, str]:
    """
    Interrompe a fila ativa, mata a árvore de processos do canal atual e limpa estado.
    """
    global _SUBPROCESSO_ATUAL
    _THREAD_STOP_EVENT.set()

    st = carregar_estado()
    pid = st.get("pid")

    if _SUBPROCESSO_ATUAL and _SUBPROCESSO_ATUAL.poll() is None:
        _matar_arvore(_SUBPROCESSO_ATUAL.pid)
        _SUBPROCESSO_ATUAL = None
    elif pid:
        _matar_arvore(pid)

    st["rodando"] = False
    st["canal_atual"] = None
    st["pid"] = None
    st["interrompido_em"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    salvar_estado(st)

    return True, "Fila de contato interrompida com sucesso."


# ── CONTADOR DE WHATSAPP (AUTOMÁTICO DESDE 2026-11-26) ──────────────────────

def whatsapp_enviados_hoje(st: Optional[Dict[str, Any]] = None) -> int:
    """Quantidade de contatos via WhatsApp enviados no dia corrente — lê
    direto o estado do whatsapp_direct_sender.py (mesma fonte de verdade que
    email/Instagram usam), sem depender de fila de aprovação manual."""
    import whatsapp_direct_sender as wa
    wa_st = wa.carregar_estado()
    return wa.enviados_hoje(wa_st)


# Teto diário do WhatsApp — alias do valor real em whatsapp_direct_sender.py,
# pra não duplicar o número mágico (dash.py lê fila_contato.MAX_DAILY_WHATSAPP).
import whatsapp_direct_sender as _wa_mod
MAX_DAILY_WHATSAPP = _wa_mod.MAX_DAILY_SENDS


# ── CLI PARA INSPEÇÃO E TESTES ──────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Orquestrador Serial da Fila de Contato")
    parser.add_argument("--status", action="store_true", help="Mostra estado atual e pendências")
    parser.add_argument("--iniciar", nargs="+", help="Inicia canais: email, instagram e/ou whatsapp")
    parser.add_argument("--parar", action="store_true", help="Interrompe fila ativa")
    args = parser.parse_args()

    if args.parar:
        ok, msg = parar_fila()
        print(f"[{'OK' if ok else 'ERRO'}] {msg}")
        return

    if args.iniciar:
        ok, msg = iniciar_fila(args.iniciar)
        print(f"[{'OK' if ok else 'ERRO'}] {msg}")
        return

    # Padrão: exibe status
    st = carregar_estado()
    pendentes = contar_pendentes()
    print("=== Estado da Fila de Contato ===")
    print(f"Rodando: {st.get('rodando')} (Canal atual: {st.get('canal_atual')}, PID: {st.get('pid')})")
    print(f"Pendentes ALVO por canal: E-mail: {pendentes['email']} | Instagram: {pendentes['instagram']} | WhatsApp: {pendentes['whatsapp']}")
    print(f"WhatsApp enviados hoje: {whatsapp_enviados_hoje(st)}/{MAX_DAILY_WHATSAPP}")


if __name__ == "__main__":
    main()
