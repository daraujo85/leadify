#!/usr/bin/env python3
"""
Sincroniza e enriquece escolas qualificadas no Twenty CRM (projeto Garagem do Código - Escolas).
Garante idempotência (busca por nome antes de inserir).
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

SECRETS = Path.home() / ".claude/secrets/twenty-crm.env"

# Cidades sul-americanas hispanofalantes (ver scripts/miner_escolas.py
# CIDADES_HISPANAS — mesma lista, centralizada aqui pra senders/leitores
# escolherem o idioma da copy sem duplicar a lista). Normalizado (minúsculo,
# sem acento) pra bater independente de como a cidade vier do CRM.
CIDADES_HISPANAS = {
    "bogota", "medellin", "cali", "barranquilla", "cartagena",
    "lima", "arequipa", "trujillo", "cusco",
    "montevideo", "montevideu", "punta del este",  # "montevideu" = grafia PT
    "quito", "guayaquil", "cuenca",
    "asuncion", "assuncao", "ciudad del este",  # "assuncao" = grafia PT
    "cordoba", "rosario", "mendoza", "la plata",
    "la paz", "santa cruz de la sierra", "cochabamba", "sucre",
    "caracas", "maracaibo", "valencia",
    "santiago", "valparaiso", "concepcion",
    "buenos aires",
    # Espanha (alto poder aquisitivo / maior densidade de escola particular)
    "madrid", "barcelona", "sevilla", "bilbao", "malaga", "zaragoza",
    "valencia (espanha)", "san sebastian", "donostia", "palma de mallorca",
}


def _normalizar_cidade(cidade):
    import re
    import unicodedata
    s = unicodedata.normalize("NFKD", (cidade or ""))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", s.lower()).strip()


def eh_cidade_hispana(cidade):
    """True se a cidade está na lista de praças sul-americanas
    hispanofalantes conhecidas — usado pra escolher idioma da copy."""
    return _normalizar_cidade(cidade) in CIDADES_HISPANAS

def load_env():
    out = {}
    if not SECRETS.exists():
        raise FileNotFoundError(f"Arquivo {SECRETS} não encontrado.")
    for line in SECRETS.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out

ENV = load_env()
BASE = ENV["TWENTY_URL"].rstrip("/") + "/rest"
# Identificação do projeto: lida do mesmo .env (nunca hardcoded no código
# público) — aceita tanto variável de ambiente quanto chave no .env.
PROJECT_ID = os.environ.get("TWENTY_PROJECT_ID") or ENV.get("TWENTY_PROJECT_ID", "")
PROJECT_NAME = os.environ.get("TWENTY_PROJECT_NAME") or ENV.get("TWENTY_PROJECT_NAME", "")

# Cache da lista de empresas por projeto (ver listar_companies): o budget do
# CRM é ~100 registros/min e a varredura completa custa ~8,5 min de budget.
_LISTA_CACHE = {}

def api(method, path, body=None, _tentativas=3):
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url,
        method=method,
        data=data,
        headers={
            "Authorization": f"Bearer {ENV['TWENTY_API_KEY']}",
            "Content-Type": "application/json",
            "User-Agent": "garagem-escolas-crm/1.0"
        }
    )
    import time as _t
    for tentativa in range(_tentativas):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                res = r.read().decode("utf-8")
                return json.loads(res or "{}")
        except urllib.error.HTTPError as e:
            # 429 = rate limit do CRM: o orcamento e ~100 REGISTROS por
            # minuto e um GET com limit=200 ja estoura ele. Antes esse erro
            # derrubava o sender no meio da rodada (o DM ja tinha saido, mas
            # o CRM nao era atualizado e a rodada morria no meio). Agora
            # espera e tenta de novo.
            if e.code == 429 and tentativa < _tentativas - 1:
                espera = 20 * (tentativa + 1)
                print(f"  [CRM] 429 em {method} — aguardando {espera}s (limite ~100 registros/min)")
                _t.sleep(espera)
                continue
            err = e.read()[:300].decode("utf-8", errors="ignore")
            raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {err}")
        except Exception as e:
            raise RuntimeError(f"{method} {path} -> {e}")

def find_company_by_name(name):
    # Twenty CRM filter syntax: field[op]:"value"
    filt = f'name[eq]:"{name}"'
    q = urllib.parse.urlencode({"filter": filt, "limit": 1})
    res = api("GET", f"/companies?{q}")
    rows = res.get("data", {}).get("companies", [])
    return rows[0] if rows else None


def listar_companies(projeto_id=None, filtro_extra=None, max_paginas=25,
                     usar_cache=True, ttl=900, limite=200):
    """Lista as empresas (do projeto, por padrão), paginando por cursor.

    A API do Twenty devolve no máximo 200 registros por página e IGNORA
    `limit` maior — ou seja, `?limit=300` sempre devolve os mesmos 200
    primeiros (a ordenação é por id). Sem paginar, a maior parte do funil
    fica invisível: em 08/12/2026 os 3 senders viam só 200 das 843
    escolas do projeto, e a fila do WhatsApp "não achava lead nenhum"
    mesmo com 4 escolas elegíveis no CRM.

    O cursor é `starting_after` (snake_case) — `startingAfter` é aceito e
    IGNORADO em silêncio pela API, devolvendo sempre a 1ª página (foi o
    que mascarou o bug).

    ORCAMENTO DO CRM (bug de 09/12/2026): o limite e ~100 REGISTROS por
    minuto e o custo de cada request e o `limit` pedido. Uma varredura
    completa das 843 empresas custa ~843 tokens = ~8,5 minutos de budget.
    Sem cache, o painel (poll de 4s) repetia a varredura e consumia o
    budget INTEIRO — os senders passaram a tomar 429 no meio da rodada
    (um DM ja tinha saido, o CRM nao foi atualizado e a rodada morreu).

    Por isso:
    - cache por processo (ttl padrao 15min) compartilhado pelos chamadores;
    - `filtro_extra` para o sender buscar SO o que ele precisa (ex:
      `statusProspeccao[in]:[APROVADO,PENDENTE,NOVO],whatsappContato[neq]:""`
      -> 24 registros em vez de 843);
    - em caso de 429 devolve a ultima lista boa em vez de explodir — e
      guarda a falha para nao retentar a cada poll de 4s.
    """
    projeto_id = projeto_id if projeto_id is not None else PROJECT_ID
    filt = f'projetoId[eq]:"{projeto_id}"' if projeto_id else None
    if filtro_extra:
        filt = f"{filt},{filtro_extra}" if filt else filtro_extra

    import time as _t
    chave_cache = (projeto_id, filtro_extra)

    if usar_cache:
        cache = _LISTA_CACHE.get(chave_cache) or {}
        if cache.get("companies") is not None:
            if _t.time() - cache.get("em", 0) < ttl:
                return cache["companies"]

    companies = []
    cursor = None
    erro = None
    for _ in range(max_paginas):
        q = {"limit": limite}
        if filt:
            q["filter"] = filt
        if cursor:
            q["starting_after"] = cursor
        try:
            res = api("GET", "/companies?" + urllib.parse.urlencode(q))
        except Exception as e:
            erro = e
            break
        companies.extend(res.get("data", {}).get("companies", []))
        pi = res.get("pageInfo") or {}
        if not pi.get("hasNextPage"):
            break
        cursor = pi.get("endCursor")
        if not cursor:
            break

    if erro is not None:
        # 429 (ou rede): devolve a ultima lista boa em vez de derrubar quem
        # chamou — dado velho e melhor que nenhum dado. Guarda a falha pra
        # NAO retentar a cada poll de 4s (era o que saturava o budget).
        cache = _LISTA_CACHE.get(chave_cache) or {}
        if cache.get("companies") is not None:
            cache["em"] = _t.time()
            _LISTA_CACHE[chave_cache] = cache
            return cache["companies"]
        _LISTA_CACHE[chave_cache] = {"em": _t.time(), "companies": None, "erro": str(erro)}
        raise erro

    _LISTA_CACHE[chave_cache] = {"em": _t.time(), "companies": companies}
    return companies

# ── elegibilidade de contato ───────────────────────────────────────────────
# Status que bloqueiam o contato em QUALQUER canal.
_STATUS_BLOQUEADO = ("CONTATO_FEITO", "RESPONDEU", "DESCARTADO")
# DM_INDISPONIVEL e' um status do INSTAGRAM (perfil sem DM liberado) gravado
# no campo COMPARTILHADO statusProspeccao. Ele nao pode impedir o contato
# por OUTRO canal — bug de 09/12/2026: 3 leads com WhatsApp de celular
# (Escola Crescer, Colegio Assuncao, Colegio Novo Rumo) nunca foram
# tentados porque o Instagram tinha marcado DM_INDISPONIVEL.
_STATUS_SO_INSTAGRAM = ("DM_INDISPONIVEL",)


def status_elegivel(status, canal):
    """True se esse lead ainda pode ser contatado por este canal."""
    st = (status or "").strip().upper()
    if st in _STATUS_BLOQUEADO:
        return False
    if canal == "instagram" and st in _STATUS_SO_INSTAGRAM:
        return False
    return True


_CAMPO_CANAL = {"instagram": "instagramContato", "whatsapp": "whatsappContato",
                 "email": "emailContato"}


def listar_companys_elegiveis(canal, projeto_id=None, limite=200):
    """Empresas que ainda podem ser contatadas pelo canal, prontas pro envio.

    Faz DUAS consultas porque o filtro do CRM nao expressa "vazio OU lista":
      A) statusProspeccao IN [APROVADO, PENDENTE, NOVO, CONTATO_INDICADO,
         DM_INDISPONIVEL]  (CONTATO_INDICADO = lead quente, indicado por
         alguem — tem que ser contatado)
      B) statusProspeccao IS NULL  (empresa sem status definido)
    E ainda filtra localmente: o status e' compartilhado entre os canais,
    entao o filtro do CRM nao sabe o que e' bloqueio de QUAL canal.
    """
    campo = _CAMPO_CANAL.get(canal, canal)   # aceita "whatsapp" OU "whatsappContato"
    canal_norm = next((k for k, v in _CAMPO_CANAL.items() if v == campo), canal)
    companies = {}
    for extra in ('statusProspeccao[in]:[APROVADO,PENDENTE,NOVO,CONTATO_INDICADO,DM_INDISPONIVEL]',
                  'statusProspeccao[is]:NULL'):
        filtro = f'{extra},{campo}[neq]:""'
        for c in listar_companies(projeto_id, filtro_extra=filtro, limite=limite):
            if not status_elegivel(c.get("statusProspeccao"), canal_norm):
                continue
            companies[c["id"]] = c
    return list(companies.values())

def upsert_school(name, cidade, instagram=None, email=None, website=None, obs=None, dry_run=False):
    existing = find_company_by_name(name)
    body = {
        "name": name,
        "projetoId": PROJECT_ID,
        "nomeProjeto": PROJECT_NAME
    }
    if cidade:
        body["cidade"] = cidade
        body["address"] = {"addressCity": cidade, "addressCountry": "Brasil"}
    if instagram:
        clean_ig = instagram.replace("@", "").strip().rstrip("/")
        if "/" in clean_ig:
            clean_ig = clean_ig.split("/")[-1]
        body["instagramContato"] = clean_ig
    if email:
        body["emailContato"] = email.strip()
    if website:
        body["domainName"] = {"primaryLinkUrl": website.strip()}
    if obs:
        body["observacoes"] = obs.strip()

    if existing:
        cid = existing["id"]
        if dry_run:
            print(f"[DRY-RUN] UPDATE {name} ({cid}): {body}")
            return cid
        api("PATCH", f"/companies/{cid}", body)
        print(f"  = Atualizado: {name} (IG: @{body.get('instagramContato', '-')})")
        return cid
    else:
        if dry_run:
            print(f"[DRY-RUN] INSERT {name}: {body}")
            return "dry-id"
        res = api("POST", "/companies", body)
        cid = next(iter(res.get("data", {}).values()))["id"]
        print(f"  + Criado: {name} (IG: @{body.get('instagramContato', '-')})")
        return cid

if __name__ == "__main__":
    dry = "--dry-run" in sys.argv
    print(f"Sincronizando escolas para o Twenty CRM (Projeto: {PROJECT_NAME})...")

    # Lista curada de Teresópolis e região (sem Ceso e Bom Pastor)
    escolas_teresopolis = [
        {"name": "Escola George March", "cidade": "Teresópolis", "instagram": "escolageorgemarch", "email": "sec@escolageorgemarch.com.br"},
        {"name": "Escola Cristã Genebra", "cidade": "Teresópolis", "instagram": "escolagenebra", "email": "contato@escolagenebra.com.br"},
        {"name": "Colégio Cenecista Alberto Torres", "cidade": "Teresópolis", "instagram": "cnecalbertotorres", "email": ""},
        {"name": "Maple Bear Teresópolis", "cidade": "Teresópolis", "instagram": "maplebearteresopolis", "email": ""},
        {"name": "Colégio Único", "cidade": "Teresópolis", "instagram": "colegiounicoteresopolis", "email": ""},
        {"name": "Colégio São Paulo", "cidade": "Teresópolis", "instagram": "csptere", "email": ""},
        {"name": "Escola Terra dos Pássaros", "cidade": "Teresópolis", "instagram": "terradospassaros", "email": ""},
        {"name": "Colégio Interativo Teresópolis", "cidade": "Teresópolis", "instagram": "colegio_interativo", "email": ""},
        {"name": "Centro Educacional Infantil Ninho", "cidade": "Teresópolis", "instagram": "cei_ninho", "email": ""}
    ]

    for esc in escolas_teresopolis:
        upsert_school(
            name=esc["name"],
            cidade=esc["cidade"],
            instagram=esc["instagram"],
            email=esc.get("email"),
            obs="Prioridade Teresópolis - Sem barreira TecFormi",
            dry_run=dry
        )
    print("Sincronização concluída.")
