#!/usr/bin/env python3
"""
Minera escolas particulares num SearXNG self-hosted (URL em SEARX_URL, env
var) e alimenta o Twenty CRM.

Fluxo:
  1. Consulta o SearXNG por "<termo> <cidade> instagram" para cada cidade alvo.
  2. Extrai handles de Instagram dos resultados (URL + título).
  3. Deduplica contra o CRM (por handle e por nome normalizado).
  4. Respeita blacklist (escolas parceiras de concorrentes / já tratadas).
  5. Faz upsert no Twenty CRM via REST (idempotente por nome).

Uso:
  python3 scripts/miner_escolas.py --cidade Teresópolis --dry-run
  python3 scripts/miner_escolas.py --cidade Petrópolis --limite 15
"""
import argparse
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.sync_schools_crm import api, PROJECT_ID, upsert_school, eh_cidade_hispana

SEARX = os.environ.get("SEARX_URL", "")

# Mesmo arquivo de estado que orquestra_validacao.py escreve — o dashboard
# lê um só, então mineração e validação (etapas do mesmo clique "Iniciar")
# aparecem como uma execução contínua pro usuário, com fase/etapa visíveis
# o tempo todo, nunca "Parado" enquanto algo roda de verdade.
ESTADO = Path(__file__).resolve().parent.parent / ".validacao-estado.json"


def escrever_estado(**campos):
    atual = {}
    try:
        if ESTADO.exists():
            atual = json.loads(ESTADO.read_text())
    except Exception:
        atual = {}
    atual.update(campos)
    atual["atualizado_em"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    tmp = ESTADO.with_suffix(".tmp")
    tmp.write_text(json.dumps(atual, ensure_ascii=False, indent=2))
    tmp.replace(ESTADO)

# Escolas que NÃO devem ser prospectadas (parceria fechada com concorrente,
# já abordadas por outro canal ou fora do perfil).
BLACKLIST_HANDLES = {"ceso", "colegioceso", "colbompastor", "bompastor"}
BLACKLIST_TERMS = ("ceso", "bom pastor", "bompastor", "tecformi", "alterdata")

IGNORAR_HANDLE = {
    "p", "reel", "explore", "accounts", "direct", "stories", "tv",
    "instagram", "devsyncoficial",
}

TERMOS_BUSCA_PT = [
    "colégio particular",
    "escola particular",
    "colégio",
    "escola infantil",
    "centro educacional",
]

TERMOS_BUSCA_ES = [
    "colegio particular",
    "colegio privado",
    "escuela privada",
    "jardín infantil",
    "centro educativo",
]

# Compatibilidade: código/testes antigos que importavam TERMOS_BUSCA direto
# continuam funcionando (lista em português, comportamento inalterado).
TERMOS_BUSCA = TERMOS_BUSCA_PT

def termos_busca_para(cidade: str) -> list:
    """Escolhe o conjunto de termos de busca (PT ou ES) pela cidade —
    fora da lista de cidades hispanas conhecidas (sync_schools_crm.
    eh_cidade_hispana), assume português (mercado-alvo original do
    projeto é BR)."""
    if eh_cidade_hispana(cidade):
        return TERMOS_BUSCA_ES
    return TERMOS_BUSCA_PT

# Cidades alvo em ordem de prioridade (Fase 1 e 2 do design doc).
CIDADES_FASE = {
    "Teresópolis": ["Teresópolis"],
    "Petrópolis": ["Petrópolis"],
    "Nova Friburgo": ["Nova Friburgo"],
    "Guapimirim": ["Guapimirim"],
    "Magé": ["Magé"],
    "Niterói": ["Niterói"],
    "São Gonçalo": ["São Gonçalo"],
}


def norm(s):
    """Normaliza texto: minúsculo, sem acento, sem pontuação."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^a-z0-9 ]+", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


def searx(query, paginas=1):
    """Consulta o SearXNG e devolve a lista de resultados."""
    if not SEARX:
        raise RuntimeError(
            "SEARX_URL não configurada (variável de ambiente ausente/vazia) — "
            "a mineração não tem pra onde buscar."
        )
    todos = []
    for p in range(1, paginas + 1):
        params = urllib.parse.urlencode({"q": query, "format": "json", "pageno": p})
        req = urllib.request.Request(
            f"{SEARX}?{params}", headers={"User-Agent": "garagem-escolas-miner/1.0"}
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                data = json.loads(r.read().decode("utf-8", errors="ignore"))
            todos.extend(data.get("results", []))
        except Exception as e:
            print(f"  ! falha na busca '{query}' p{p}: {e}", file=sys.stderr)
        time.sleep(1.5)
    return todos


def extrair_handle(url):
    """Extrai o handle de uma URL de perfil do Instagram."""
    m = re.search(r"instagram\.com/([A-Za-z0-9._]{3,30})/?(?:[?#]|$)", url or "")
    if not m:
        return None
    h = m.group(1).lower().rstrip(".")
    if h in IGNORAR_HANDLE or h.startswith(("p/", "reel/")):
        return None
    return h


def nome_do_titulo(titulo, handle):
    """Tenta extrair o nome da escola do título do resultado do SearXNG."""
    t = re.sub(r"\s*[-–|]\s*Instagram.*$", "", titulo or "")
    t = re.sub(r"\s*\(@[A-Za-z0-9._]+.*$", "", t)          # remove "(@handle...)"
    t = re.sub(r"^Link to instagram\.com$", "", t, flags=re.I)
    t = t.strip(" -–|·")
    if len(t) < 4 or t.lower().startswith("link to"):
        return None
    return t


def eh_escola(nome):
    """
    Heurística: só aceita nomes que parecem instituição de ensino regular.

    "escola"/"colégio" também aparecem em contextos que NÃO são o público-alvo
    do projeto (ensino de Robótica/Front-End/IA pra escolas) — "restaurante
    escola" (gastronomia), "escola de samba", "escola de dança/natação/idiomas"
    etc. Achado 2026-11-27: minerador cadastrou "Restaurante Escola Maricá",
    que recebeu DM real antes de ser descoberto e removido manualmente.
    """
    n = norm(nome)
    bloqueados = (
        "restaurante escola", "escola de samba", "escola de danca",
        "escola de natacao", "escola de idiomas", "escola de musica",
        "escola de ingles", "escola de surf", "escola de futebol",
        "escola de circo", "escola de teatro", "escola de ioga",
        "escola de artes marciais", "escola de capoeira", "escola naval",
        "escola de condutores", "autoescola", "auto escola",
        "escola de samba", "escola bíblica", "escola dominical",
        # Equivalentes em espanhol do mesmo tipo de falso-positivo.
        "escuela de danza", "escuela de musica", "escuela de idiomas",
        "escuela de natacion", "escuela de futbol", "escuela de manejo",
        "escuela de conductores", "autoescuela", "escuela naval",
        "escuela dominical", "escuela biblica", "escuela de yoga",
    )
    if any(b in n for b in bloqueados):
        return False
    chaves = ("colegio", "escola", "centro educacional", "instituto", "educandario",
              "externato", "liceu", "ginasio", "ginasio", "curso", "maple bear",
              "wizard", "sistema educativo",
              # Espanhol (hispano-americano): "colegio" já cobre PT/ES, resto
              # são termos específicos do ES que não existem em "chaves" PT.
              "escuela", "centro educativo", "jardin infantil", "jardin de infantes",
              "liceo", "gimnasio")
    return any(k in n for k in chaves)


def carregar_crm():
    """Devolve (handles, nomes_normalizados) já presentes no CRM."""
    res = api("GET", f'/companies?filter=projetoId[eq]:"{PROJECT_ID}"&limit=200')
    cs = res.get("data", {}).get("companies", [])
    handles = {(c.get("instagramContato") or "").lower() for c in cs if c.get("instagramContato")}
    nomes = {norm(c.get("name")) for c in cs}
    return handles, nomes, len(cs)


def minerar(cidade, limite, dry_run, paginas=2):
    handles_crm, nomes_crm, total_crm = carregar_crm()
    print(f"CRM atual: {total_crm} escolas ({len(handles_crm)} com Instagram).")

    candidatos = {}
    vistos_bloqueados = set()

    termos = termos_busca_para(cidade)
    for idx_termo, termo in enumerate(termos, 1):
        query = f"{termo} {cidade} instagram"
        print(f"\n🔎 Buscando: {query}")
        escrever_estado(
            rodando=True, fase="processando",
            etapa=f"Minerando escolas novas em {cidade}",
            lead={"nome": query, "ig": ""},
            indice=idx_termo, total=len(termos),
        )
        for r in searx(query, paginas=paginas):
            url = r.get("url", "")
            titulo = r.get("title", "")
            handle = extrair_handle(url)
            if not handle:
                continue
            nome = nome_do_titulo(titulo, handle)
            if not nome or not eh_escola(nome):
                continue

            blob = norm(f"{nome} {handle}")
            if any(b in blob for b in BLACKLIST_TERMS) or handle in BLACKLIST_HANDLES:
                if handle not in vistos_bloqueados:
                    print(f"  ⛔ blacklist: {nome} (@{handle})")
                    vistos_bloqueados.add(handle)
                continue

            if handle in handles_crm:
                continue
            if norm(nome) in nomes_crm:
                continue
            if handle in candidatos:
                continue

            candidatos[handle] = nome

    print(f"\n=== {len(candidatos)} candidato(s) novo(s) em {cidade} ===")
    for h, nome in list(candidatos.items())[:limite]:
        print(f"  • {nome} (@{h})")

    if dry_run:
        print("\n[DRY-RUN] Nada foi gravado no CRM.")
        return candidatos

    novos = 0
    for h, nome in list(candidatos.items())[:limite]:
        try:
            upsert_school(
                name=nome,
                cidade=cidade,
                instagram=h,
                obs=f"Mineração SearXNG — {cidade}",
                dry_run=False,
            )
            novos += 1
            nomes_crm.add(norm(nome))
            handles_crm.add(h)
        except Exception as e:
            print(f"  ! erro ao gravar {nome}: {e}", file=sys.stderr)
        time.sleep(0.4)

    print(f"\n✅ {novos} escola(s) gravada(s) no Twenty CRM.")
    return candidatos


def main():
    ap = argparse.ArgumentParser(description="Mineração de escolas para o Twenty CRM")
    ap.add_argument("--cidade", help="Cidade alvo (ex: Teresópolis). Omitir = todas as da Fase 1.")
    ap.add_argument("--fase", choices=["1", "2", "todas"], default="1",
                    help="1 = Teresópolis/Petrópolis/Nova Friburgo/Guapimirim; 2 = +Magé/Niterói/São Gonçalo")
    ap.add_argument("--limite", type=int, default=12, help="Máx. de escolas gravadas por cidade")
    ap.add_argument("--dry-run", action="store_true", help="Só lista, não grava")
    args = ap.parse_args()

    if args.cidade:
        cidades = [args.cidade]
    elif args.fase == "1":
        cidades = ["Teresópolis", "Guapimirim", "Petrópolis", "Nova Friburgo"]
    elif args.fase == "2":
        cidades = ["Magé", "Niterói", "São Gonçalo"]
    else:
        cidades = ["Teresópolis", "Guapimirim", "Petrópolis", "Nova Friburgo",
                   "Magé", "Niterói", "São Gonçalo"]

    print("=== Minerador de Escolas → Twenty CRM ===")
    print(f"Cidades: {', '.join(cidades)} | modo: {'DRY-RUN' if args.dry_run else 'GRAVAÇÃO'}")

    resumo = {}
    for c in cidades:
        resumo[c] = len(minerar(c, args.limite, args.dry_run))
        time.sleep(2)

    print("\n=== RESUMO ===")
    for c, n in resumo.items():
        print(f"  {c}: {n} novo(s)")


if __name__ == "__main__":
    main()
