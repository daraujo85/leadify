#!/usr/bin/env python3
"""
Motor de envio controlado de Directs no Instagram via browser-harness (Chrome autenticado).
Respeita limites estritos: máx 15 DMs/dia, intervalo de 180 a 300s entre disparos,
atualiza Twenty CRM para CONTATO_FEITO ou DM_INDISPONIVEL.
"""
import argparse
import json
import os
import random
import sys
import time
from pathlib import Path

# Adiciona o diretório atual ao path para importar sync_schools_crm
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.sync_schools_crm import PROJECT_ID, api, eh_cidade_hispana, listar_companies, listar_companys_elegiveis, status_elegivel
from scripts.selector_healer import registrar_falha_perfil, falhas_perfil

MAX_DAILY_SENDS = int(os.environ.get("IG_MAX_DAILY_SENDS_OVERRIDE") or 30)

# Campo do CRM que este sender usa (query estreita contra o rate limit)
CANAL_CRM = "instagramContato"

# Código de saída do sender — contrato com a fila (fila_contato.py).
# Sem isso a fila não distinguiria "enviou" de "não mandou nada" e
# marcava o canal como concluído mesmo com 0 envios (bug de 08/12/2026).
EXIT_OK = 0          # rodou: mandou >=1, ou não havia nada pendente
EXIT_BLOQUEADO = 3   # condição externa: teto diário / fora do horário
EXIT_FALHA = 4       # falha operacional: nada foi confirmado

MIN_DELAY_SECONDS = 180
MAX_DELAY_SECONDS = 300

# Quantas vezes o composer pode falhar sem o IG recusar a thread antes de o
# lead sair da fila do Instagram. 1 = qualquer falha (agressivo: um cold-start
# isolado marcaria o lead para sempre); 2 = dá uma segunda chance numa rodada
# seguinte. O 403 do create_group_thread NÃO usa este limiar — é recusa
# definitiva e marca na primeira.
COMPOSER_FALHAS_ATE_INDISPONIVEL = 2

# Horário comercial: evita atividade em horário suspeito (flag --fora-de-hora fura).
HORA_INICIO, HORA_FIM = 8, 23

# Estado persistente do disparo. Vive fora do CRM de propósito: se o CRM falhar,
# o teto diário ainda é respeitado.
STATE_FILE = Path(__file__).resolve().parent.parent / ".send-state.json"

# Estado de execução AO VIVO consumido pelo painel "Iniciar contato" do
# dashboard (mesmo padrão de email_direct_sender.py / whatsapp_direct_sender.py).
ESTADO_EXEC = Path(__file__).resolve().parent.parent / ".fila-contato-execucao.json"


def escrever_estado_exec(**campos):
    atual = {}
    try:
        if ESTADO_EXEC.exists():
            atual = json.loads(ESTADO_EXEC.read_text())
    except Exception:
        atual = {}
    atual.update(campos)
    atual["canal"] = "instagram"
    atual["atualizado_em"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    tmp = ESTADO_EXEC.with_suffix(".tmp")
    tmp.write_text(json.dumps(atual, ensure_ascii=False, indent=2))
    tmp.replace(ESTADO_EXEC)

COPY_TEMPLATE = """Olá, equipe {nome_escola}! Tudo bem?

Sou o Diego Araujo, diretor da DevSync aqui em Teresópolis e fundador da Garagem do Código.

Estamos abrindo parceria com escolas selecionadas da região para oferecer nossa trilha de Robótica, Front-End e Inteligência Artificial aos alunos — com custo zero para o colégio e 1 mês de turma piloto gratuita (incluindo acesso liberado ao nosso tutor inteligente EstudaJunto para reforço escolar).

Publicamos um vídeo rápido de 45 segundos aqui no nosso perfil explicando como funciona a parceria.

Se fizer sentido para a coordenação pedagógica, me chame direto no WhatsApp para tirar dúvidas e combinarmos o piloto:
https://wa.me/552120419478"""

# Mesma copy, em espanhol — usada quando a escola é de uma cidade
# hispanofalante (ver sync_schools_crm.eh_cidade_hispana).
COPY_TEMPLATE_ES = """¡Hola, equipo {nome_escola}! ¿Todo bien?

Soy Diego Araujo, director de DevSync en Teresópolis (Brasil) y fundador de Garagem do Código.

Estamos abriendo una alianza con escuelas seleccionadas de la región para ofrecer nuestra trilla de Robótica, Front-End e Inteligencia Artificial a los alumnos — sin costo para el colegio y 1 mes de curso piloto gratuito (incluyendo acceso liberado a nuestro tutor inteligente EstudaJunto para refuerzo escolar).

Publicamos un video rápido de 45 segundos en nuestro perfil explicando cómo funciona la alianza.

Si tiene sentido para la coordinación pedagógica, escríbame directo por WhatsApp para resolver dudas y coordinar el piloto:
https://wa.me/552120419478"""

def _hoje():
    return time.strftime("%Y-%m-%d")


def carregar_estado():
    """Lê o estado de envio. Estado corrompido/ausente = começa do zero."""
    if not STATE_FILE.exists():
        return {"dia": _hoje(), "enviados": [], "historico": {}}
    try:
        st = json.loads(STATE_FILE.read_text())
    except Exception:
        return {"dia": _hoje(), "enviados": [], "historico": {}}
    # virou o dia -> zera o contador diário, preserva o histórico
    if st.get("dia") != _hoje():
        st["dia"] = _hoje()
        st["enviados"] = []
    st.setdefault("enviados", [])
    st.setdefault("historico", {})
    return st


def salvar_estado(st):
    """Grava atômico (tmp + rename) para não corromper se o processo morrer."""
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2))
    tmp.replace(STATE_FILE)


def enviados_hoje(st):
    return len(st.get("enviados", []))


def pode_enviar(st, limite):
    """Bloqueia por teto diário e por horário comercial."""
    usados = enviados_hoje(st)
    if usados >= MAX_DAILY_SENDS:
        return False, f"teto diário atingido ({usados}/{MAX_DAILY_SENDS})"
    if usados >= limite:
        return False, f"limite desta rodada atingido ({limite})"
    hora = time.localtime().tm_hour
    if not (HORA_INICIO <= hora < HORA_FIM):
        return False, f"fora do horário comercial ({HORA_INICIO}h–{HORA_FIM}h; hora atual {hora}h)"
    return True, ""


def registrar_envio(st, cid, nome, ig):
    st["enviados"].append({
        "id": cid, "nome": nome, "ig": ig,
        "em": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })
    st["historico"][cid] = time.strftime("%Y-%m-%dT%H:%M:%S")
    salvar_estado(st)


def get_pending_schools(limit=5, st=None):
    # Busca escolas do projeto com instagramContato preenchido e sem contato_feito
    # Nota: no Twenty CRM, statusProspeccao pode ser nulo ou string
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

    # nunca reenviar para quem já foi contatado (mesmo que o CRM esteja dessincronizado)
    ja_enviados = set((st or {}).get("historico", {}).keys())

    pending = []
    for c in companies:
        ig = c.get("instagramContato")
        status = c.get("statusProspeccao")
        if c.get("id") in ja_enviados:
            continue
        # elegibilidade POR CANAL: o statusProspeccao e' compartilhado
        # entre os canais — um status de bloqueio de OUTRO canal nao
        # pode impedir este (bug de 09/12/2026: 3 leads com WhatsApp de
        # celular nunca foram tentados porque o Instagram tinha marcado
        # DM_INDISPONIVEL). CONTATO_INDICADO e lead quente: entra.
        if ig and status_elegivel(status, "instagram"):
            pending.append(c)
    return pending[:limit]



def ainda_elegivel(cid):
    """
    Reconsulta o CRM pra confirmar que o lead AINDA é elegível pra envio,
    bem antes do momento real do disparo — não confia na lista carregada no
    início da execução.

    Bug achado 2026-11-27: a lista de pendentes é montada 1x no início de
    uma rodada que pode durar mais de 1h (15 escolas, pausas de 3-5min
    entre cada). Se o Diego marca um lead como FORA no dashboard enquanto a
    rodada já está rodando, o envio acontecia mesmo assim — o código nunca
    olhava o CRM de novo até a próxima rodada. Ex real: "Templo Umbandista
    Escola de Vida" foi descartado manualmente e mesmo assim recebeu DM.
    """
    try:
        atual = api("GET", f"/companies/{cid}")
        dados = next(iter(atual.get("data", {}).values()), {}) or {}
        return status_elegivel(dados.get("statusProspeccao"), "instagram")
    except Exception:
        # Falha de rede/CRM: não bloqueia a execução por uma falha transitória,
        # mas também não é garantia — só o melhor esforço.
        return True

def format_copy(nome_escola, cidade=None):
    # Limpa sufixos comuns para ficar natural
    nome_limpo = nome_escola
    for prefix in ("Colégio e Curso ", "Colégio ", "Escola ", "Centro Educacional Infantil ",
                  "Centro Educacional ", "Colegio ", "Escuela ", "Centro Educativo "):
        if nome_limpo.startswith(prefix):
            nome_limpo = nome_limpo[len(prefix):]
            break
    template = COPY_TEMPLATE_ES if eh_cidade_hispana(cidade) else COPY_TEMPLATE
    return template.format(nome_escola=nome_limpo.strip())

def run_harness_script(py_code):
    import subprocess
    p = subprocess.run(
        ["browser-harness"],
        input=py_code,
        text=True,
        capture_output=True
    )
    if p.returncode != 0:
        raise RuntimeError(f"browser-harness error: {p.stderr.strip()}")
    return p.stdout.strip()

def send_direct_to_profile(instagram_handle, message_text, dry_run=False):
    """
    Fluxo determinístico com self-healing de seletor.

    Caminho feliz: usa o seletor salvo em .selectors.json (ou o padrão hardcoded).
    Se o seletor não casar, a IA é acionada UMA vez para nomear um seletor novo,
    que é salvo — e todas as execuções seguintes voltam a ser determinísticas.
    A IA nunca clica nem digita: só responde qual seletor CSS localiza o elemento.
    """
    from scripts.selector_healer import (
        carregar_seletores, BLOCO_BROWSER, SELECTORS_FILE, TEXTO_ESPERADO,
        HOOK_DETECTAR_THREAD)

    seletores = carregar_seletores()
    script = f'''
import time, json, os

handle = {json.dumps(instagram_handle)}
text_to_send = {json.dumps(message_text)}
dry_run = {dry_run!r}
SELECTORS_PATH = {json.dumps(str(SELECTORS_FILE))}
SEL = {json.dumps(seletores)}
TEXTO_ESPERADO = {json.dumps({k: list(v) for k, v in TEXTO_ESPERADO.items()}, ensure_ascii=False)}
HOOK_DETECTAR_THREAD = {json.dumps(HOOK_DETECTAR_THREAD)}

{BLOCO_BROWSER}

out = {{"success": False, "status": "INIT", "ia_chamada": False, "seletores_aprendidos": []}}

def marca_aprendido(passo):
    out["ia_chamada"] = True
    if passo not in out["seletores_aprendidos"]:
        out["seletores_aprendidos"].append(passo)

try:
    new_tab(f"https://www.instagram.com/{{handle}}/")
    wait_for_load()
    time.sleep(3)

    # 0. espia as chamadas de Direct ANTES de clicar em "Enviar mensagem".
    # O IG abre a thread com create_group_thread; quando esse POST volta 4xx,
    # o DM NÃO é entregável a este perfil (recusa do servidor, não seletor).
    # Sem esse sinal o sender confunde "o IG recusou" com "meu seletor está
    # errado" e reprocessa o lead todo dia, queimando tempo de teto.
    try:
        js(HOOK_DETECTAR_THREAD)
    except Exception:
        pass

    # 1. perfil existe? (determinístico — sem IA)
    not_found = js("""(() => {{
        const h2 = document.querySelector('h2');
        const t = h2 ? h2.innerText : '';
        return t.includes('Esta página não está disponível') || t.includes("Sorry, this page isn't available");
    }})()""")
    if not_found:
        out["status"] = "PERFIL_INEXISTENTE"
        print(json.dumps(out)); close_tab(); exit(0)

    # 2. seguir (opcional — ausência não é erro; opcional=True evita chamar IA
    # e corromper .selectors.json quando já seguimos o perfil)
    ok, sel, novo = _achar("botao_seguir", SEL, SELECTORS_PATH, timeout_ms=1000, opcional=True, handle=handle)
    if ok:
        _usar("botao_seguir", (ok, sel, novo))
        SEL["botao_seguir"] = sel
        if novo: marca_aprendido("botao_seguir")
        time.sleep(2)
    else:
        # perfil privado/banido ou já seguindo: segue o fluxo
        pass

    # 3. botão de mensagem (obrigatório)
    # O Instagram renderiza "Enviar mensagem" como <div> sem role/href/data-testid
    # (classes CSS geradas randomicamente a cada deploy) — nenhum seletor CSS
    # estável existe para ele, e o React dele ignora .click() sintético via JS
    # (evento "untrusted"). O texto e a posição (dentro do <header> do perfil)
    # SÃO estáveis, então: acha a posição por texto via JS, clica de verdade via
    # CDP (Input.dispatchMouseEvent, evento "trusted" como um clique real).
    def _coords_botao_msg():
        return js("""(() => {{
            const header = document.querySelector('header');
            if (!header) return null;
            const alvos = ['enviar mensagem', 'message'];
            const cands = Array.from(header.querySelectorAll('*')).filter(e => {{
                const t = (e.innerText || '').trim().toLowerCase();
                if (!alvos.includes(t)) return false;
                const r = e.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            }});
            if (!cands.length) return null;
            const el = cands.find(e => e.getAttribute('role') === 'button') || cands[cands.length - 1];
            const rect = el.getBoundingClientRect();
            return {{x: rect.x + rect.width / 2, y: rect.y + rect.height / 2}};
        }})()""")

    coords_msg = _coords_botao_msg()
    if not coords_msg:
        out["status"] = "DM_INDISPONIVEL"
        print(json.dumps(out)); close_tab(); exit(0)
    cdp("Input.dispatchMouseEvent", type="mousePressed",
        x=coords_msg["x"], y=coords_msg["y"], button="left", clickCount=1)
    cdp("Input.dispatchMouseEvent", type="mouseReleased",
        x=coords_msg["x"], y=coords_msg["y"], button="left", clickCount=1)
    time.sleep(3)  # dá tempo inicial da conversa abrir antes do polling

    # 4. modal de notificações (opcional — não chama IA quando ausente)
    ok, sel, novo = _achar("botao_agora_nao", SEL, SELECTORS_PATH, timeout_ms=1000, opcional=True, handle=handle)
    if ok:
        _usar("botao_agora_nao", (ok, sel, novo))
        SEL["botao_agora_nao"] = sel
        if novo: marca_aprendido("botao_agora_nao")
        time.sleep(1)

    # 5. composer (obrigatório — com polling de 8s e 2ª tentativa de clique no
    # botão "Enviar mensagem" para absorver cold-start do bundle Direct no [1/30])
    ok, sel, novo = _achar("composer", SEL, SELECTORS_PATH, timeout_ms=8000, handle=handle)
    if not ok:
        coords_retry = _coords_botao_msg()
        if coords_retry:
            cdp("Input.dispatchMouseEvent", type="mousePressed",
                x=coords_retry["x"], y=coords_retry["y"], button="left", clickCount=1)
            cdp("Input.dispatchMouseEvent", type="mouseReleased",
                x=coords_retry["x"], y=coords_retry["y"], button="left", clickCount=1)
            time.sleep(2)
            ok, sel, novo = _achar("composer", SEL, SELECTORS_PATH, timeout_ms=8000, handle=handle)
    if not ok or not _usar("composer", (ok, sel, novo)):
        # Antes de culpar o seletor, olha a rede: se o IG RECUSOU a thread
        # (4xx em create_group_thread), o DM não é entregável a este perfil
        # e re-tentar todo dia não muda nada. Nesse caso reporta
        # DM_INDISPONIVEL — status que o sincronizador do CRM já trata como
        # bloqueio SÓ do Instagram (o lead continua elegível a WhatsApp/e-mail).
        try:
            watch = js("window.__igWatch") or []
        except Exception:
            watch = []
        recusado = False
        for _it in watch:
            try:
                if "create_group_thread" in str(_it[0]) and int(_it[1]) >= 400:
                    recusado = True
                    break
            except Exception:
                continue
        if recusado:
            out["status"] = "DM_INDISPONIVEL"
            out["motivo"] = "create_group_thread recusou a thread (4xx)"
        else:
            out["status"] = "COMPOSER_NAO_ENCONTRADO"
            out["watch"] = watch
        print(json.dumps(out)); close_tab(); exit(0)
    SEL["composer"] = sel
    if novo: marca_aprendido("composer")

    # Clica via CDP no composer visível para garantir foco real no editor Lexical
    coords_comp = js("""(() => {{
        const sel = %s;
        for (const e of document.querySelectorAll(sel)) {{
            const r = e.getBoundingClientRect();
            if (r.width > 0 && r.height > 0) return {{x: r.x + r.width / 2, y: r.y + r.height / 2}};
        }}
        return null;
    }})()""" % json.dumps(sel))
    if coords_comp:
        cdp("Input.dispatchMouseEvent", type="mousePressed",
            x=coords_comp["x"], y=coords_comp["y"], button="left", clickCount=1)
        cdp("Input.dispatchMouseEvent", type="mouseReleased",
            x=coords_comp["x"], y=coords_comp["y"], button="left", clickCount=1)
        time.sleep(0.4)

    if dry_run:
        out["success"] = True
        out["status"] = "DRY_RUN_OK"
        print(json.dumps(out)); close_tab(); exit(0)

    # 6. digita e envia (sempre determinístico, nunca IA)
    cdp("Input.insertText", text=text_to_send)
    time.sleep(1)
    cdp("Input.dispatchKeyEvent", type="rawKeyDown", key="Enter", code="Enter", windowsVirtualKeyCode=13)
    cdp("Input.dispatchKeyEvent", type="keyUp", key="Enter", code="Enter", windowsVirtualKeyCode=13)
    time.sleep(2)

    out["success"] = True
    out["status"] = "ENVIADO"
    print(json.dumps(out))

except Exception as e:
    out["status"] = f"ERRO: {{str(e)}}"
    print(json.dumps(out))
finally:
    try: close_tab()
    except Exception: pass
'''
    res_str = run_harness_script(script)
    try:
        # Pega a última linha JSON
        lines = [l.strip() for l in res_str.split("\n") if l.strip().startswith("{")]
        return json.loads(lines[-1]) if lines else {"success": False, "status": res_str}
    except Exception as e:
        return {"success": False, "status": f"PARSE_ERROR: {res_str}"}

def main():
    parser = argparse.ArgumentParser(description="Envio controlado de Directs no Instagram")
    parser.add_argument("--limit", type=int, default=1, help="Quantidade máxima de DMs para enviar nesta rodada")
    parser.add_argument("--dry-run", action="store_true", help="Simula sem enviar a mensagem final")
    parser.add_argument("--fora-de-hora", action="store_true", help="Permite rodar fora da janela de envio (9h-23h)")
    args = parser.parse_args()

    import config_leadify
    print(f"=== Disparador de Directs Instagram (@{config_leadify.conta_instagram()}) ===")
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
        if motivo.startswith("fora do horário") and args.fora_de_hora:
            print(f"⚠️  {motivo} — prosseguindo por --fora-de-hora")

    print(f"Enviados hoje: {enviados_hoje(st)}/{MAX_DAILY_SENDS}")

    if not args.dry_run:
        # a conta logada no Chrome precisa ser a configurada pelo admin —
        # senão os DMs saem pelo perfil errado (21/12/2026)
        import conta_instagram
        r = conta_instagram.verificar()
        if not r.get("ok"):
            motivo = f"conta Instagram não confere — {r.get('dica') or r.get('status')}"
            print(f"🛑 {motivo}")
            escrever_estado_exec(rodando=False, fase="bloqueado", erro=motivo,
                                 etapa=None, lead=None, indice=0, total=0)
            return EXIT_FALHA
        print(f"  ✅ Conta Instagram confere: @{r.get('esperada')}")

    schools = get_pending_schools(limit=args.limit, st=st)
    if not schools:
        print("Nenhuma escola pendente encontrada no CRM.")
        escrever_estado_exec(rodando=False, fase="concluido", etapa=None, lead=None,
                             indice=0, total=0, ultimo=None)
        return EXIT_OK

    print(f"Encontradas {len(schools)} escolas para contato.")
    escrever_estado_exec(rodando=True, fase="processando", indice=0, total=len(schools),
                         lead=None, etapa="preparando envios", ultimo=None)

    ultimo_resultado = None
    enviados_confirmados = 0
    envios_tentados = 0
    for idx, school in enumerate(schools):
        # re-checa o teto a cada iteração (a rodada pode ser longa)
        if not args.dry_run:
            ok, motivo = pode_enviar(st, args.limit)
            if not ok and not (args.fora_de_hora and motivo.startswith("fora do horário")):
                print(f"\n🛑 Parando: {motivo}")
                escrever_estado_exec(rodando=False, fase="interrompido", erro=motivo,
                                     indice=idx, total=len(schools))
                break

        nome = school["name"]
        ig = school["instagramContato"]
        cid = school["id"]
        cidade = school.get("cidade")

        if not args.dry_run and not ainda_elegivel(cid):
            print(f"\n[{idx+1}/{len(schools)}] Pulando: {nome} (@{ig}) — status mudou no CRM durante a rodada (ex: marcado FORA).")
            ultimo_resultado = {"nome": nome, "ig": ig, "veredito": "PULADO_STATUS_MUDOU", "via": "instagram"}
            continue

        print(f"\n[{idx+1}/{len(schools)}] Processando: {nome} (@{ig})...")
        escrever_estado_exec(rodando=True, fase="processando", indice=idx + 1, total=len(schools),
                             lead={"nome": nome, "ig": ig}, etapa="abrindo perfil no Instagram",
                             ultimo=ultimo_resultado)
        msg = format_copy(nome, cidade)

        res = send_direct_to_profile(ig, msg, dry_run=args.dry_run)
        print(f"  Resultado: {res.get('status')}")

        agora = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        envios_tentados += 1
        if res.get("success"):
            enviados_confirmados += 1
            new_status = "CONTATO_FEITO" if not args.dry_run else "DRY_RUN_OK"
            if not args.dry_run:
                # registra ANTES do CRM: se o CRM falhar, o teto continua valendo
                registrar_envio(st, cid, nome, ig)
                # Atualiza Twenty CRM
                try:
                    api("PATCH", f"/companies/{cid}", {
                        "statusProspeccao": new_status,
                        "lastContactAt": agora,
                        "observacoes": f"Direct enviado via Instagram (@{ig}) em {time.strftime('%d/%m/%Y %H:%M')}"
                    })
                    print(f"  ✅ Twenty CRM atualizado: status={new_status}")
                except Exception as e:
                    # O ENVIO JÁ ACONTECEU (o lead foi contatado) — falhar
                    # só no registro do CRM não pode derrubar a rodada nem
                    # marcar o lead como não-contatado (bug de 09/12/2026:
                    # um 429 no PATCH matou o sender no meio da rodada).
                    print(f"  ⚠️ Envio feito, mas o CRM não atualizou: {str(e)[:120]}")
                    print(f"     (o envio está registrado no histórico local — o lead não será recontatado)")
                print(f"  📊 Enviados hoje: {enviados_hoje(st)}/{MAX_DAILY_SENDS}")
            else:
                print(f"  [DRY-RUN] Manteria status PENDENTE no CRM.")
            ultimo_resultado = {"nome": nome, "ig": ig, "veredito": "ENVIADO", "via": "instagram"}
        else:
            trecho = res.get("status") or "FALHOU"
            if trecho in ("DM_INDISPONIVEL", "PERFIL_INEXISTENTE"):
                if not args.dry_run:
                    try:
                        api("PATCH", f"/companies/{cid}", {
                            "statusProspeccao": trecho
                        })
                    except Exception as e:
                        # CRM fora do ar (5xx/530/tunel caiu) nao pode
                        # matar o sender no meio da rodada (bug de
                        # 09/12/2026: o PATCH do DM_INDISPONIVEL era o
                        # unico desprotegido e derrubou a rodada).
                        print(f"  ⚠️ Não conseguiu marcar {trecho} no CRM: {str(e)[:100]}")
                print(f"  ⚠️ Marcado como {trecho} no CRM.")
            elif trecho == "COMPOSER_NAO_ENCONTRADO":
                # O composer não abriu e o IG NÃO recusou a thread: é falha
                # de DOM/ambiente. Uma vez é acaso (cold start); repetir em
                # toda rodada só queima tempo de teto. Conta por perfil e,
                # a partir de COMPOSER_FALHAS_ATE_INDISPONIVEL, marca
                # DM_INDISPONIVEL no CRM — mesmo status que o sync já trata
                # como "não contatado, não retentável pelo Instagram", sem
                # tirar o lead de WhatsApp/e-mail.
                try:
                    n_falhas = registrar_falha_perfil(ig)
                except Exception:
                    n_falhas = 0
                print(f"  ⚠️ Composer não abriu (@{ig}), falha {n_falhas}/{COMPOSER_FALHAS_ATE_INDISPONIVEL} "
                      f"— não houve recusa do IG, provável seletor/ambiente.")
                if n_falhas >= COMPOSER_FALHAS_ATE_INDISPONIVEL:
                    if not args.dry_run:
                        try:
                            api("PATCH", f"/companies/{cid}", {
                                "statusProspeccao": "DM_INDISPONIVEL",
                                "observacoes": (f"Composer do Instagram não abriu após "
                                                f"{n_falhas} tentativas (@{ig}) — "
                                                f"não retentar pelo Instagram")
                            })
                        except Exception as e:
                            print(f"  ⚠️ Não conseguiu marcar DM_INDISPONIVEL no CRM: {str(e)[:100]}")
                    print(f"  ⛔ Após {n_falhas} falhas, lead sai da fila do Instagram (DM_INDISPONIVEL).")
                    trecho = "COMPOSER_NAO_ENCONTRADO_ESGOTADO"
            ultimo_resultado = {"nome": nome, "ig": ig, "veredito": trecho, "via": "instagram"}

        # Delay humano entre envios se houver mais de um e não for dry-run
        if idx < len(schools) - 1 and not args.dry_run:
            delay = random.randint(MIN_DELAY_SECONDS, MAX_DELAY_SECONDS)
            print(f"  ⏳ Pausa de segurança de {delay}s antes da próxima escola...")
            escrever_estado_exec(rodando=True, fase="processando", indice=idx + 1, total=len(schools),
                                 lead={"nome": nome, "ig": ig},
                                 etapa=f"pausa de segurança de {delay}s", ultimo=ultimo_resultado)
            time.sleep(delay)

    print(f"\nProcessamento concluído. Enviados hoje: {enviados_hoje(st)}/{MAX_DAILY_SENDS}")
    if enviados_hoje(st) >= MAX_DAILY_SENDS:
        print("🛑 Teto diário atingido — novas execuções hoje serão bloqueadas.")
    fase = "concluido" if (enviados_confirmados > 0 or envios_tentados == 0) else "erro"
    erro = None if fase == "concluido" else "nenhum envio confirmado nesta rodada"
    escrever_estado_exec(rodando=False, fase=fase, etapa=None, lead=None,
                         ultimo=ultimo_resultado, erro=erro)
    return EXIT_OK if fase == "concluido" else EXIT_FALHA

if __name__ == "__main__":
    sys.exit(main())
