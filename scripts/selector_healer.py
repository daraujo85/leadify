#!/usr/bin/env python3
"""
Self-healing de seletores DOM: quando um passo determinístico falha, a IA recebe o
DOM atual e devolve um SELETOR novo. Ela nunca clica, nunca digita, nunca decide
ação — só nomeia onde o elemento está.

O seletor aprendido é gravado em .selectors.json e usado nas execuções seguintes,
devolvendo o fluxo ao determinismo. Se o seletor salvo também falhar, aprende outro.

Segurança: a IA só recebe DOM (sem cookies, sem token, sem senha) e só responde
com um seletor CSS. Toda ação real continua no código determinístico.
"""
import json
import os
import re
import time
import urllib.request
from pathlib import Path

SELECTORS_FILE = Path(__file__).resolve().parent.parent / ".selectors.json"

ROUTER = os.environ.get("NINEROUTER_URL", "http://localhost:20128")
TOKEN = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
# Modelo local do Ollama (Mac). O lfm3 "pensante" devolve tudo em `reasoning`
# e deixa `content` vazio — por isso usamos a variante -nothink.
OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
MODELO_IA = os.environ.get("IA_FALLBACK_MODEL", "gemma3:4b")

# Seletores iniciais. A IA só os substitui quando param de funcionar.
# IMPORTANTE: precisam ser CSS puro (querySelector) — o browser-harness não
# entende ::-p-text() (sintaxe do Playwright). Para casar por texto, o código
# usa os seletores genéricos e o JS filtra por innerText.
PADRAO = {
    # passo: (descrição em linguagem natural, seletor CSS inicial)
    "botao_seguir": (
        "botão 'Seguir' (ou 'Follow') no perfil",
        'button, div[role="button"]'
    ),
    "botao_mensagem": (
        "botão 'Enviar mensagem' (ou 'Message') no perfil",
        'button, div[role="button"]'
    ),
    "botao_agora_nao": (
        "botão 'Agora não' (ou 'Not Now') que fecha o modal de notificações",
        'button, div[role="button"]'
    ),
    "composer": (
        "caixa de digitação da mensagem (contenteditable ou textarea), dentro da conversa aberta",
        'div[contenteditable="true"][role="textbox"], div[contenteditable="true"], textarea, div[role="textbox"]'
    ),
}

# Passos que precisam casar por TEXTO (o seletor CSS sozinho é genérico demais).
TEXTO_ESPERADO = {
    "botao_seguir": ("seguir", "follow"),
    "botao_mensagem": ("enviar mensagem", "message"),
    "botao_agora_nao": ("agora não", "agora nao", "not now"),
}

STATUS_PASSO = {
    "botao_seguir": "SEGUIR_NAO_ENCONTRADO",
    "botao_mensagem": "DM_INDISPONIVEL",
    "botao_agora_nao": None,          # opcional: ausência não é erro
    "composer": "COMPOSER_NAO_ENCONTRADO",
}


# ── estado dos seletores ────────────────────────────────────────────────────

def carregar_seletores():
    """Seletores salvos, com fallback ao padrão. Arquivo corrompido não derruba."""
    base = {k: v[1] for k, v in PADRAO.items()}
    if SELECTORS_FILE.exists():
        try:
            salvos = json.loads(SELECTORS_FILE.read_text())
            for k, v in salvos.items():
                if k in base and isinstance(v, str) and v.strip():
                    base[k] = v
        except Exception:
            pass
    return base


def salvar_selector(passo, seletor, motivo=""):
    """Grava o seletor aprendido sem apagar os outros."""
    atual = {}
    if SELECTORS_FILE.exists():
        try:
            atual = json.loads(SELECTORS_FILE.read_text())
        except Exception:
            atual = {}
    atual[passo] = seletor
    tmp = SELECTORS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(atual, ensure_ascii=False, indent=2))
    tmp.replace(SELECTORS_FILE)
    print(f"  🧠 seletor aprendido p/ '{passo}': {seletor}  ({motivo})")


def resetar_seletores():
    if SELECTORS_FILE.exists():
        SELECTORS_FILE.unlink()


# ── seletores por perfil ────────────────────────────────────────────────────
# O seletor global funciona em ~99% dos perfis. Nos que falham, o layout do
# chat é diferente e o seletor global não casa — reprocessar o lead todo dia
# não resolve nada (só queima tempo de teto).
#
# Guardar o seletor aprendido POR PERFIL resolve os dois lados:
#   (a) o perfil problemático passa a ter o seletor certo, usado ANTES do global;
#   (b) o seletor global NÃO é contaminado pelo layout de um perfil só (o global
#       é o fallback de todo mundo).
#
# Formato no .selectors.json (o topo continua sendo o global, para não quebrar
# o que já existe em disco):
#   {"composer": "<seletor global>",
#    "perfis": {"colegiocil": {"composer": "<seletor>", "falhas": 2}}}

def _chave_perfil(handle):
    """Chave normalizada do perfil (sem @, minúsculo)."""
    return (handle or "").strip().lower().lstrip("@")


def _ler_json_seletores():
    """Conteúdo do .selectors.json ({} se ausente/corrompido)."""
    if not SELECTORS_FILE.exists():
        return {}
    try:
        dados = json.loads(SELECTORS_FILE.read_text())
        return dados if isinstance(dados, dict) else {}
    except Exception:
        return {}


def carregar_seletores_perfil(handle):
    """Seletores aprendidos para UM perfil. {} se não houver."""
    chave = _chave_perfil(handle)
    if not chave:
        return {}
    perfis = _ler_json_seletores().get("perfis") or {}
    alvo = perfis.get(chave) if isinstance(perfis, dict) else None
    if not isinstance(alvo, dict):
        return {}
    return {k: v for k, v in alvo.items() if isinstance(v, str) and v.strip()}


def salvar_selector_perfil(handle, passo, seletor):
    """Grava o seletor aprendido para UM perfil, sem tocar no global."""
    chave = _chave_perfil(handle)
    if not chave or not seletor:
        return
    dados = _ler_json_seletores()
    perfis = dados.get("perfis")
    if not isinstance(perfis, dict):
        perfis = {}
    alvo = perfis.get(chave)
    if not isinstance(alvo, dict):
        alvo = {}
    alvo[passo] = seletor
    perfis[chave] = alvo
    dados["perfis"] = perfis
    tmp = SELECTORS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(dados, ensure_ascii=False, indent=2))
    tmp.replace(SELECTORS_FILE)


def registrar_falha_perfil(handle):
    """Conta mais uma falha de composer do perfil. Devolve o total.

    Chamado pelo sender quando o composer não é encontrado: a contagem
    diz quantas vezes o perfil já falhou, para o sender decidir se é hora de
    parar de reprocessar (e marcar o lead no CRM).
    """
    chave = _chave_perfil(handle)
    if not chave:
        return 0
    dados = _ler_json_seletores()
    perfis = dados.get("perfis")
    if not isinstance(perfis, dict):
        perfis = {}
    alvo = perfis.get(chave)
    if not isinstance(alvo, dict):
        alvo = {}
    alvo["falhas"] = int(alvo.get("falhas") or 0) + 1
    perfis[chave] = alvo
    dados["perfis"] = perfis
    tmp = SELECTORS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(dados, ensure_ascii=False, indent=2))
    tmp.replace(SELECTORS_FILE)
    return alvo["falhas"]


def falhas_perfil(handle):
    """Quantas vezes o perfil já falhou no composer."""
    chave = _chave_perfil(handle)
    alvo = (_ler_json_seletores().get("perfis") or {}).get(chave) or {}
    try:
        return int(alvo.get("falhas") or 0)
    except Exception:
        return 0


def decidir_status_sem_composer(watch):
    """Classifica a falha do composer a partir das chamadas observadas.

    `watch` é o que `HOOK_DETECTAR_THREAD` acumula em `window.__igWatch`:
    pares [url, http_status] das chamadas /direct_v2/ da página.

    - 4xx em create_group_thread  -> "DM_INDISPONIVEL"
      O Instagram RECUSOU abrir a conversa: o DM não pode ser entregue a este
      perfil. Re-tentar toda rodada não muda nada (só queima teto) e nenhum
      seletor conserta — é recusa do servidor.
    - qualquer outro caso         -> "COMPOSER_NAO_ENCONTRADO"
      A thread abriu (200) e o elemento não casou: problema de DOM, que o
      seletor por perfil pode recuperar.

    Esta é a versão canônica em Python da mesma decisão tomada dentro do
    script do browser-harness (que roda isolado e por isso repete a regra).
    """
    for item in watch or []:
        try:
            url, status = str(item[0]), int(item[1])
        except Exception:
            continue
        if "create_group_thread" in url and status >= 400:
            return "DM_INDISPONIVEL"
    return "COMPOSER_NAO_ENCONTRADO"


# Hook que observa as chamadas de Direct do Instagram (create_group_thread).
# Serve para distinguir "o IG RECUSOU a thread" (403 — o DM não pode ser
# entregue a este perfil) de "a thread abriu e o composer é que não casou"
# (200 — problema de seletor, recuperável com seletor por perfil).
# Sem essa distinção o sender trata os dois casos igual e reprocessa o lead
# todo dia, queimando tempo de teto sem chance de sucesso.
#
# É uma EXPRESSÃO (IIFE): o harness avalia em Runtime.evaluate, então roda
# no contexto da página sem depender de eval() (que o CSP do IG bloqueia).
# Guarda pares [url, status] em window.__igWatch.
HOOK_DETECTAR_THREAD = """
(function () {
  if (window.__igWatch) { return 0; }
  window.__igWatch = [];
  var push = function (u, s) {
    try {
      if (String(u).indexOf('/direct_v2/') >= 0) { window.__igWatch.push([String(u), s]); }
    } catch (e) {}
  };
  var of = window.fetch;
  if (typeof of === 'function') {
    window.fetch = function () {
      var args = arguments;
      var url = '';
      try { url = (args[0] && args[0].url) ? args[0].url : String(args[0]); } catch (e) {}
      var p = of.apply(this, args);
      return p.then(function (r) { push(url, r && r.status); return r; },
                   function (e) { push(url, 0); throw e; });
    };
  }
  var XO = XMLHttpRequest.prototype.open;
  var XS = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (m, u) {
    this.__igUrl = u;
    return XO.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function () {
    var xhr = this;
    xhr.addEventListener('load', function () { push(xhr.__igUrl, xhr.status); });
    return XS.apply(this, arguments);
  };
  return 1;
})()
"""


# ── IA como nomeadora de seletor ────────────────────────────────────────────

PROMPT = """Você recebe o HTML (resumido) de uma página do Instagram Web. Preciso de UM seletor CSS para localizar:

{alvo}

Responda APENAS com JSON, sem markdown, exatamente neste formato:
{{"seletor": "<seletor css>", "confianca": <0.0 a 1.0>, "motivo": "<curto>"}}

Regras:
- Use seletores CSS padrão (querySelector). Prefira atributos estáveis: [aria-label], [role], [href], [data-testid].
- NÃO use :has(), ::-p-text() nem pseudo-seletores não-padrão.
- Se não houver elemento correspondente no HTML, responda {{"seletor": null, "confianca": 0, "motivo": "não encontrado"}}.
- Um seletor só, que case com o elemento certo — não uma lista.

HTML:
{html}
"""


def _limpar_html(html, limite=14000):
    """Reduz o DOM ao que importa: tags com atributos, sem script/style/svg."""
    html = re.sub(r"<(script|style|svg)\b.*?</\1>", " ", html, flags=re.S | re.I)
    html = re.sub(r"<!--.*?-->", " ", html, flags=re.S)
    # mantém só tags de interação e seus atributos relevantes
    tags = re.findall(
        r"<(button|a|div|textarea|input)\b([^>]*)>", html, flags=re.I)
    uteis = []
    for tag, attrs in tags:
        attrs = re.sub(r'\s(class|style)="[^"]*"', "", attrs)  # classes são voláteis
        if len(attrs) > 400:
            attrs = attrs[:400]
        uteis.append(f"<{tag}{attrs}>")
    blob = "\n".join(uteis)
    return blob[:limite]


def perguntar_ia(passo, html, timeout=90):
    """Pede à IA um seletor. Devolve o seletor ou None. Nunca levanta exceção.

    Fala direto com o Ollama local (/api/chat), sem passar pelo gateway: uma
    chamada curta, sem token, sem cota e sem latência de rede.
    """
    alvo = PADRAO[passo][0]
    corpo = {
        "model": MODELO_IA,
        "messages": [{"role": "user",
                      "content": PROMPT.format(alvo=alvo, html=_limpar_html(html))}],
        "stream": False,
        "options": {"temperature": 0, "top_k": 1, "top_p": 0.1, "seed": 42,
                    "num_predict": 600},
    }
    req = urllib.request.Request(
        f"{OLLAMA}/api/chat",
        data=json.dumps(corpo).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", errors="ignore"))
        texto = (d.get("message") or {}).get("content") or ""
    except Exception as e:
        print(f"  ⚠️ IA local falhou ({passo}): {str(e)[:80]}")
        return None

    return _extrair_seletor(texto, passo)


def _extrair_seletor(texto, passo=""):
    """Valida a resposta da IA. Só aceita seletor CSS puro e com confiança mínima."""
    m = re.search(r'\{[^{}]*"seletor"[^{}]*\}', texto or "", re.S)
    if not m:
        if passo:
            print(f"  ⚠️ IA não devolveu JSON válido p/ '{passo}'")
        return None
    try:
        d = json.loads(m.group(0))
    except Exception:
        return None
    sel = d.get("seletor")
    if not sel or not isinstance(sel, str):
        return None
    sel = sel.strip()
    # rejeita o que não é seletor CSS puro
    if any(t in sel for t in (":-p-text", ":has(", "::", "xpath")):
        return None
    try:
        conf = float(d.get("confianca") or 0)
    except Exception:
        conf = 0
    if conf < 0.5:
        if passo:
            print(f"  ⚠️ IA sem confiança ({conf}) para '{passo}' — descartado")
        return None
    return sel


def _ler_sse(raw):
    """O gateway responde em SSE. Junta os deltas de conteúdo num texto só."""
    if not raw.lstrip().startswith("data:"):
        try:
            return json.loads(raw)["choices"][0]["message"]["content"]
        except Exception:
            return raw
    partes = []
    for linha in raw.splitlines():
        linha = linha.strip()
        if not linha.startswith("data:"):
            continue
        payload = linha[5:].strip()
        if payload in ("", "[DONE]"):
            continue
        try:
            d = json.loads(payload)
            delta = d["choices"][0].get("delta", {}).get("content")
            if delta:
                partes.append(delta)
        except Exception:
            continue
    return "".join(partes)


# ── código de self-healing injetado no browser-harness ──────────────────────

BLOCO_BROWSER = r'''
def _carregar_seletores(path_json):
    import json as _j
    try:
        dados = _j.loads(open(path_json).read())
    except Exception:
        dados = {}
    return dados


def _carregar_seletor_perfil(handle, passo, path_json):
    """Seletor já aprendido para ESTE perfil ("" se nunca foi aprendido)."""
    import json as _j
    try:
        dados = _j.loads(open(path_json).read())
    except Exception:
        return ""
    if not isinstance(dados, dict):
        return ""
    perfis = dados.get("perfis")
    if not isinstance(perfis, dict):
        return ""
    alvo = perfis.get(handle)
    if not isinstance(alvo, dict):
        return ""
    sel = alvo.get(passo)
    return sel if isinstance(sel, str) else ""

def _aprender(passo, motivo, path_json):
    """Pede um seletor novo via IA (9router, combo claude-tudao) e salva.
    Devolve seletor ou None.

    Antes usava Ollama local (gemma3:4b): ~40s por chamada, somando minutos
    por lead quando vários passos precisavam de fallback. O 9router responde
    em <1s (roteia pro modelo saudável do combo, normalmente Claude)."""
    import json as _j, urllib.request as _u, os as _os
    _seletores = _carregar_seletores(path_json)
    try:
        html = js("document.documentElement.outerHTML") or ""
    except Exception:
        return None
    alvo = {
        "botao_seguir": "botão para seguir o perfil, com texto 'Seguir' ou 'Follow'",
        "botao_mensagem": "botão para abrir a conversa de Direct, com texto 'Enviar mensagem' ou 'Message'",
        "botao_agora_nao": "botão que dispensa o modal de notificações, com texto 'Agora não' ou 'Not Now'",
        "composer": "caixa de digitação da mensagem (contenteditable ou textarea) da conversa aberta",
        }[passo]
    import re as _re
    html = _re.sub(r"<(script|style|svg)\b.*?</\1>", " ", html, flags=_re.S | _re.I)
    tags = _re.findall(r"<(button|a|div|textarea|input)\b([^>]*)>", html, flags=_re.I)
    uteis = []
    for tag, attrs in tags:
        attrs = _re.sub(r'\s(class|style)="[^"]*"', "", attrs)[:400]
        uteis.append("<%s%s>" % (tag, attrs))
    corpo_txt = "\n".join(uteis)[:14000]
    prompt = (
        'Você recebe HTML resumido do Instagram Web. Preciso de UM seletor CSS para localizar:\n\n'
        + alvo +
        '\n\nResponda APENAS JSON: {"seletor": "<css>", "confianca": <0-1>, "motivo": "<curto>"}'
        '\nUse CSS padrão. Prefira [aria-label], [role], [href], [data-testid].'
        '\nNão use :has(), ::-p-text() nem pseudo-seletores. Se não houver, seletor: null.'
        '\n\nHTML:\n' + corpo_txt)
    ninerouter_url = _os.environ.get("NINEROUTER_LOCAL_URL", "http://localhost:20128")
    ninerouter_token = _os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
    if not ninerouter_token:
        # ANTHROPIC_AUTH_TOKEN só existe em sessão shell interativa (~/.zshrc);
        # processos lançados por launchd (dash.py em produção) não herdam isso.
        try:
            from pathlib import Path as _P
            _arq = _P.home() / ".claude/secrets/9router-local.env"
            for _linha in _arq.read_text().splitlines():
                if _linha.startswith("NINEROUTER_LOCAL_TOKEN="):
                    ninerouter_token = _linha.split("=", 1)[1].strip().strip('"').strip("'")
                    break
        except Exception:
            pass
    modelo = _os.environ.get("IA_FALLBACK_MODEL", "claude-tudao")
    corpo = _j.dumps({"model": modelo,
                      "messages":[{"role":"user","content":prompt}],
                      "stream": False, "temperature": 0, "max_tokens": 300}).encode()
    try:
        req = _u.Request(ninerouter_url + "/v1/chat/completions",
                         data=corpo, method="POST",
                         headers={"Content-Type":"application/json",
                                  "Authorization": "Bearer " + ninerouter_token})
        with _u.urlopen(req, timeout=20) as r:
            d = _j.loads(r.read().decode("utf-8","ignore"))
        raw = ((d.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    except Exception:
        return None
    m = _re.search(r'\{[^{}]*"seletor"[^{}]*\}', raw, _re.S)
    if not m: return None
    try: d=_j.loads(m.group(0))
    except Exception: return None
    sel=d.get("seletor")
    if not sel or not isinstance(sel,str): return None
    sel=sel.strip()
    if any(t in sel for t in (":-p-text",":has(","::","xpath")): return None
    try:
        if float(d.get("confianca") or 0) < 0.5: return None
    except Exception: return None
    return sel


def _persistir_seletor(passo, sel, path_json):
    """Salva o seletor no disco APENAS após confirmar que ele casa no DOM."""
    import json as _j
    _seletores = _carregar_seletores(path_json)
    _seletores[passo] = sel
    try:
        open(path_json, "w").write(_j.dumps(_seletores, ensure_ascii=False, indent=2))
    except Exception:
        pass


def _persistir_seletor_perfil(handle, passo, sel, path_json):
    """Salva o seletor aprendido PARA UM PERFIL, sem tocar no global.

    O seletor global é o fallback de todo mundo; se um layout só de um perfil
    sobrescrever o global, os outros 99 perfis quebram. Por isso o aprendizado
    fica por perfil, e o perfil usa o seu seletor ANTES do global.
    """
    import json as _j
    try:
        _dados = _j.loads(open(path_json).read())
    except Exception:
        _dados = {}
    if not isinstance(_dados, dict):
        _dados = {}
    _perfis = _dados.get("perfis")
    if not isinstance(_perfis, dict):
        _perfis = {}
    _alvo = _perfis.get(handle)
    if not isinstance(_alvo, dict):
        _alvo = {}
    _alvo[passo] = sel
    _perfis[handle] = _alvo
    _dados["perfis"] = _perfis
    try:
        open(path_json, "w").write(_j.dumps(_dados, ensure_ascii=False, indent=2))
    except Exception:
        pass


_PADRAO_SEL = {
    "botao_seguir": 'button, div[role="button"]',
    "botao_mensagem": 'button, div[role="button"]',
    "botao_agora_nao": 'button, div[role="button"]',
    "composer": 'div[contenteditable="true"][role="textbox"], div[contenteditable="true"], textarea, div[role="textbox"]',
}


def _achar(passo, seletores, path_json, timeout_ms=6000, opcional=False, handle=None):
    """Procura o elemento com polling até timeout_ms: seletor do perfil ->
    seletor global salvo -> padrão -> IA.

    Com `handle`, o seletor específico do perfil é testado ANTES do global e o
    que a IA aprender é gravado POR PERFIL (não no global, que é fallback de
    todo mundo). Passos opcionais (ex: botao_seguir quando já segue,
    botao_agora_nao quando não há modal) não chamam IA nem sobrescrevem
    .selectors.json.
    """
    import time as _t
    textos = TEXTO_ESPERADO.get(passo)
    sel = seletores.get(passo)
    sel_padrao = _PADRAO_SEL.get(passo)
    sel_perfil = None
    if handle:
        sel_perfil = _carregar_seletor_perfil(handle, passo, path_json)
    candidatos = [s for s in (sel_perfil, sel, sel_padrao) if s]
    prazo = _t.time() + max(0.0, (timeout_ms or 0) / 1000.0)
    while True:
        for cand in candidatos:
            if _casa(cand, textos):
                return True, cand, False
        if _t.time() >= prazo:
            break
        _t.sleep(0.5)
    if opcional:
        return False, sel, False
    novo = _aprender(passo, "seletor nao casou", path_json)
    if novo and _casa(novo, textos):
        if handle:
            _persistir_seletor_perfil(handle, passo, novo, path_json)
        else:
            _persistir_seletor(passo, novo, path_json)
        return True, novo, True
    return False, sel, False


def _casa(sel, textos):
    """Testa o seletor no DOM. Se o passo exige texto, filtra por innerText."""
    js_txt = ""
    if textos:
        js_txt = """
        const alvos = %s;
        const t = (e.innerText || e.textContent || '').trim().toLowerCase();
        return alvos.some(a => t === a || t.indexOf(a) >= 0);
        """ % json.dumps(list(textos))
    else:
        js_txt = "return true;"
    return bool(_ev(sel, js_txt))


def _ev(sel, corpo_js):
    """Itera por TODOS os elementos visíveis que casam com `sel` (querySelectorAll).
    Antes usava querySelector (singular), que testava só o 1º <button> da página
    inteira e falhava sempre que havia outro botão antes no DOM."""
    import json as _j
    script = """(() => {
        const sel = %s;
        let els;
        try { els = Array.from(document.querySelectorAll(sel)); } catch(err) { return false; }
        if (!els.length) return false;
        const check = new Function('e', %s);
        for (const e of els) {
            const r = e.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) continue;
            try { if (check(e)) return true; } catch(err) {}
        }
        return false;
    })()""" % (_j.dumps(sel), _j.dumps(corpo_js))
    try:
        return js(script)
    except Exception:
        return False


def _usar(passo, info):
    """Executa a ação determinística usando o seletor (clicar ou focar)."""
    ok, sel, _aprendido = info
    if not ok or not sel:
        return False
    textos = TEXTO_ESPERADO.get(passo)
    foco = passo == "composer"
    acao = "e.click(); e.focus(); return true;" if foco else "e.click(); return true;"
    filtro = ""
    if textos:
        filtro = """
        const alvos = %s;
        const t = (e.innerText || e.textContent || '').trim().toLowerCase();
        if (!alvos.some(a => t === a || t.indexOf(a) >= 0)) return false;
        """ % json.dumps(list(textos))
    return bool(_ev(sel, filtro + acao))
'''


if __name__ == "__main__":
    import sys
    if "--reset" in sys.argv:
        resetar_seletores()
        print("seletores resetados")
    else:
        print(json.dumps(carregar_seletores(), ensure_ascii=False, indent=2))
