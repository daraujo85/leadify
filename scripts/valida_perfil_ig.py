#!/usr/bin/env python3
"""
Valida se um perfil do Instagram é realmente uma ESCOLA antes de entrar no CRM.

Motivo: o nome do perfil mente. `@nova_escola_friburgo` chama-se "Nova Escola
Friburgo" mas a bio diz "Artista-Tatuador/Terapeuta" e os posts são sobre tatuagem.
Uma DM para esse perfil é esforço perdido e queima reputação.

Estratégia: sinais determinísticos primeiro (custo zero), IA local só para os
casos ambíguos. Nada aqui envia mensagem — só classifica.

Vereditos:
  ESCOLA        — evidência forte de instituição de ensino
  PESSOAL       — perfil de pessoa física (tatuador, loja, etc.)
  INCERTO       — sinais conflitantes; IA decide, ou fica pendente
  INACESSIVEL   — perfil privado/inexistente/erro permanente
  TIMEOUT       — passou do limite de tempo; entra na fila de retentativa
"""
import json
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# ── Vocabulário ────────────────────────────────────────────────────────────
# O validador NÃO é específico de escola: recebe o alvo (nicho/segmento) e os
# termos que o caracterizam. Assim a mesma lógica serve para pizzaria, clínica,
# academia, petshop — qualquer segmento.
#
# O código não conhece nicho nenhum. O vocabulário vem de scripts/vocabulario.py,
# que gera as listas por IA para cada termo buscado e as guarda em cache.

TERMOS_TECH = ("tec", "inova", "robot", "biling", "bilingual", "steam", "maker",
               "digital", "programa", "computa", "code", "código", "codigo", "tech")


def obter_vocabulario(alvo=None, positivos=None, negativos=None, gerar=True, nomes=None):
    """Resolve o vocabulário do termo.

    Ordem: parâmetros explícitos > cache/vocabulário gerado por IA > nada.
    Não há lista de nicho no código: o vocabulário é dado, não programado.
    Se `nomes` for passado, aprende também os termos recorrentes dos nomes
    reais (ex: "colégio" aparece em 34 dos 72 leads).

    Devolve dict {"positivo", "negativo_forte", "negativo_fraco"}.
    """
    v = {"positivo": [], "negativo_forte": [], "negativo_fraco": []}

    if alvo:
        try:
            from scripts.vocabulario import obter as obter_vocab, carregar_cache
            if gerar:
                v = obter_vocab(alvo, silencioso=True, nomes=nomes)
            else:
                v = carregar_cache().get(alvo.lower(), v)
        except Exception:
            pass
        if not v.get("positivo") and not gerar:
            v = {"positivo": [alvo.lower()], "negativo_forte": [], "negativo_fraco": []}

    if positivos:
        v["positivo"] = list(positivos)
    if negativos:
        v["negativo_forte"] = list(negativos)
    return v


def contem_termo(texto_norm, termo):
    """Casa o termo como palavra (ou expressão) inteira, não no meio.

    Caso real: "cac" casava dentro de "educacional" e virava indício positivo.
    Termos de 1-3 letras (CEI, CEM) exigem limite de palavra para não casar
    dentro de "ceim" ou "cemitério".
    """
    if not termo:
        return False
    padrao = r"(?<![a-z0-9])" + re.escape(termo.strip()) + r"(?![a-z0-9])"
    return re.search(padrao, texto_norm) is not None


def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", s.lower())).strip()


CACHE_PERFIS = Path(__file__).resolve().parent.parent / ".cache-perfis.json"


def _cache_carregar():
    if CACHE_PERFIS.exists():
        try:
            return json.loads(CACHE_PERFIS.read_text())
        except Exception:
            return {}
    return {}


def _cache_salvar(c):
    tmp = CACHE_PERFIS.with_suffix(".tmp")
    tmp.write_text(json.dumps(c, ensure_ascii=False))
    tmp.replace(CACHE_PERFIS)


def ler_perfil(handle, timeout=90, usar_cache=False):
    """Abre o perfil no Chrome logado e devolve os sinais observáveis.

    Com usar_cache=True, reaproveita a leitura anterior. Isso permite rodar a
    validação em modos diferentes sobre os mesmos dados sem reabrir o navegador
    (e sem parecer atividade suspeita para o Instagram).
    """
    if usar_cache:
        c = _cache_carregar()
        h = (handle or "").lower()
        if h in c and c[h].get("bio") is not None:
            return c[h]
    script = f'''
import time, json
out = {{"handle": {json.dumps(handle)}, "erro": None}}
try:
    new_tab("https://www.instagram.com/{handle}/")
    wait_for_load()
    time.sleep(4.5)
    d = js("""(() => {{
      const body = document.body.innerText || '';
      const meta = document.querySelector('meta[property="og:description"]')
        ? document.querySelector('meta[property="og:description"]').content : '';
      const header = document.querySelector('header');
      const bio = header ? header.innerText : '';
      const h2 = document.querySelector('h2');
      const indisponivel = h2 ? /não está disponível|isn.t available/i.test(h2.innerText) : false;
      const privado = /Esta conta é privada|This account is private/i.test(body);
      // números: "1.234 seguidores", "567 seguindo", "89 posts"
      const num = (re) => {{ const m = body.match(re); return m ? parseInt(m[1].replace(/[.,]/g,'')) : null; }};
      const seguidores = num(/([\\d.,]+)\\s*(?:seguidores|followers)/i);
      const seguindo = num(/([\\d.,]+)\\s*(?:seguindo|following)/i);
      const posts = num(/([\\d.,]+)\\s*(?:posts|publica)/i);
      const alt = Array.from(document.querySelectorAll('main img'))
        .map(i => i.alt || '').filter(Boolean).slice(0, 8).join(' | ').slice(0, 600);
      return {{indisponivel, privado, bio: bio.slice(0, 500), meta: meta.slice(0, 300),
              seguidores, seguindo, posts, alt}};
    }})()""")
    out.update(d or {{}})
except Exception as e:
    out["erro"] = str(e)[:150]
finally:
    try: close_tab()
    except Exception: pass
print(json.dumps(out, ensure_ascii=False))
'''
    try:
        p = subprocess.run(["browser-harness"], input=script, text=True,
                           capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        # TIMEOUT é recuperável: pode ser lentidão de rede, não perfil inválido.
        # Distinguir de INACESSIVEL importa porque o timeout entra na fila de
        # retentativa, enquanto INACESSIVEL não.
        return {"handle": handle, "timeout": True, "erro": f"timeout após {timeout}s"}
    for ln in reversed(p.stdout.strip().splitlines()):
        ln = ln.strip()
        if ln.startswith("{"):
            try:
                res = json.loads(ln)
                # Página em branco não é perfil sem bio: é carregamento falho.
                # Tratar como TIMEOUT evita descartar escola real por lentidão.
                sem_conteudo = (not (res.get("bio") or "").strip()
                                and not (res.get("meta") or "").strip()
                                and res.get("seguidores") is None
                                and not res.get("indisponivel")
                                and not res.get("privado"))
                if sem_conteudo:
                    return {"handle": handle, "timeout": True,
                            "erro": "página não carregou (sem bio/meta/contadores)"}
                if usar_cache and not res.get("erro"):
                    c = _cache_carregar()
                    c[(handle or "").lower()] = res
                    _cache_salvar(c)
                return res
            except Exception:
                continue
    return {"handle": handle, "erro": p.stderr.strip()[:150] or "sem resposta do harness"}


def perfil_particular(perfil):
    """Texto observável do perfil. NÃO inclui o nome/handle de propósito:
    é justamente o nome que engana ('Nova Escola Friburgo' = tatuador)."""
    return norm(" ".join(filter(None, [
        perfil.get("bio"), perfil.get("meta"), perfil.get("alt"),
    ])))


def eh_mesma_instituicao(nome_crm, perfil):
    """Confere se o perfil encontrado é DAQUELA instituição, não só 'uma do ramo'.

    Caso real que motivou isto: 'CK Petrópolis - Colégio Koeler' recebeu o
    Instagram @hillsboroonlineacademy no enriquecimento. O perfil é de uma
    instituição (então passa no teste de ramo), mas é a errada — mandar DM
    seria abordar um terceiro que não tem nada a ver.

    Compara tokens distintivos do nome do CRM contra o texto do perfil.
    Devolve True (parece a mesma), False (claramente outra) ou None (sem sinal).
    """
    if not nome_crm:
        return None
    # Palavras que todo nome empresarial tem e que, portanto, não distinguem
    # uma instituição de outra. Puramente estrutural — não descreve nicho.
    STOP = {"centro", "educacional", "instituto", "curso", "grupo", "rede",
            "unidade", "filial", "matriz", "e", "de", "da", "do", "dos", "das",
            "em", "the", "school", "company"}
    tokens = [t for t in norm(nome_crm).split() if len(t) > 3 and t not in STOP]
    if not tokens:
        return None

    blob = norm(" ".join(filter(None, [
        perfil.get("bio"), perfil.get("meta"), perfil.get("alt"),
        perfil.get("nome_painel"),
    ])))
    if not blob.strip():
        return None

    presentes = [t for t in tokens if t in blob]
    if presentes:
        return True
    # nenhum token distintivo do nome apareceu no perfil: suspeito
    return False


def classificar(perfil, positivos=None, negativos=None, alvo="alvo", nomes=None):
    """Heurística determinística. Devolve (veredito, motivo, confianca).

    Os termos vêm de fora (parâmetros). Nenhum nicho é fixado no código.
    Vereditos: ALVO / FORA / INCERTO / INACESSIVEL.
    """
    if perfil.get("timeout"):
        return "TIMEOUT", "perfil demorou além do limite — tentar de novo", 0
    if perfil.get("erro"):
        return "INACESSIVEL", f"erro: {perfil['erro'][:60]}", 0
    if perfil.get("indisponivel"):
        return "INACESSIVEL", "perfil não existe ou foi removido", 0.95
    if perfil.get("privado"):
        return "INCERTO", "perfil privado, conteúdo invisível", 0

    vocab = obter_vocabulario(alvo, positivos, negativos, nomes=nomes)
    pos = vocab.get("positivo") or []
    neg_forte = vocab.get("negativo_forte") or []
    neg_fraco = vocab.get("negativo_fraco") or []
    texto = perfil_particular(perfil)
    seg = perfil.get("seguidores")
    segdo = perfil.get("seguindo")
    posts = perfil.get("posts")

    achados_sim = [t for t in pos if contem_termo(texto, t)]
    achados_fortes = [t for t in neg_forte if contem_termo(texto, t)]
    achados_fracos = [t for t in neg_fraco if contem_termo(texto, t)]

    # 1. O que a bio DECLARA vence indício fraco do nome.
    #    Ninguém escreve "Artista-Tatuador" na bio de um colégio.
    #    Exige 3+ sinais positivos para contestar um negativo explícito.
    if achados_fortes:
        if len(achados_sim) >= 3 and len(achados_fortes) == 1:
            return "INCERTO", f"sinais mistos: {achados_fortes[0]} / {', '.join(achados_sim[:2])}", 0.3
        return "FORA", f"bio declara {', '.join(achados_fortes[:3])}", 0.9

    # negativos fracos: só derrubam se houver 2+ e nenhum sinal positivo
    if len(achados_fracos) >= 2 and not achados_sim:
        return "FORA", f"bio sugere outro ramo ({', '.join(achados_fracos[:3])})", 0.7

    # 2. Evidência positiva pela bio
    if len(achados_sim) >= 2:
        return "ALVO", f"bio menciona {', '.join(achados_sim[:3])}", 0.85

    # 3. Sinais estruturais: segue muito mais do que é seguido, com pouco
    #    conteúdo, é padrão de perfil pessoal ou abandonado.
    if isinstance(seg, int) and isinstance(segdo, int):
        if seg > 0 and segdo > seg * 3 and (posts or 0) < 15:
            return "FORA", f"segue {segdo} / é seguido por {seg} com {posts} posts", 0.75
        if 0 < seg < 60 and (posts or 0) < 10:
            return "INCERTO", f"perfil pequeno ({seg} seguidores, {posts} posts)", 0.1

    if achados_sim:
        return "INCERTO", f"só um indício: {achados_sim[0]}", 0.2

    return "INCERTO", "nenhum sinal na bio ou nos posts", 0


def validar_com_ia(perfil, alvo="alvo", modelo="qwen2.5:7b-instruct", contexto=""):
    """Segunda opinião para casos ambíguos. Temperatura baixa, JSON estrito.

    O `alvo` e o `contexto` vêm de fora — a função não conhece nicho nenhum.
    """
    import urllib.request
    texto = perfil_particular(perfil)[:1500]
    explicacao = f" ({contexto})" if contexto else ""
    prompt = (
        f"Voce classifica perfis do Instagram. Decida se o perfil abaixo e de "
        f"'{alvo}'{explicacao} ou de outra coisa.\n\n"
        "Responda APENAS JSON: {\"tipo\":\"alvo\"|\"fora\",\"confianca\":<0-1>}\n"
        "Use apenas o texto fornecido. Sem evidencia -> confianca baixa.\n\n"
        f"TEXTO DO PERFIL:\n{texto}"
    )
    corpo = json.dumps({
        "model": modelo,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        # think=False: sem isso, modelos de raciocínio (qwen3, lfm3) gastam todo
        # o orçamento em `thinking` e devolvem `content` vazio.
        "think": False,
        "options": {"temperature": 0, "top_k": 1, "top_p": 0.1,
                    "seed": 42, "num_predict": 300},
    }).encode()
    req = urllib.request.Request("http://127.0.0.1:11434/api/chat", data=corpo,
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            d = json.loads(r.read().decode())
        txt = (d.get("message") or {}).get("content") or ""
        m = re.search(r'\{[^{}]*"tipo"[^{}]*\}', txt, re.S)
        if not m:
            return None, 0
        o = json.loads(m.group(0))
        conf = float(o.get("confianca") or 0)
        if conf < 0.6:
            return None, conf
        return ("ALVO" if o.get("tipo") == "alvo" else "FORA"), conf
    except Exception:
        return None, 0


def validar_handle(handle, alvo="alvo", usar_ia=True,
                   positivos=None, negativos=None, modelo="qwen2.5:7b-instruct",
                   contexto="", usar_jev=True, nome_crm=None, usar_heuristica=True,
                   nomes_contexto=None, usar_embeddings=False, usar_cache=False):
    """Cascata de validação, do mais barato para o mais caro.

    Estágio 1 — JEV/TypeSafe: ~1,5s, sem cota local. Decide se a confiança
                passar de CONFIANCA_MINIMA (0,85).
    Estágio 2 — heurística local: termos declarados na bio. Custo zero.
    Estágio 3 — modelo local (Ollama): 40-60s. Só para o resíduo ambíguo.

    Se `nome_crm` for passado, valida também se o perfil é DAQUELA instituição
    (não apenas "uma instituição"). Handle errado vindo do enriquecimento é
    pego aqui e vira INCERTO, nunca APROVADO.
    """
    perfil = ler_perfil(handle, usar_cache=usar_cache)
    resultado = None

    # Falhas de acesso não valem gastar cascata: resolvem-se aqui.
    if perfil.get("timeout") or perfil.get("erro") or \
            perfil.get("indisponivel") or perfil.get("privado"):
        veredito, motivo, conf = classificar(perfil, positivos, negativos, alvo,
                                         nomes=nomes_contexto)
        return _montar(handle, alvo, veredito, motivo, conf, "acesso", perfil)

    texto = perfil_particular(perfil)

    # ── Estágio 1: JEV ────────────────────────────────────────────────────
    if usar_jev:
        try:
            from scripts.jev_classifier import classificar_jit, CONFIANCA_MINIMA
            j = classificar_jit(alvo, texto, contexto=contexto)
            if j and j["confianca"] >= CONFIANCA_MINIMA:
                prob = j.get("probabilidades") or {}
                # probabilidades em escala 0-100, como o resto da interface
                detalhe = ", ".join(f"{k}={round(float(v) * 100)}" for k, v in prob.items())
                r = _montar(handle, alvo, j["veredito"],
                            f"JEV confiante ({detalhe})", j["confianca"], "jev", perfil)
                return _aplicar_identidade(r, nome_crm, perfil)
            resultado = j  # guarda para registrar por que não decidiu
        except Exception:
            resultado = None

    # ── Estágio 2: heurística local (opcional) ────────────────────────────
    veredito, motivo, conf = classificar(perfil, positivos, negativos, alvo,
                                         nomes=nomes_contexto)
    if usar_heuristica and veredito in ("ALVO", "FORA") and conf >= 0.7:
        sufixo = " (JEV discordou/omisso)" if resultado else ""
        r = _montar(handle, alvo, veredito, motivo + sufixo, conf, "heuristica", perfil)
        return _aplicar_identidade(r, nome_crm, perfil)

    # ── Estágio 2b: embeddings (opcional, ~0.2s) ──────────────────────────
    # Decide só quando a similaridade é clara; a zona cinzenta segue adiante.
    sim_emb = None
    if usar_embeddings:
        try:
            from scripts.embeddings import decidir as decidir_emb
            vocab_emb = obter_vocabulario(alvo, positivos, negativos,
                                          nomes=nomes_contexto)
            v_emb, sim_emb = decidir_emb(texto, vocab_emb)
            if v_emb:
                r = _montar(handle, alvo, v_emb,
                            f"embeddings bge-m3 (similaridade {sim_emb})",
                            min(0.95, 0.6 + (sim_emb or 0) * 0.5), "embeddings", perfil)
                return _aplicar_identidade(r, nome_crm, perfil)
        except Exception:
            sim_emb = None

    # ── Estágio 3: modelo local ───────────────────────────────────────────
    if usar_ia:
        v2, c2 = validar_com_ia(perfil, alvo=alvo, modelo=modelo, contexto=contexto)
        if v2 and c2 >= 0.6:
            r = _montar(handle, alvo, v2,
                        f"modelo local {modelo} (heurística: {motivo})",
                        c2, f"ia:{modelo}", perfil)
            return _aplicar_identidade(r, nome_crm, perfil)

    # Nada decidiu com confiança
    via_final = "heuristica" if usar_heuristica else "indefinido"
    r = _montar(handle, alvo, "INCERTO", motivo, conf, via_final, perfil)
    return _aplicar_identidade(r, nome_crm, perfil)


def _aplicar_identidade(res, nome_crm, perfil):
    """Rebaixa ALVO para INCERTO quando o perfil não parece ser daquela instituição."""
    if res["veredito"] != "ALVO" or not nome_crm:
        return res
    mesma = eh_mesma_instituicao(nome_crm, perfil)
    if mesma is False:
        res["veredito"] = "INCERTO"
        res["confianca"] = min(res["confianca"], 0.45)
        res["motivo"] = (f"é do ramo, mas não parece ser '{nome_crm[:40]}' — "
                         f"handle possivelmente errado")
        res["usar_dm"] = False
        res["identidade_ok"] = False
    elif mesma is True:
        res["identidade_ok"] = True
    return res


def _montar(handle, alvo, veredito, motivo, conf, via, perfil):
    return {
        "handle": handle,
        "alvo": alvo,
        "veredito": veredito,
        "motivo": motivo,
        "confianca": round(float(conf or 0), 2),
        "via": via,
        "seguidores": perfil.get("seguidores"),
        "seguindo": perfil.get("seguindo"),
        "posts": perfil.get("posts"),
        "bio": (perfil.get("bio") or "")[:200],
        "usar_dm": veredito == "ALVO" and float(conf or 0) >= 0.7,
    }


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(
        description="Valida se perfis do IG correspondem ao alvo buscado (qualquer nicho)")
    ap.add_argument("handles", nargs="+", help="handles a validar (sem @)")
    ap.add_argument("--alvo", default="alvo",
                    help="o que se espera do perfil (ex: escola, pizzaria). "
                         "Usa preset quando existir, senão o termo literal")
    ap.add_argument("--contexto", default="", help="contexto extra para a IA")
    ap.add_argument("--positivo", action="append", default=None,
                    help="termo que indica ser o alvo (repetível; substitui o preset)")
    ap.add_argument("--negativo", action="append", default=None,
                    help="termo que indica NÃO ser o alvo (repetível; substitui o preset)")
    ap.add_argument("--modelo", default="qwen2.5:7b-instruct", help="modelo Ollama para os casos ambíguos")
    ap.add_argument("--sem-ia", action="store_true", help="não chama o modelo local (estágio 3)")
    ap.add_argument("--sem-jev", action="store_true", help="não chama o JEV (estágio 1)")
    ap.add_argument("--cache-perfis", action="store_true",
                    help="reaproveita leituras anteriores dos perfis (comparação sem reabrir)")
    ap.add_argument("--usar-embeddings", action="store_true",
                    help="liga o estágio de similaridade por embeddings (bge-m3)")
    ap.add_argument("--sem-heuristica", action="store_true",
                    help="pula a heurística de termos (estágio 2): só JEV e modelo local")
    ap.add_argument("-o", "--out", help="grava o resultado em JSON")
    args = ap.parse_args()

    res = []
    for h in args.handles:
        h = h.lstrip("@").strip()
        print(f"▶ @{h} ...", flush=True)
        r = validar_handle(h, alvo=args.alvo, usar_ia=not args.sem_ia,
                           positivos=args.positivo, negativos=args.negativo,
                           modelo=args.modelo, contexto=args.contexto,
                           usar_jev=not args.sem_jev,
                           usar_heuristica=not args.sem_heuristica,
                           usar_embeddings=args.usar_embeddings,
                           usar_cache=args.cache_perfis)
        res.append(r)
        marca = {"ALVO": "✅", "FORA": "❌", "INCERTO": "⚠️", "INACESSIVEL": "🚫"}[r["veredito"]]
        print(f"  {marca} {r['veredito']} ({r['confianca']}) via {r['via']} — {r['motivo'][:70]}")
        print(f"     {r['seguidores']} seg / {r['seguindo']} seguindo / {r['posts']} posts\n")

    if args.out:
        Path(args.out).write_text(json.dumps(res, ensure_ascii=False, indent=2))
        print(f"→ {args.out}")
