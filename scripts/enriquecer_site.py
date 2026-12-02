#!/usr/bin/env python3
"""
Enriquecedor de site institucional para escolas no Twenty CRM.

Propósito:
A mineração original (miner_escolas.py) captura nome + Instagram via SearXNG,
mas não o site oficial — então email_miner.py (que extrai e-mail varrendo o
site) fica sem o que fazer pra maioria dos leads: sem domainName.primaryLinkUrl
cadastrado, não há onde buscar o e-mail.

Este script fecha esse gap: busca "<nome da escola> site oficial <cidade>" no
SearXNG, valida o 1º resultado plausível (domínio próprio, não rede social /
agregador), grava em domainName.primaryLinkUrl, e — se --email estiver
ligado (default) — já chama minerar_email_site() pra tentar extrair o e-mail
na mesma passada, sem precisar rodar email_miner.py depois.

Determinístico: sem LLM. Mesma filosofia do email_miner.py (heurística de
domínio + lista negra de agregadores/redes sociais).

Uso:
  python3 scripts/enriquecer_site.py --cidade "Buenos Aires" --limite 20 --dry-run
  python3 scripts/enriquecer_site.py --cidade "Buenos Aires" --limite 20
  python3 scripts/enriquecer_site.py --limite 50            # todas as cidades, sem filtro
  python3 scripts/enriquecer_site.py --limite 50 --sem-email  # só site, pula a extração de e-mail
"""

import argparse
import html
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.sync_schools_crm import api, PROJECT_ID
from scripts.email_miner import (
    minerar_email_site, normalizar_url, extrair_dominio,
    buscar_pagina, CONTACT_PATHS,
)

# Campos típicos de formulário de contato — basta achar name/id/placeholder
# batendo um desses termos dentro de uma tag <form> pra considerar "tem
# formulário de contato". Não tenta submeter nada, só detecta a existência
# (o disparo em si continua manual/fora do escopo deste script).
_CAMPOS_FORM_CONTATO = re.compile(
    r'(?:name|id|placeholder)\s*=\s*["\']?[^"\'>]*('
    r'email|e-mail|mensagem|message|assunto|subject|nome|name|telefone|phone'
    r')[^"\'>]*["\']?',
    re.IGNORECASE,
)
_TAG_FORM = re.compile(r"<form\b", re.IGNORECASE)

# href="tel:...": a fonte mais confiável — é o próprio navegador/site
# marcando aquilo como telefone clicável, não texto solto que pode ser
# qualquer coisa (CSS, hash, ID de componente).
_TEL_HREF_REGEX = re.compile(r'href=["\']tel:([^"\']+)["\']', re.IGNORECASE)

# Fallback pra quando não há tel: — exige a palavra-chave ANTES do número
# (não opcional, ao contrário da 1ª versão deste regex, que pegava
# qualquer sequência de 10-15 dígitos no HTML cru — inclusive dentro de
# classes CSS tipo "vc_custom_1452543019556" do WPBakery, bug encontrado
# 2026-11-30 testando em smpilar.es).
_TELEFONE_PROXIMO_REGEX = re.compile(
    r'(?:tel(?:efone|éfono)?|phone|whats\s?app|contacto|contato)'
    r'[^0-9+]{0,20}'
    r'(\+?\d[\d\s().-]{7,18}\d)',
    re.IGNORECASE,
)

_TAGS_RUIDO_REGEX = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)


def extrair_telefone_candidato(html_text):
    """Procura telefone de duas formas, nessa ordem de confiança: (1)
    href="tel:..." — marcação explícita do próprio site, mais confiável;
    (2) número com 10-15 dígitos logo após uma palavra-chave (tel/phone/
    whatsapp/contato) no texto, com <script>/<style> removidos antes pra
    não capturar ruído de CSS/JS. Retorna só os dígitos, ou None. Não
    valida DDD/país — isso fica pra revisão humana antes de qualquer
    disparo (este script nunca dispara nada sozinho)."""
    if not html_text:
        return None

    sem_ruido = _TAGS_RUIDO_REGEX.sub("", html_text)

    m = _TEL_HREF_REGEX.search(sem_ruido)
    if m:
        digitos = re.sub(r"\D", "", m.group(1))
        if 8 <= len(digitos) <= 15:
            return digitos

    m = _TELEFONE_PROXIMO_REGEX.search(sem_ruido)
    if m:
        digitos = re.sub(r"\D", "", m.group(1))
        if 8 <= len(digitos) <= 15:
            return digitos

    return None


_META_DESC_REGEX = re.compile(
    r'<meta\s+(?:[^>]*\bname=["\']description["\'][^>]*\bcontent=["\']([^"\']+)["\']'
    r'|[^>]*\bcontent=["\']([^"\']+)["\'][^>]*\bname=["\']description["\'])',
    re.IGNORECASE,
)
_TITLE_REGEX = re.compile(r"<title[^>]*>([^<]+)</title>", re.IGNORECASE)
_OG_DESC_REGEX = re.compile(
    r'<meta\s+(?:[^>]*\bproperty=["\']og:description["\'][^>]*\bcontent=["\']([^"\']+)["\']'
    r'|[^>]*\bcontent=["\']([^"\']+)["\'][^>]*\bproperty=["\']og:description["\'])',
    re.IGNORECASE,
)


def extrair_gancho_personalizacao(html_text):
    """Pega um trecho de texto distintivo da página (og:description, meta
    description ou <title>, nessa ordem de preferência — og:description
    costuma ser a frase de efeito que a própria escola escolheu pra se
    descrever) pra servir de material bruto ao escrever a copy de contato
    ('vi que vocês têm X', 'parabéns pelo projeto Y'). Não decide nada
    sozinho — só devolve o texto cru pra humano/LLM usar depois. None se
    não achar nada melhor que ruído de template."""
    if not html_text:
        return None
    texto = html.unescape(html_text)

    for regex in (_OG_DESC_REGEX, _META_DESC_REGEX):
        m = regex.search(texto)
        if m:
            trecho = (m.group(1) or m.group(2) or "").strip()
            if len(trecho) >= 20:  # descarta placeholder vazio/curto demais
                return trecho[:280]

    m = _TITLE_REGEX.search(texto)
    if m:
        trecho = m.group(1).strip()
        if len(trecho) >= 8:
            return trecho[:280]

    return None


def buscar_bio_instagram(handle):
    """Reaproveita o padrão já confirmado nesta sessão (curl + og:description
    público, sem login) pra puxar a bio/descrição do perfil do Instagram
    como gancho de personalização alternativo ao site."""
    if not handle:
        return None
    url = f"https://www.instagram.com/{handle.lstrip('@')}/"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            conteudo = r.read().decode("utf-8", errors="ignore")
    except Exception:
        return None
    return extrair_gancho_personalizacao(conteudo)

SEARX = os.environ.get("SEARX_URL", "")
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"

# Domínios que nunca são "o site oficial da escola" — redes sociais,
# agregadores de busca de escola, diretórios genéricos. Mesmo espírito da
# IGNORED_DOMAINS do email_miner.py, mas focado em descartar RESULTADO DE
# BUSCA, não e-mail.
DOMINIOS_NAO_OFICIAIS = {
    "instagram.com", "facebook.com", "twitter.com", "x.com", "youtube.com",
    "linkedin.com", "tiktok.com", "wa.me", "whatsapp.com",
    "google.com", "maps.google.com", "goo.gl",
    "melhorescola.com.br", "querobolsa.com.br", "escol.as",
    "qedu.org.br", "guiadoestudante.abril.com.br",
    "wikipedia.org", "yelp.com", "tripadvisor.com",
    "cnpja.com", "econodata.com.br",
}


def _normalizar_cidade_busca(cidade):
    return (cidade or "").strip()


_STOPWORDS_NOME = {
    "de", "da", "do", "das", "dos", "e", "a", "o", "la", "el", "los", "las",
    "colegio", "colégio", "escola", "escuela", "centro", "educacional",
    "educativo", "institucional", "instituto", "privado", "particular",
    "jardim", "jardín", "infantil", "primaria", "primária", "secundaria",
    "i", "ii", "iii",
}


def _palavras_significativas(nome):
    """Tokeniza o nome da escola e descarta termos genéricos demais
    ('colégio', 'escola', 'de', 'da'...) que não ajudam a confirmar se um
    resultado de busca é realmente sobre ESSA escola específica."""
    import unicodedata
    tokens = re.findall(r"[a-zA-ZÀ-ÿ]+", nome.lower())
    out = []
    for t in tokens:
        norm = "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c))
        if norm not in _STOPWORDS_NOME and len(norm) >= 3:
            out.append(norm)
    return out


def _resultado_bate_com_escola(titulo, url, palavras):
    """Confirma que o resultado de busca é mesmo sobre a escola — exige que
    ao menos 1 palavra significativa do nome apareça no título OU no
    domínio da URL. Sem isso, 'site oficial' vira ruído de qualquer coisa
    que o buscador devolver (visto na prática: Reddit, site de visto
    americano, Google Gemini — nenhum relacionado à query)."""
    if not palavras:
        return True  # nome só tinha termos genéricos, não dá pra filtrar melhor
    titulo_norm = (titulo or "").lower()
    dominio = extrair_dominio(url)
    import unicodedata
    titulo_sem_acento = "".join(c for c in unicodedata.normalize("NFKD", titulo_norm) if not unicodedata.combining(c))
    for p in palavras:
        if p in titulo_sem_acento or p in dominio:
            return True
    return False


def buscar_site_oficial(nome_escola, cidade=None):
    """Busca 'nome + site oficial [+ cidade]' no SearXNG e devolve a 1ª URL
    plausível: domínio próprio (fora da lista negra) E cujo título/domínio
    realmente cite alguma palavra do nome da escola — sem essa checagem o
    1º resultado "não é rede social" pode ser qualquer coisa irrelevante
    que o buscador trouxe (bug visto na prática: Reddit, site de visto
    americano). None se nada bater."""
    if not SEARX:
        raise RuntimeError(
            "SEARX_URL não configurada (variável de ambiente ausente/vazia) — "
            "a busca de site não tem pra onde ir."
        )
    query = f"{nome_escola} site oficial"
    if cidade:
        query += f" {cidade}"

    params = urllib.parse.urlencode({"q": query, "format": "json"})
    req = urllib.request.Request(
        f"{SEARX}?{params}",
        headers={"User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            import json
            dados = json.loads(r.read().decode("utf-8"))
    except Exception:
        return None

    palavras = _palavras_significativas(nome_escola)
    for item in dados.get("results", []):
        url = item.get("url") or ""
        dominio = extrair_dominio(url)
        if not dominio:
            continue
        if any(dominio == d or dominio.endswith("." + d) for d in DOMINIOS_NAO_OFICIAIS):
            continue
        if not _resultado_bate_com_escola(item.get("title"), url, palavras):
            continue
        return url
    return None


def detectar_formulario_contato(site_url):
    """Varre home + subcaminhos de contato do site (mesmas rotas que
    minerar_email_site já testa) procurando um <form> com campos típicos de
    contato (nome/email/mensagem/telefone). Retorna a URL da página onde
    achou, ou None. Não extrai nem submete nada — só confirma que existe um
    canal alternativo de contato quando não há e-mail publicado."""
    base_url = normalizar_url(site_url)
    if not base_url:
        return None

    for path in CONTACT_PATHS:
        if path == "":
            target_url = base_url
        else:
            parsed = urllib.parse.urlparse(base_url)
            target_url = f"{parsed.scheme}://{parsed.netloc}{path}"

        conteudo = buscar_pagina(target_url)
        if not conteudo:
            continue

        for form_match in _TAG_FORM.finditer(conteudo):
            # pega um trecho generoso após a tag <form> (campos costumam vir
            # logo em seguida) e procura campos de contato nele
            trecho = conteudo[form_match.start(): form_match.start() + 4000]
            fim_form = trecho.lower().find("</form>")
            if fim_form != -1:
                trecho = trecho[:fim_form]
            if _CAMPOS_FORM_CONTATO.search(trecho):
                return target_url

    return None


def buscar_escolas_sem_site(limite=None, cidade=None):
    """Pagina o CRM inteiro (bug de corte em 200 já visto em
    orquestra_validacao.py — replica a paginação correta aqui) e devolve
    escolas sem domainName.primaryLinkUrl, opcionalmente filtradas por
    cidade."""
    todos = []
    cursor = None
    for _ in range(50):
        path = f'/companies?filter=projetoId[eq]:"{PROJECT_ID}"&limit=250'
        if cursor:
            path += f"&starting_after={cursor}"
        res = api("GET", path)
        pagina = res.get("data", {}).get("companies", [])
        todos.extend(pagina)
        page_info = res.get("pageInfo", {})
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")

    alvos = []
    for c in todos:
        status = (c.get("statusProspeccao") or "").upper()
        if status == "DESCARTADO":
            continue  # falso-positivo já identificado — não gasta tempo/requests nele
        domain_info = c.get("domainName") or {}
        site = domain_info.get("primaryLinkUrl") if isinstance(domain_info, dict) else domain_info
        if (site or "").strip():
            continue  # já tem site — email_miner.py cuida desse
        if cidade and (c.get("cidade") or "").strip().lower() != cidade.strip().lower():
            continue
        alvos.append({
            "id": c["id"],
            "nome": c.get("name") or "",
            "cidade": c.get("cidade"),
            "email_atual": (c.get("emailContato") or "").strip(),
            "whatsapp_atual": (c.get("whatsappContato") or "").strip(),
            "instagram": (c.get("instagramContato") or "").strip(),
            "observacoes_atuais": c.get("observacoes") or "",
        })
        if limite and len(alvos) >= limite:
            break
    return alvos


def main():
    ap = argparse.ArgumentParser(description="Enriquecedor de site institucional via SearXNG")
    ap.add_argument("--cidade", help="processa só os leads desta cidade")
    ap.add_argument("--limite", type=int, help="máximo de leads nesta rodada")
    ap.add_argument("--dry-run", action="store_true", help="não grava no CRM")
    ap.add_argument("--sem-email", action="store_true",
                    help="pula a extração de e-mail dentro do site")
    ap.add_argument("--sem-telefone", action="store_true",
                    help="pula a extração de telefone/WhatsApp candidato do site")
    ap.add_argument("--sem-formulario", action="store_true",
                    help="pula a detecção de formulário de contato")
    ap.add_argument("--sem-gancho", action="store_true",
                    help="pula a extração de gancho de personalização (bio/meta do site)")
    ap.add_argument("--pausa", type=float, default=2.0, help="segundos entre escolas")
    args = ap.parse_args()

    print("=== Enriquecedor de Site Institucional ===")
    print(f"Modo: {'DRY-RUN' if args.dry_run else 'GRAVAÇÃO'} no CRM")

    alvos = buscar_escolas_sem_site(limite=args.limite, cidade=args.cidade)
    if not alvos:
        print("Nenhuma escola sem site encontrada" +
              (f" em {args.cidade}" if args.cidade else "") + ".")
        return

    print(f"Leads a processar: {len(alvos)}\n")

    sites_achados = 0
    emails_achados = 0
    telefones_achados = 0
    formularios_achados = 0
    ganchos_achados = 0
    sem_resultado = 0

    for idx, escola in enumerate(alvos, start=1):
        nome = escola["nome"]
        cidade = escola["cidade"]
        print(f"[{idx}/{len(alvos)}] {nome} ({cidade or '?'})")

        try:
            site = buscar_site_oficial(nome, cidade)
        except Exception as e:
            print(f"  ⚠️  busca falhou: {e}")
            sem_resultado += 1
            if idx < len(alvos):
                time.sleep(args.pausa)
            continue

        if not site:
            print("  ❌ nenhum site oficial plausível encontrado")
            sem_resultado += 1
            if idx < len(alvos):
                time.sleep(args.pausa)
            continue

        print(f"  🌐 site: {site}")
        sites_achados += 1

        patch = {"domainName": {"primaryLinkUrl": site}}
        notas_novas = []  # linhas de observação — o que achamos e por quê

        # Página home já serve pra telefone/formulário/gancho sem baixar de
        # novo — só e-mail varre subcaminhos extras (minerar_email_site já
        # faz isso sozinho, mantém a lógica original intacta).
        home_html = buscar_pagina(normalizar_url(site))

        if not args.sem_email and not escola["email_atual"]:
            try:
                email_encontrado, url_origem = minerar_email_site(site)
            except Exception as e:
                email_encontrado, url_origem = None, None
                print(f"  ⚠️  extração de e-mail falhou: {str(e)[:120]}")
            if email_encontrado:
                print(f"  📧 e-mail: {email_encontrado} (fonte: {url_origem})")
                patch["emailContato"] = email_encontrado
                notas_novas.append(f"e-mail minerado do site ({url_origem})")
                emails_achados += 1

        # Telefone/WhatsApp — só se a escola ainda não tem um cadastrado.
        # Nunca substitui o que já existe; nunca dispara nada sozinho, só
        # grava como candidato pra revisão/uso manual depois.
        if not args.sem_telefone and not escola["whatsapp_atual"] and home_html:
            tel = extrair_telefone_candidato(home_html)
            if tel:
                print(f"  📞 telefone candidato: {tel} (extraído do site, SEM confirmação de WhatsApp)")
                notas_novas.append(f"telefone candidato (site, não confirmado): {tel}")
                telefones_achados += 1

        # Formulário de contato — alternativa quando não há e-mail (achado
        # ou pré-existente). Só registra a existência, não submete nada.
        tem_email_final = bool(patch.get("emailContato") or escola["email_atual"])
        if not args.sem_formulario and not tem_email_final:
            try:
                url_form = detectar_formulario_contato(site)
            except Exception as e:
                url_form = None
                print(f"  ⚠️  detecção de formulário falhou: {str(e)[:120]}")
            if url_form:
                print(f"  📝 formulário de contato encontrado: {url_form}")
                notas_novas.append(f"formulário de contato no site: {url_form}")
                formularios_achados += 1

        # Gancho de personalização — site primeiro (geralmente mais formal/
        # institucional), Instagram como fallback se o site não deu nada.
        if not args.sem_gancho:
            gancho = extrair_gancho_personalizacao(home_html) if home_html else None
            if not gancho and escola["instagram"]:
                try:
                    gancho = buscar_bio_instagram(escola["instagram"])
                except Exception:
                    gancho = None
            if gancho:
                print(f"  💡 gancho de personalização: {gancho[:100]}")
                notas_novas.append(f"gancho p/ copy: \"{gancho}\"")
                ganchos_achados += 1

        if notas_novas:
            obs_antiga = escola["observacoes_atuais"]
            nota_bloco = " | ".join(notas_novas)
            obs_final = f"{obs_antiga} | {nota_bloco}".strip(" |") if obs_antiga else nota_bloco
            patch["observacoes"] = obs_final[:1000]  # Twenty trunca em 1000

        if args.dry_run:
            print(f"  [DRY-RUN] gravaria: {patch}")
        else:
            try:
                api("PATCH", f"/companies/{escola['id']}", patch)
                print("  ✅ CRM atualizado")
            except Exception as e:
                print(f"  🛑 erro ao gravar no CRM: {e}")

        if idx < len(alvos):
            time.sleep(args.pausa)

    print("\n=== RESUMO ===")
    print(f"  Sites encontrados     : {sites_achados}/{len(alvos)}")
    print(f"  E-mails extraídos     : {emails_achados}")
    print(f"  Telefones candidatos  : {telefones_achados}")
    print(f"  Formulários de contato: {formularios_achados}")
    print(f"  Ganchos de copy       : {ganchos_achados}")
    print(f"  Sem resultado         : {sem_resultado}")


if __name__ == "__main__":
    main()
