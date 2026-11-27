#!/usr/bin/env python3
"""
Vocabulário por termo de busca — gerado por IA, cacheado em disco.

Motivo: a heurística precisa saber o que caracteriza (e o que desmente) um
"escola", um "restaurante", um "pet shop". Isso não pode estar no código, senão
cada busca nova exige editar arquivo.

Fluxo:
  1. Buscar "escola" → vocabulário não existe → IA gera → grava no cache
  2. Buscar "escola" de novo → carrega do cache, zero chamada de IA
  3. Buscar "restaurante" → não existe → IA gera → grava

O cache é um JSON simples, versionável e editável à mão quando a IA errar.
Nada de lista fixa no código-fonte.
"""
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

AQUI = Path(__file__).resolve().parent.parent
CACHE = AQUI / ".vocabulario.json"

OLLAMA = "http://127.0.0.1:11434"
MODELO_LOCAL = "qwen2.5:7b-instruct"

# Vocabulário é gerado UMA vez por termo e reaproveitado para sempre: vale usar
# o melhor modelo disponível. O grande pega siglas regionais que o pequeno não
# imagina (CMEI, EMEI, EMEF, maternal, turno integral).
ROUTER = "http://localhost:20128"
MODELO_GRANDE = "claude-agy"

# Opções de extração determinística — não é tarefa criativa.
OPCOES = {"temperature": 0, "top_k": 1, "top_p": 0.1, "seed": 42,
          "num_predict": 1400, "repeat_penalty": 1.3}

PROMPT = """Voce prepara vocabulario para triagem automatica de perfis do Instagram.

O termo buscado e: "{termo}"

Contexto real de uso: o nome do perfil costuma mentir. Um perfil chamado
"Escola Friburgo" pode ser de um tatuador. A bio e o que revela a verdade.
O vocabulario precisa distinguir isso.

Devolva tres listas de termos em portugues (minusculos, sem acento, 1-3 palavras):

"positivo"       — palavras que APARECEM no perfil de um(a) {termo} legitimo(a).
                   IMPORTANTE: inclua os SINONIMOS e as ABREVIACOES do proprio termo,
                   porque e assim que as instituicoes se nomeiam no Instagram.
                   Exemplos de como pensar (adapte ao termo buscado):
                     - se o termo e "escola": inclua escola, colegio, educandario,
                       centro educacional, instituto de educacao, CEI, CEM, CEIM, berçario,
                       pre-escola, ensino, matricula, alunos, professores, pedagogica
                     - se o termo e "restaurante": inclua restaurante, cozinha, chef,
                       cardapio, prato, almoço, jantar, delivery, gastronomia
                   Liste o termo em si e suas variantes regionais/abreviadas.
"negativo_forte" — PROFISSOES e TIPOS DE NEGOCIO que declaradamente NAO sao
                   {termo}. Liste nomes de oficios e ramos concretos (ex: para
                   "escola": tatuador, pizzaria, mecanico, dentista, advogado,
                   pet shop, academia, restaurante, salao de beleza, loja de roupa).
                   Alguem escreve isso na bio para dizer o que faz.
"negativo_fraco" — palavras AMBIGUAS que podem surgir em {termo} legitimo e que,
                   sozinhas, nao provam nada (ex: familia, arte, musica, esporte,
                   blog, foto). So pesam quando varias aparecem juntas.

Regras:
- 12 a 20 itens em "negativo_forte", cobrindo ramos bem diferentes.
- Nada generico demais ("bom", "otimo", "negocios"). Nada de emoji.
- "negativo_forte" = incompativel por definicao, nao por contexto.

Responda APENAS JSON valido, sem markdown:
{{"positivo":[...],"negativo_forte":[...],"negativo_fraco":[...]}}
"""


def carregar_cache():
    if CACHE.exists():
        try:
            return json.loads(CACHE.read_text())
        except Exception:
            return {}
    return {}


def salvar_cache(dados):
    tmp = CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps(dados, ensure_ascii=False, indent=2, sort_keys=True))
    tmp.replace(CACHE)


def _limpar_lista(v):
    """Normaliza: minúsculas, sem acento, sem duplicata, só itens plausíveis."""
    import unicodedata
    out = []
    for item in v or []:
        if not isinstance(item, str):
            continue
        s = unicodedata.normalize("NFKD", item.lower())
        s = "".join(c for c in s if not unicodedata.combining(c))
        s = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", s)).strip()
        if 2 <= len(s) <= 40 and s not in out:
            out.append(s)
    return out


def _json_tolerante(txt):
    """Recupera as listas mesmo quando o JSON veio truncado ou com loop.

    Modelos pequenos às vezes repetem a última palavra até estourar o orçamento
    e cortam o JSON no meio. Nesse caso as listas anteriores ao corte ainda são
    úteis — melhor aproveitá-las do que descartar tudo.
    """
    txt = (txt or "").strip()
    m = re.search(r"\{.*\}", txt, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            pass

    # JSON truncado: extrai cada chave e a lista que a segue, até onde houver
    out = {}
    for chave in ("positivo", "negativo_forte", "negativo_fraco"):
        mm = re.search(rf'"{chave}"\s*:\s*\[(.*)', txt, re.S)
        if not mm:
            continue
        corpo = mm.group(1)
        # corta no fechamento da lista, se houver
        fim = corpo.find("]")
        if fim >= 0:
            corpo = corpo[:fim]
        itens = re.findall(r'"([^"]{2,40})"', corpo)
        # remove repetições em sequência (sintoma do loop)
        limpos, visto = [], None
        for it in itens:
            if it != visto:
                limpos.append(it)
            visto = it
        out[chave] = limpos[:20]
    return out if out.get("positivo") else None


def _gerar_via_router(termo, timeout=240):
    """Gera o vocabulário com um modelo grande, pelo 9router."""
    import os
    token = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
    if not token:
        return None
    corpo = {
        "model": MODELO_GRANDE,
        "messages": [{"role": "user", "content": PROMPT.format(termo=termo)}],
        "max_tokens": 2500, "temperature": 0, "stream": False,
    }
    req = urllib.request.Request(
        f"{ROUTER}/v1/chat/completions",
        data=json.dumps(corpo).encode(),
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode())
        raw = (d["choices"][0]["message"].get("content") or "")
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            return None
        o = json.loads(m.group(0))
        pos = _limpar_lista(o.get("positivo"))
        if len(pos) < 3:
            return None
        return {"positivo": pos,
                "negativo_forte": _limpar_lista(o.get("negativo_forte")),
                "negativo_fraco": _limpar_lista(o.get("negativo_fraco")),
                "_gerado_por": MODELO_GRANDE}
    except Exception as e:
        print(f"  ⚠️ modelo grande falhou ({str(e)[:60]}) — usando local", file=sys.stderr)
        return None


def gerar_com_ia(termo, usar_grande=True):
    """Gera o vocabulário. Tenta o modelo grande; cai no local se falhar."""
    if usar_grande:
        v = _gerar_via_router(termo)
        if v:
            return v
    return _gerar_local(termo)


def _gerar_local(termo):
    """Pede ao modelo local as três listas. Devolve dict ou None."""
    corpo = {
        "model": MODELO_LOCAL,
        "messages": [{"role": "user", "content": PROMPT.format(termo=termo)}],
        "stream": False,
        "think": False,   # modelos de raciocínio devolveriam content vazio
        "options": OPCOES,
    }
    req = urllib.request.Request(
        f"{OLLAMA}/api/chat", data=json.dumps(corpo).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            d = json.loads(r.read().decode())
        txt = (d.get("message") or {}).get("content") or ""
        o = _json_tolerante(txt)
        if not o:
            return None
        pos = _limpar_lista(o.get("positivo"))
        forte = _limpar_lista(o.get("negativo_forte"))
        fraco = _limpar_lista(o.get("negativo_fraco"))
        if len(pos) < 3:
            return None
        return {"positivo": pos, "negativo_forte": forte, "negativo_fraco": fraco}
    except Exception as e:
        print(f"  ⚠️ não consegui gerar vocabulário para '{termo}': {str(e)[:80]}",
              file=sys.stderr)
        return None


def aprender_dos_nomes(termo, nomes, minimo=3, vocab_positivo=None):
    """Extrai termos recorrentes dos nomes reais e funde no vocabulário.

    Cuidado: nomes de instituição carregam cidade e fragmentos. "Friburgo",
    "Petrópolis" e "gio" não dizem que o negócio é escola — só onde fica, ou
    pedaço de palavra. Só entra o que aparece em nomes de cidades DIFERENTES,
    porque aí não pode ser topônimo.
    """
    import unicodedata
    from collections import Counter, defaultdict

    # palavras estruturais/genéricas demais para identificar ramo
    ESTRUTURA = {"centro", "educacional", "instituto", "grupo", "rede", "unidade",
                 "filial", "matriz", "e", "de", "da", "do", "dos", "das", "em",
                 "nova", "novo", "rj", "sp", "mg", "brasil", "sao", "santa", "santo"}

    ocorrencias = Counter()
    cidades_de = defaultdict(set)     # termo -> cidades onde aparece

    for nome, cidade in nomes:
        cidade_n = (cidade or "").strip().lower()
        for w in re.findall(r"[A-Za-zÀ-ÿ]{4,}", nome or ""):
            s = unicodedata.normalize("NFKD", w.lower())
            s = "".join(ch for ch in s if not unicodedata.combining(ch))
            if len(s) < 4 or s in ESTRUTURA:
                continue
            # ignora a própria cidade no nome
            if cidade_n and cidade_n.startswith(s[:6]):
                continue
            ocorrencias[s] += 1
            cidades_de[s].add(cidade_n)

    # só aceita termo presente em 2+ cidades distintas: não é topônimo
    candidatos = [w for w, n in ocorrencias.most_common(60)
                  if n >= minimo and len(cidades_de[w]) >= 2]

    # descarta fragmento: "cole" é pedaço de "colegio". Se o termo é prefixo ou
    # sufixo de uma palavra conhecida do ramo, ele não é um termo próprio.
    conhecidos = {t.lower() for t in (vocab_positivo or [])} | set(candidatos)
    def fragmento(w):
        return any(
            w != k and (k.startswith(w) or k.endswith(w)) and len(w) < len(k)
            for k in conhecidos
        )
    termos = [w for w in candidatos if not fragmento(w)]
    return termos[:10]


def fundir_aprendidos(vocab, nomes, termo):
    """Acrescenta ao 'positivo' os termos recorrentes dos nomes do CRM.

    `nomes` pode ser lista de str ou de tuplas (nome, cidade).
    """
    normalizado = [(n, "") if isinstance(n, str) else (n[0], n[1] if len(n) > 1 else "")
                   for n in nomes]
    aprendidos = aprender_dos_nomes(termo, normalizado,
                                    vocab_positivo=vocab.get("positivo"))
    atuais = {t.lower() for t in vocab.get("positivo", [])}
    novos = [t for t in aprendidos if t not in atuais]
    if novos:
        vocab = dict(vocab)
        vocab["positivo"] = list(vocab.get("positivo", [])) + novos
        vocab["_aprendidos_dos_nomes"] = novos
    return vocab


def obter(termo, forcar=False, silencioso=False, nomes=None):
    """Vocabulário do termo: do cache, ou gerado agora.

    Devolve dict com as três listas. Se a geração falhar, devolve listas vazias
    (a heurística então simplesmente não decide — a IA/JEV assume).
    """
    termo = (termo or "alvo").strip().lower()
    cache = carregar_cache()

    if not forcar and termo in cache:
        v = cache[termo]
        # enriquece com os nomes reais do CRM mesmo vindo do cache
        if nomes:
            antes = len(v.get("positivo", []))
            v = fundir_aprendidos(v, nomes, termo)
            if len(v.get("positivo", [])) > antes:
                cache[termo] = v
                salvar_cache(cache)
        if not silencioso:
            print(f"  📚 vocabulário de '{termo}' carregado do cache "
                  f"({len(v.get('positivo', []))} positivos)", file=sys.stderr)
        return v

    if not silencioso:
        print(f"  🧠 gerando vocabulário para '{termo}' com {MODELO}…", file=sys.stderr)
    novo = gerar_com_ia(termo)
    if not novo:
        return {"positivo": [], "negativo_forte": [], "negativo_fraco": []}

    if nomes:
        novo = fundir_aprendidos(novo, nomes, termo)

    novo["_gerado_em"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    novo["_modelo"] = novo.get("_gerado_por") or MODELO_LOCAL
    cache[termo] = novo
    salvar_cache(cache)
    if not silencioso:
        aprend = novo.get("_aprendidos_dos_nomes", [])
        extra = f" (+{len(aprend)} aprendidos dos nomes: {', '.join(aprend[:5])})" if aprend else ""
        print(f"  ✅ vocabulário de '{termo}' gravado em {CACHE.name}{extra}", file=sys.stderr)
    return novo


def listar_termos():
    return sorted(carregar_cache().keys())


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Vocabulário por termo de busca (gerado por IA)")
    ap.add_argument("termo", nargs="?", help="termo a consultar/gerar")
    ap.add_argument("--forcar", action="store_true", help="regenera mesmo se já existe")
    ap.add_argument("--listar", action="store_true", help="mostra os termos em cache")
    args = ap.parse_args()

    if args.listar:
        termos = listar_termos()
        print(f"{len(termos)} termo(s) em cache:")
        for t in termos:
            v = carregar_cache()[t]
            print(f"  {t:24} +{len(v.get('positivo', [])):2} / "
                  f"-{len(v.get('negativo_forte', [])):2} forte / "
                  f"-{len(v.get('negativo_fraco', [])):2} fraco")
        raise SystemExit

    if not args.termo:
        ap.error("informe um termo ou use --listar")

    v = obter(args.termo, forcar=args.forcar)
    print(json.dumps(v, ensure_ascii=False, indent=2))
