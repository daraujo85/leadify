#!/usr/bin/env python3
"""
Minera escolas no Google Maps via browser-harness (Chrome já autenticado) e
enriquece o Twenty CRM do projeto Garagem do Código — Escolas.

Por que Maps além do SearXNG: a busca textual só acha escola que JÁ tem pegada
digital com Instagram. Maps lista a escola física — nome, telefone, site e
endereço — inclusive as que não aparecem em busca nenhuma.

Pipeline por cidade:
  1. Abre google.com/maps/search/<termo>+<cidade>/ e rola o feed.
  2. Extrai: nome, telefone, site, nota/avaliações.
  3. Deduplica contra o CRM (nome normalizado).
  4. Para as que não têm Instagram no CRM, tenta descobrir o @ via SearXNG.
  5. Grava em company com cidade, whatsappContato, domainName, observacoes.

Uso:
  python3 scripts/miner_escolas_maps.py --cidade Teresópolis --dry-run
  python3 scripts/miner_escolas_maps.py --fase 1 --limite 25
"""
import argparse
import json
import re
import subprocess
import sys
import time
import unicodedata
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.sync_schools_crm import api, PROJECT_ID
from scripts.miner_escolas import searx, norm, eh_escola, BLACKLIST_TERMS, extrair_handle

TERMOS = ["colégio", "escola particular", "centro educacional", "escola infantil"]

# Ruído que aparece no feed do Maps mas não é escola-alvo.
RUIDO_TERMOS = (
    "curso", "pré vestibular", "pre-vestibular", "pens i", "pensi",
    "creche", "escola de idiomas", "wizard", "kumon", "fisk", "ccaa",
    "auto escola", "autoescola", "educação de jovens", "municipal",
    "estadual", "creche escola municipal",
)
# Escolas cujo dono é o poder público não fecham parceria privada.
PUBLICO = ("municipal", "estadual", "e.m.", "e.e.", "ceim", "núcleo estadual",
           "nucleo estadual", "faetec", "cief")


JS_CARDS = """
(() => {
  const rows = Array.from(document.querySelectorAll('div[role="feed"] > div'));
  const res = [];
  for (const r of rows) {
    const a = r.querySelector('a[href*="/maps/place/"]');
    if (!a) continue;
    const name = (a.getAttribute('aria-label') || '').trim();
    if (!name) continue;
    let site = null;
    for (const x of Array.from(r.querySelectorAll('a[href]'))) {
      const h = x.href || '';
      if (h.indexOf('google.com/maps') < 0 && h.indexOf('google.com') < 0
          && h.indexOf('goo.gl') < 0 && h.indexOf('http') === 0) { site = h; break; }
    }
    res.push({name: name, site: site, text: (r.innerText || '').replace(/\\n/g, ' · ')});
  }
  return res;
})()
"""

RE_TEL = re.compile(r"\(\d{2}\)\s*\d{4,5}-?\d{4}")
RE_NOTA = re.compile(r"\b([0-5],\d)\s*\(?([\d.]+)\)?")


def parse_tel(texto):
    """Só aceita celular BR (DDD + 9 dígitos, 9 inicial) — WhatsApp não
    existe em fixo. Google Maps às vezes só lista o fixo da secretaria;
    gravar isso em whatsappContato gera disparo que nunca entrega (bug
    real: 9/200 leads com fixo salvo, 4 falhas confirmadas em 2026-12-01
    via confirmar_entrega() não achando histórico)."""
    m = RE_TEL.search(texto or "")
    if not m:
        return None
    d = re.sub(r"\D", "", m.group(0))
    return f"+55{d}" if len(d) == 11 and d[2] == "9" else None


def parse_nota(texto):
    m = RE_NOTA.search(texto or "")
    return (m.group(1), m.group(2)) if m else (None, None)


def mapa(termo, cidade, scrolls=4):
    """Executa o browser-harness e devolve os cards do Google Maps."""
    q = urllib.parse.quote_plus(f"{termo} {cidade}")
    script = f'''
import time, json, re
out = []
try:
    new_tab("https://www.google.com/maps/search/{q}/")
    wait_for_load(); time.sleep(5)
    body = js("document.body.innerText") or ""
    if re.search(r"unusual traffic|trafego incomum|recaptcha", body, re.I):
        print(json.dumps({{"blocked": True}}))
        raise SystemExit
    for _ in range({scrolls}):
        js("(()=>{{const f=document.querySelector('div[role=\\"feed\\"]'); if(f) f.scrollBy(0,1500);}})()")
        time.sleep(2)
    out = js({JS_CARDS!r}) or []
except SystemExit:
    raise
except Exception as e:
    out = [{{"error": str(e)}}]
finally:
    try: close_tab()
    except Exception: pass
print(json.dumps(out, ensure_ascii=False))
'''
    p = subprocess.run(["browser-harness"], input=script, text=True, capture_output=True, timeout=300)
    if p.returncode != 0:
        print(f"  ! harness falhou: {p.stderr.strip()[:200]}", file=sys.stderr)
        return []
    for line in reversed(p.stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("[") or line.startswith("{"):
            try:
                d = json.loads(line)
                if isinstance(d, dict) and d.get("blocked"):
                    print("  ⚠️ Google Maps pediu captcha — abortando esta busca.", file=sys.stderr)
                    return []
                return d
            except Exception:
                continue
    return []


def limpar_tel(tel):
    d = re.sub(r"\D", "", tel or "")
    if len(d) in (10, 11):
        return f"+55{d}"
    return None


def descartar(nome):
    n = norm(nome)
    if any(b in n for b in BLACKLIST_TERMS):
        return "blacklist"
    if any(p in n for p in PUBLICO):
        return "pública"
    if any(r in n for r in RUIDO_TERMOS):
        return "fora do alvo"
    return None


def achar_instagram(nome, cidade):
    """Tenta descobrir o @ da escola via SearXNG."""
    try:
        for r in searx(f'"{nome}" {cidade} instagram', paginas=1):
            h = extrair_handle(r.get("url", ""))
            if h and h not in ("p", "reel"):
                return h
    except Exception:
        pass
    return None


def carregar_crm():
    """Devolve (nomes_norm, dominios, escolas) do CRM para dedupe robusto."""
    res = api("GET", f'/companies?filter=projetoId[eq]:"{PROJECT_ID}"&limit=200')
    cs = res.get("data", {}).get("companies", [])
    nomes = {}
    dominios = set()
    for c in cs:
        nomes[norm(c.get("name"))] = c
        dn = (c.get("domainName") or {})
        url = dn.get("primaryLinkUrl") if isinstance(dn, dict) else None
        if url:
            m = re.search(r"https?://(?:www\.)?([^/]+)", url)
            if m:
                dominios.add(m.group(1).lower())
    return nomes, dominios, len(cs)


def chave_nome(nome):
    """Nome sem sufixo de cidade, para comparar variantes do Maps."""
    n = norm(nome)
    n = re.sub(r"\b(teresopolis|petropolis|nova friburgo|guapimirim|mage|niteroi|sao goncalo|rio de janeiro|rj|unidade \w+|filial)\b", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def dominios_de(nomes_crm, dominios_crm, nome_norm):
    """True se alguma escola do CRM tem nome contido no candidato (ou vice-versa)."""
    ck = chave_nome(nome_norm)
    if len(ck) < 6:
        return True
    for existente in nomes_crm:
        ce = chave_nome(existente)
        if len(ce) < 6:
            continue
        if ck == ce or (ck.startswith(ce) and len(ce) / len(ck) > 0.7) \
                or (ce.startswith(ck) and len(ck) / len(ce) > 0.7):
            return True
    return False


def minerar(cidade, limite, dry_run):
    nomes_crm, dominios_crm, total = carregar_crm()
    print(f"CRM atual: {total} escolas.")

    encontrados = {}
    for termo in TERMOS:
        print(f"\n🗺️  Maps: {termo} em {cidade}")
        for c in mapa(termo, cidade):
            nome = c.get("name", "").strip()
            if not nome or not eh_escola(nome):
                continue
            if descartar(nome):
                continue
            n = norm(nome)
            if n in nomes_crm or n in encontrados:
                continue
            # dedupe por variante de nome (ex: "Colégio São Paulo - Teresópolis")
            if dominios_de(nomes_crm, dominios_crm, n):
                continue
            # dedupe por domínio de site
            site = c.get("site") or ""
            mdom = re.search(r"https?://(?:www\.)?([^/]+)", site)
            if mdom and mdom.group(1).lower() in dominios_crm:
                continue
            nota, aval = parse_nota(c.get("text"))
            encontrados[n] = {
                "name": nome,
                "cidade": cidade,
                "tel": parse_tel(c.get("text")),
                "site": site or None,
                "nota": nota,
                "avaliacoes": aval,
            }
        time.sleep(3)

    print(f"\n=== {len(encontrados)} escola(s) nova(s) em {cidade} ===")
    itens = list(encontrados.values())[:limite]
    for e in itens:
        print(f"  • {e['name'][:50]:52} tel={e['tel'] or '-':15} nota={e['nota'] or '-'}")

    if dry_run:
        print("\n[DRY-RUN] Nada gravado.")
        return itens

    novos = 0
    for e in itens:
        ig = achar_instagram(e["name"], cidade)
        body = {
            "name": e["name"],
            "projetoId": PROJECT_ID,
            "nomeProjeto": "Garagem do Código — Escolas (Harvey)",
            "cidade": cidade,
            "address": {"addressCity": cidade, "addressCountry": "Brasil"},
            "observacoes": f"Mineração Google Maps — {cidade}"
                           + (f" — nota {e['nota']} ({e['avaliacoes']} avaliações)" if e["nota"] else "")
                           + (f" — IG descoberto: @{ig}" if ig else " — sem Instagram localizado"),
        }
        if e["tel"]:
            body["whatsappContato"] = e["tel"]
        if e["site"]:
            body["domainName"] = {"primaryLinkUrl": e["site"]}
        if ig:
            body["instagramContato"] = ig
        try:
            api("POST", "/companies", body)
            novos += 1
            print(f"  + {e['name'][:45]} (IG: @{ig or '—'})")
        except Exception as ex:
            print(f"  ! erro em {e['name']}: {ex}", file=sys.stderr)
        time.sleep(0.5)

    print(f"\n✅ {novos} escola(s) gravada(s).")
    return itens


def main():
    ap = argparse.ArgumentParser(description="Mineração de escolas via Google Maps")
    ap.add_argument("--cidade")
    ap.add_argument("--fase", choices=["1", "2", "todas"], default="1")
    ap.add_argument("--limite", type=int, default=20)
    ap.add_argument("--dry-run", action="store_true")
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

    print("=== Minerador Google Maps → Twenty CRM ===")
    print(f"Cidades: {', '.join(cidades)} | {'DRY-RUN' if args.dry_run else 'GRAVAÇÃO'}")
    for c in cidades:
        minerar(c, args.limite, args.dry_run)
        time.sleep(3)


if __name__ == "__main__":
    main()
