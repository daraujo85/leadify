#!/usr/bin/env python3
"""
Monitor de respostas no Direct do Instagram (@devsyncoficial).

Duas camadas:
  1. `listar_threads_inbox()`  — lista as conversas da inbox (/direct/inbox/)
  2. `abrir_thread_e_extrair(x, y)` — abre UMA conversa e extrai o @handle do
     contato (link no cabeçalho) e o texto da última mensagem RECEBIDA
     (bolha do lado esquerdo da conversa)

DOM REAL DO INSTAGRAM (medido em 2026-11-27) — importante, porque o DOM
mudou e as suposições antigas quebraram:
  - As conversas NÃO são mais <a href="/direct/t/...">: são <div> com classes
    hashadas. A única forma de abrir uma conversa é CLIQUE na linha
    (evento trusted via CDP) e o browser navega para /direct/t/<id>/.
  - O cabeçalho da conversa tem <a href="/<handle>/"> — é daí que sai o
    @handle do contato (o nome exibido na inbox é o NOME DE EXIBIÇÃO, não o
    handle).
  - As bolhas de mensagem são div[dir="auto"]: as nossas ficam à DIREITA
    (left > centro da janela), as recebidas à ESQUERDA.
  - Conversa não lida mostra "N new messages" (UI em inglês) no preview.

REGRA OPERACIONAL (2026-11-27, dita pelo Diego): sempre abrir aba nova
(new_tab) e sempre fechar depois (close_tab). Nunca reaproveitar uma aba já
aberta no Chrome do usuário e nunca empurrar rotina em aba de outro app
(atenção: o app do SessionFlow também é Chrome — verificar antes).
"""
import argparse
import json
import os
import re
import sys
import time
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.sync_schools_crm import api, PROJECT_ID

# Regex de "não lida": a UI do Instagram mostra "N new messages" (inglês) ou
# "N novas mensagens" (pt) no lugar do preview da conversa não lida.
RE_NAO_LIDA = re.compile(r"(\d+)\s*(new messages?|novas mensagens?|mensagens? novas?)", re.I)

# Conta própria — nunca é o contato que respondeu.
try:
    import config_leadify
except ImportError:
    from scripts import config_leadify
CONTA_PROPRIA = config_leadify.conta_instagram()

# ── utilidades ──────────────────────────────────────────────────────────────

def normalizar(texto: str) -> str:
    """minúsculas, sem acento, só alfanumérico — para comparar nome de
    escola no CRM com nome de exibição do Instagram ("Educandário Miosotis"
    no CRM x "Educandário Miosótis" no Instagram)."""
    t = unicodedata.normalize("NFD", (texto or "").lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]", "", t)


def _rodar_harness(py_code: str, timeout: int = 240) -> dict:
    """Roda um script no browser-harness e devolve o JSON da última linha."""
    import subprocess
    try:
        p = subprocess.run(["browser-harness"], input=py_code, text=True,
                           capture_output=True, timeout=timeout)
    except Exception as e:
        return {"erro": f"browser-harness: {e}"}
    if p.returncode != 0:
        return {"erro": (p.stderr or "browser-harness falhou").strip()[:300]}
    for l in reversed((p.stdout or "").strip().split("\n")):
        l = l.strip()
        if l.startswith("{"):
            try:
                return json.loads(l)
            except Exception:
                continue
    return {"erro": "sem JSON de saída"}


# ── 1. listar as conversas da inbox ─────────────────────────────────────────

def listar_threads_inbox() -> list:
    """
    Abre a inbox numa ABA NOVA, extrai as linhas de conversa e fecha a aba.

    Devolve [{nome, preview, unread, x, y, altura}, ...] — `x`/`y` são o
    centro da linha, usados depois para abrir a conversa por clique.
    """
    py_code = r'''
import time, json
out = {"threads": [], "erro": None}
try:
    new_tab("https://www.instagram.com/direct/inbox/")
    wait_for_load()
    time.sleep(5)

    threads = js("""(() => {
        const folhas = Array.from(document.querySelectorAll('span')).filter(el => el.children.length === 0);
        const linhas = [];
        const vistos = new Set();
        for (const f of folhas) {
            const t = (f.innerText || '').trim();
            if (!t || t.length > 70) continue;
            if (t.startsWith('Você:')) continue;
            if (/^\\d+\\s*(s|d|h|m|min|hr|seg|dia|dias|hora|horas)\\b/i.test(t)) continue;
            if (t === 'Primary' || t === 'General' || t === 'Pedidos' || t === 'devsyncoficial') continue;
            let el = f, row = null;
            for (let i = 0; i < 8 && el; i++) {
                const it = (el.innerText || '').trim();
                const r = el.getBoundingClientRect();
                if (it.length > 25 && r.height > 18 && r.height < 170) { row = el; break; }
                el = el.parentElement;
            }
            if (!row) continue;
            if (vistos.has(row)) continue;
            vistos.add(row);
            const rr = row.getBoundingClientRect();
            const txt = (row.innerText || '').trim();
            linhas.push({
                nome: t,
                preview: txt.replace(/^\\s*[^\\n]*\\n?/, '').trim().slice(0, 300),
                texto_linha: txt.slice(0, 300),
                x: Math.round(rr.x + rr.width / 2),
                y: Math.round(rr.y + rr.height / 2),
                altura: Math.round(rr.height)
            });
        }
        return linhas;
    })()""")
    out['threads'] = threads or []
except Exception as e:
    out['erro'] = str(e)[:200]
finally:
    try: close_tab()
    except Exception: pass

print(json.dumps(out, ensure_ascii=False))
'''
    res = _rodar_harness(py_code)
    if res.get("erro"):
        print(f"⚠️  {res['erro']}", file=sys.stderr)
        return []
    threads = res.get("threads") or []
    for t in threads:
        t["unread"] = bool(RE_NAO_LIDA.search(t.get("texto_linha", "")))
    return threads


# ── 2. abrir uma conversa e extrair handle + texto ─────────────────────────

def abrir_thread_e_extrair(x: int, y: int) -> dict:
    """
    Abre a inbox numa ABA NOVA, clica na conversa na coordenada (x, y)
    (clique trusted via CDP — o React do Instagram ignora .click() sintético),
    extrai o @handle do cabeçalho e o texto da última mensagem RECEBIDA, e
    fecha a aba.

    Devolve {"handle": str|None, "texto": str, "mensagens": [...], "erro": str|None}
    """
    py_code = r'''
import time, json
out = {"handle": None, "texto": "", "mensagens": [], "erro": None}
try:
    new_tab("https://www.instagram.com/direct/inbox/")
    wait_for_load()
    time.sleep(5)

    cdp("Input.dispatchMouseEvent", type="mousePressed", x=X_IG, y=Y_IG, button="left", clickCount=1)
    cdp("Input.dispatchMouseEvent", type="mouseReleased", x=X_IG, y=Y_IG, button="left", clickCount=1)
    time.sleep(6)

    handle = js("""(() => {
        const CENTRO_MIN = window.innerWidth / 2;
        const candidatos = Array.from(document.querySelectorAll('a[href^="/"]'))
            .filter(a => {
                const r = a.getBoundingClientRect();
                return r.x > CENTRO_MIN && r.y < 90 && r.width > 0 && r.height > 0;
            })
            .map(a => a.getAttribute('href'))
            .filter(h => /^\\/[A-Za-z0-9._]+\\/$/.test(h || ''));
        for (const h of candidatos) {
            const limpo = h.replace(/^\\//, '').replace(/\\/$/, '');
            if (limpo && limpo.toLowerCase() !== CONTA_IG) return limpo;
        }
        return null;
    })()""")
    out['handle'] = handle

    msgs = js("""(() => {
        const centro = window.innerWidth / 2;
        const els = Array.from(document.querySelectorAll('div[dir="auto"]'));
        const vistos = new Set();
        const saida = [];
        for (const el of els) {
            const t = (el.innerText || '').trim();
            if (!t || t.length > 2000) continue;
            const r = el.getBoundingClientRect();
            if (r.width === 0 && r.height === 0) continue;
            const chave = t.slice(0, 60) + '|' + Math.round(r.left);
            if (vistos.has(chave)) continue;
            vistos.add(chave);
            saida.push({"texto": t, "left": Math.round(r.left), "top": Math.round(r.top),
                        "lado": r.left < centro ? "recebida" : "enviada"});
        }
        saida.sort((a, b) => (a.top - b.top) || (a.left - b.left));
        return saida;
    })()""")
    out['mensagens'] = msgs or []
    recebidas = [m for m in out['mensagens'] if m.get('lado') == 'recebida']
    # Só mensagem RECEBIDA vale. Sem fallback para a última bolha: ela seria
    # a NOSSA mensagem quando a escola ainda não respondeu, e aí o leitor
    # reportaria a própria mensagem como se fosse resposta do lead.
    if recebidas:
        out['texto'] = recebidas[-1]['texto']
except Exception as e:
    out['erro'] = str(e)[:300]
finally:
    try: close_tab()
    except Exception: pass

print(json.dumps(out, ensure_ascii=False))
'''
    py_code = py_code.replace("X_IG", str(int(x))).replace("Y_IG", str(int(y)))
    py_code = py_code.replace("CONTA_IG", json.dumps(CONTA_PROPRIA))
    return _rodar_harness(py_code)


# ── compatibilidade com o plano (Task 2) ────────────────────────────────────

def check_inbox_via_harness() -> list:
    """
    Compatibilidade: devolve [{preview, unread, nome, url}, ...].
    `url` vem vazio porque o Instagram não expõe mais o link da conversa
    na listagem — a conversa é aberta por clique (ver abrir_thread_e_extrair).
    """
    threads = listar_threads_inbox()
    return [{"url": "", "preview": t.get("texto_linha", ""), "unread": t.get("unread", False),
             "nome": t.get("nome", ""), "x": t.get("x"), "y": t.get("y")}
            for t in threads]


def extrair_handle_da_thread(url: str):
    """Handle do contato a partir de uma URL de conversa.
    Só funciona se a URL for /direct/t/<id>/ — navega direto e lê o cabeçalho."""
    py_code = r'''
import time, json
out = {"handle": None, "erro": None}
try:
    new_tab(URL_IG)
    wait_for_load()
    time.sleep(6)
    out['handle'] = js("""(() => {
        const centro = window.innerWidth / 2;
        const cands = Array.from(document.querySelectorAll('a[href^="/"]'))
            .filter(a => { const r = a.getBoundingClientRect(); return r.x > centro && r.y < 90; })
            .map(a => a.getAttribute('href'))
            .filter(h => /^\\/[A-Za-z0-9._]+\\/$/.test(h || ''));
        for (const h of cands) {
            const l = h.replace(/^\\//, '').replace(/\\/$/, '');
            if (l && l.toLowerCase() !== CONTA_IG) return l;
        }
        return null;
    })()""")
except Exception as e:
    out['erro'] = str(e)[:200]
finally:
    try: close_tab()
    except Exception: pass
print(json.dumps(out, ensure_ascii=False))
'''
    py_code = py_code.replace("URL_IG", json.dumps(url))
    py_code = py_code.replace("CONTA_IG", json.dumps(CONTA_PROPRIA))
    return _rodar_harness(py_code).get("handle")


# ── CLI ─────────────────────────────────────────────────────────────────────

def get_contacted_schools():
    filt = f'projetoId[eq]:"{PROJECT_ID}"'
    res = api("GET", f"/companies?filter={filt}&limit=100")
    companies = res.get("data", {}).get("companies", [])
    return {c["instagramContato"].lower(): c for c in companies if c.get("instagramContato") and c.get("statusProspeccao") == "CONTATO_FEITO"}


def main():
    parser = argparse.ArgumentParser(description="Monitor de respostas de Direct no Instagram")
    parser.add_argument("--dry-run", action="store_true", help="Apenas inspeciona sem alterar CRM")
    args = parser.parse_args()

    print("=== Monitor de Respostas de Directs (@devsyncoficial) ===")
    contacted = get_contacted_schools()
    print(f"Monitorando {len(contacted)} escolas aguardando resposta.")

    threads = listar_threads_inbox()
    print(f"Conversas na inbox: {len(threads)} "
          f"({sum(1 for t in threads if t.get('unread'))} não lidas)")

    nomes_conhecidos = {normalizar(c.get("name") or ""): ig for ig, c in contacted.items()}

    respostas_encontradas = 0
    for t in threads:
        handle = nomes_conhecidos.get(normalizar(t.get("nome", "")))
        if not handle and not t.get("unread"):
            continue
        dados = abrir_thread_e_extrair(t["x"], t["y"])
        texto = dados.get("texto") or ""
        if not texto:
            continue
        print(f"🔥 {t.get('nome')} (@{dados.get('handle') or handle or '?'}): {texto[:100]}")
        if handle and not args.dry_run:
            cid = contacted[handle]["id"]
            api("PATCH", f"/companies/{cid}", {
                "statusProspeccao": "RESPONDEU",
                "observacoes": f"RESPONDEU no Instagram em {time.strftime('%d/%m/%Y %H:%M')}: {texto[:160]}"
            })
            print("   ✅ Status atualizado no Twenty CRM para RESPONDEU")
        respostas_encontradas += 1

    if respostas_encontradas == 0:
        print("Nenhuma resposta nova de escola no momento.")


if __name__ == "__main__":
    main()
