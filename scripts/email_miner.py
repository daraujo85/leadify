#!/usr/bin/env python3
"""
Minerador determinístico de e-mails institucionais de escolas no Twenty CRM.

Propósito:
Aumentar a cobertura de e-mail no CRM para viabilizar o canal de contato direto
por e-mail (email_direct_sender.py). Muitas escolas possuem website cadastrado
em `domainName.primaryLinkUrl`, mas o campo `emailContato` ainda está vazio/nulo.
Este script extrai e-mails de contato varrendo o site institucional de forma
estritamente determinística (sem consumo de IA/LLMs).

Uso:
  python3 scripts/email_miner.py --limit 10 --dry-run
  python3 scripts/email_miner.py --limit 10
"""

import argparse
import html
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# Permite importar helpers do projeto mesmo rodando de qualquer diretório
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.sync_schools_crm import api, PROJECT_ID

USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
HTTP_TIMEOUT = 15

# Subcaminhos frequentes de páginas com informações de contato
CONTACT_PATHS = [
    "",              # Home page
    "/contato",
    "/fale-conosco",
    "/contact",
    "/faleconosco",
    "/fale-conosco/",
    "/contato/",
]

# Regex para e-mail padrão RFC-like simplificado no HTML
EMAIL_REGEX = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")

# Regex específico para extração de mailto:
MAILTO_REGEX = re.compile(r'href=[\'"]mailto:([^\'"? ]+)', re.IGNORECASE)

# Domínios de infraestrutura, analytics ou plataformas que não são a escola
IGNORED_DOMAINS = {
    "sentry.io",
    "wixpress.com",
    "godaddy.com",
    "wordpress.com",
    "wordpress.org",
    "schema.org",
    "w3.org",
    "google.com",
    "googleapis.com",
    "gstatic.com",
    "facebook.com",
    "instagram.com",
    "twitter.com",
    "youtube.com",
    "gravatar.com",
    "cloudflare.com",
    "recaptcha.net",
    "domain.com",
    "example.com",
    "email.com",
    "seusite.com.br",
    "seusite.com",
}

# Prefixos e e-mails placeholders comuns em templates web
PLACEHOLDER_EMAILS = {
    "email@example.com",
    "seu@email.com",
    "nome@dominio.com",
    "contato@dominio.com",
    "contato@seusite.com.br",
    "contato@seusite.com",
    "user@domain.com",
    "admin@domain.com",
    "info@domain.com",
    "test@test.com",
}

# Extensões falsas capturadas por regex ao bater em nomes de arquivo ou tags
INVALID_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".ico",
    ".css", ".js", ".map", ".woff", ".woff2", ".ttf", ".eot",
    ".mp4", ".mp3", ".pdf", ".zip"
)

# Prefixos de e-mail institucional prioritários para escolas
PREFERRED_PREFIXES = (
    "contato",
    "secretaria",
    "atendimento",
    "admissao",
    "admissoes",
    "matricula",
    "matriculas",
    "financeiro",
    "direcao",
    "pedagogico",
    "colegio",
    "escola",
    "comunicacao",
    "ouvidoria",
)


def normalizar_url(raw_url):
    """Garante schema http/https e remove espaços."""
    if not raw_url:
        return ""
    url = raw_url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url.rstrip("/")


def extrair_dominio(url):
    """Extrai o domínio base (sem subdomínio www) para conferência de pertinência."""
    try:
        parsed = urllib.parse.urlparse(normalizar_url(url))
        hostname = (parsed.hostname or "").lower()
        if hostname.startswith("www."):
            hostname = hostname[4:]
        return hostname
    except Exception:
        return ""


def extrair_dominio_email(email):
    """Extrai o domínio do e-mail."""
    if "@" in email:
        return email.split("@", 1)[1].lower()
    return ""


def e_email_valido(email):
    """Verifica se o e-mail não é falso positivo de regex, placeholder ou serviço de terceiros."""
    if not email or "@" not in email:
        return False

    email = email.strip().lower().rstrip(".,;:/)")
    if len(email) < 6 or len(email) > 100:
        return False

    for ext in INVALID_EXTENSIONS:
        if email.endswith(ext):
            return False

    if email in PLACEHOLDER_EMAILS:
        return False

    dominio = extrair_dominio_email(email)
    if not dominio or "." not in dominio:
        return False

    # Filtra domínios de terceiros ou se terminar com domínio ignorado
    for ign in IGNORED_DOMAINS:
        if dominio == ign or dominio.endswith("." + ign):
            return False

    return True


def buscar_pagina(url):
    """Faz requisição HTTP GET retornando o HTML ou None se falhar."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
        }
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            content_type = resp.headers.get("Content-Type", "")
            if "text" not in content_type and "html" not in content_type:
                return None
            body = resp.read()
            # Tenta decodificar UTF-8 com fallback para latin-1
            try:
                return body.decode("utf-8")
            except UnicodeDecodeError:
                return body.decode("latin-1", errors="ignore")
    except Exception:
        return None


def extrair_candidatos(html_text):
    """Extrai e-mails de mailto: e via regex do HTML cru."""
    if not html_text:
        return set(), set()

    # Desescapa entidades HTML (&amp;, &#64;, etc)
    texto = html.unescape(html_text)

    # 1. Links mailto:
    mailtos = set()
    for m in MAILTO_REGEX.findall(texto):
        # Remove parâmetros de query tipo ?subject=...
        limpo = m.split("?")[0].strip().lower().rstrip(".,;:/)")
        if e_email_valido(limpo):
            mailtos.add(limpo)

    # 2. Regex solto no HTML
    regex_emails = set()
    for r in EMAIL_REGEX.findall(texto):
        limpo = r.strip().lower().rstrip(".,;:/)")
        if e_email_valido(limpo):
            regex_emails.add(limpo)

    return mailtos, regex_emails


def pontuar_email(email, mailto_set, domain_base):
    """
    Pontuação determinística para escolher o melhor e-mail:
    Hierarquia de prioridade:
      1) mailto: com prefixo típico e do domínio da escola (100 pts)
      2) mailto: do domínio da escola (80 pts)
      3) regex com prefixo típico do domínio da escola (70 pts)
      4) qualquer regex do domínio da escola (60 pts)
      5) mailto: com prefixo típico mas domínio genérico/externo (ex: gmail) (40 pts)
      6) mailto: qualquer (30 pts)
      7) regex com prefixo típico (20 pts)
      8) regex qualquer (10 pts)
    """
    is_mailto = email in mailto_set
    prefix = email.split("@")[0].lower()
    email_dom = extrair_dominio_email(email)

    has_pref_prefix = any(prefix == p or prefix.startswith(p) for p in PREFERRED_PREFIXES)

    # Bate com o domínio da escola?
    is_same_domain = False
    if domain_base:
        if email_dom == domain_base or email_dom.endswith("." + domain_base):
            is_same_domain = True
        # Casos onde o domínio da escola é colegiox.com.br e site é www.colegiox.com.br
        elif domain_base.endswith(email_dom):
            is_same_domain = True

    score = 0
    if is_same_domain:
        if is_mailto and has_pref_prefix:
            score = 100
        elif is_mailto:
            score = 80
        elif has_pref_prefix:
            score = 70
        else:
            score = 60
    else:
        if is_mailto and has_pref_prefix:
            score = 40
        elif is_mailto:
            score = 30
        elif has_pref_prefix:
            score = 20
        else:
            score = 10

    return score


def minerar_email_site(site_url):
    """
    Varre o site institucional (home e subcaminhos de contato) e retorna o melhor e-mail encontrado.
    Retorna (email_encontrado, url_origem) ou (None, None).
    """
    base_url = normalizar_url(site_url)
    domain_base = extrair_dominio(base_url)
    if not base_url or not domain_base:
        return None, None

    all_mailtos = set()
    all_regex = set()
    url_origem = None

    for path in CONTACT_PATHS:
        # Monta URL completa do endpoint de teste
        if path == "":
            target_url = base_url
        else:
            parsed = urllib.parse.urlparse(base_url)
            target_url = f"{parsed.scheme}://{parsed.netloc}{path}"

        conteudo = buscar_pagina(target_url)
        if not conteudo:
            continue

        mailtos, regex_emails = extrair_candidatos(conteudo)
        if mailtos or regex_emails:
            all_mailtos.update(mailtos)
            all_regex.update(regex_emails)
            if not url_origem:
                url_origem = target_url

            # Se já achou mailto com prefixo prioritário do próprio domínio, pode parar antecipadamente
            candidatos_locais = mailtos.union(regex_emails)
            tem_ouro = any(pontuar_email(e, mailtos, domain_base) >= 80 for e in candidatos_locais)
            if tem_ouro:
                break

    todos = all_mailtos.union(all_regex)
    if not todos:
        return None, None

    # Ordena pelo score decrescente e escolhe o melhor
    ranqueados = sorted(todos, key=lambda e: pontuar_email(e, all_mailtos, domain_base), reverse=True)
    melhor_email = ranqueados[0]
    return melhor_email, url_origem or base_url


def buscar_escolas_alvo(limit=10):
    """
    Busca no Twenty CRM escolas do projeto que possuem domainName.primaryLinkUrl
    preenchido e emailContato vazio ou nulo.
    """
    filt = f'projetoId[eq]:"{PROJECT_ID}"'
    # Busca companies do projeto (até 100 por chamada)
    res = api("GET", f"/companies?filter={filt}&limit=100")
    companies = res.get("data", {}).get("companies", [])

    alvos = []
    for c in companies:
        email = (c.get("emailContato") or "").strip()
        if email:
            continue

        domain_info = c.get("domainName") or {}
        site = ""
        if isinstance(domain_info, dict):
            site = domain_info.get("primaryLinkUrl") or ""
        elif isinstance(domain_info, str):
            site = domain_info

        if site and site.strip():
            alvos.append({
                "id": c.get("id"),
                "name": c.get("name", "Sem nome"),
                "site": site.strip(),
                "observacoes": c.get("observacoes") or "",
            })
            if len(alvos) >= limit:
                break

    return alvos


def main():
    parser = argparse.ArgumentParser(
        description="Minerador determinístico de e-mails institucionais de escolas no Twenty CRM"
    )
    parser.add_argument("--limit", type=int, default=10, help="Quantidade de escolas a processar (default: 10)")
    parser.add_argument("--dry-run", action="store_true", help="Não grava no CRM, apenas simula a mineração")
    args = parser.parse_args()

    print("=== Minerador Determinístico de E-mails Institucionais ===")
    print(f"Modo: {'DRY-RUN (Simulação)' if args.dry_run else 'PRODUÇÃO (Atualização Real do CRM)'}")
    print(f"Limite: {args.limit} escolas")

    alvos = buscar_escolas_alvo(limit=args.limit)
    if not alvos:
        print("Nenhuma escola encontrada com website cadastrado e e-mail pendente.")
        return

    print(f"Encontradas {len(alvos)} escolas candidatas para mineração.\n")

    sucessos = []
    falhas = []

    for idx, escola in enumerate(alvos, start=1):
        cid = escola["id"]
        nome = escola["name"]
        site = escola["site"]

        print(f"[{idx}/{len(alvos)}] {nome}")
        print(f"  🌐 Site: {site}")

        try:
            email_encontrado, url_origem = minerar_email_site(site)
        except Exception as e:
            print(f"  ⚠️ Erro inesperado ao raspar site: {str(e)[:120]}")
            falhas.append((nome, site, f"Erro: {str(e)[:50]}"))
            continue

        if email_encontrado:
            print(f"  📧 Encontrado: {email_encontrado} (fonte: {url_origem})")
            sucessos.append((nome, email_encontrado))

            agora_fmt = time.strftime("%d/%m/%Y %H:%M")
            nova_obs = f"E-mail minerado automaticamente do site {url_origem} em {agora_fmt}"
            obs_antiga = escola.get("observacoes", "")
            obs_final = f"{obs_antiga} | {nova_obs}".strip(" |") if obs_antiga else nova_obs

            if not args.dry_run:
                try:
                    api("PATCH", f"/companies/{cid}", {
                        "emailContato": email_encontrado,
                        "observacoes": obs_final,
                    })
                    print("  ✅ Twenty CRM atualizado com sucesso!")
                except Exception as e:
                    print(f"  🛑 Erro ao atualizar CRM: {e}")
            else:
                print("  [DRY-RUN] Simulação: gravaria emailContato e observações no CRM.")
        else:
            print("  ❌ Nenhum e-mail institucional válido localizado.")
            falhas.append((nome, site, "Nenhum e-mail válido encontrado"))

    # Relatório Final
    print("\n" + "=" * 55)
    print("RELATÓRIO FINAL DA MINERAÇÃO")
    print("=" * 55)
    print(f"Total de escolas processadas : {len(alvos)}")
    print(f"E-mails encontrados e gravados: {len(sucessos)}")
    print(f"Escolas sem e-mail localizado : {len(falhas)}")

    if falhas:
        print("\nLista de escolas não localizadas (para checagem manual posterior):")
        for nome_f, site_f, motivo_f in falhas:
            print(f"  - {nome_f} ({site_f}) -> {motivo_f}")
    print("=" * 55)


if __name__ == "__main__":
    main()
