#!/usr/bin/env python3
"""
Leitor de respostas de e-mail (IMAP) para o funil de vendas.

Task 3 do plano "Funil de Vendas + Leitura Automática de Respostas".
Credenciais em ~/.claude/secrets/devsync-mail.env (IMAP_HOST/PORT/
USERNAME/PASSWORD), mesmo arquivo que email_direct_sender.py usa pro SMTP.

Uso:
  python3 scripts/leitor_email_respostas.py --desde <timestamp unix> --teste
"""
import argparse
import email
import imaplib
import json
import re
import sys
import time
from email.header import decode_header
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path

SECRETS = Path.home() / ".claude/secrets/devsync-mail.env"


def _env_mail() -> dict:
    """Mesmo parser de email_direct_sender._env_smtp(), sem duplicar: lê o
    mesmo .env, que também tem as chaves IMAP_*."""
    if not SECRETS.exists():
        raise FileNotFoundError(f"Arquivo {SECRETS} não encontrado.")
    out = {}
    for linha in SECRETS.read_text().splitlines():
        if "=" in linha and not linha.startswith("#"):
            k, v = linha.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _decodificar(valor) -> str:
    if not valor:
        return ""
    partes = decode_header(valor)
    saida = []
    for texto, cod in partes:
        if isinstance(texto, bytes):
            try:
                saida.append(texto.decode(cod or "utf-8", errors="replace"))
            except Exception:
                saida.append(texto.decode("utf-8", errors="replace"))
        else:
            saida.append(texto)
    return "".join(saida)


def _extrair_corpo(msg) -> str:
    """Prefere text/plain; se só houver text/html, remove tags por regex
    simples (decisão do plano: manter simples, sem lib externa)."""
    corpo_plain, corpo_html = "", ""
    if msg.is_multipart():
        for parte in msg.walk():
            ctype = parte.get_content_type()
            disp = str(parte.get("Content-Disposition") or "")
            if "attachment" in disp:
                continue
            try:
                payload = parte.get_payload(decode=True)
            except Exception:
                payload = None
            if not payload:
                continue
            charset = parte.get_content_charset() or "utf-8"
            texto = payload.decode(charset, errors="replace")
            if ctype == "text/plain" and not corpo_plain:
                corpo_plain = texto
            elif ctype == "text/html" and not corpo_html:
                corpo_html = texto
    else:
        try:
            payload = msg.get_payload(decode=True)
        except Exception:
            payload = None
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            texto = payload.decode(charset, errors="replace")
            if msg.get_content_type() == "text/plain":
                corpo_plain = texto
            else:
                corpo_html = texto

    if corpo_plain.strip():
        return corpo_plain.strip()
    if corpo_html.strip():
        sem_tags = re.sub(r"<[^>]+>", " ", corpo_html)
        sem_tags = re.sub(r"\s+", " ", sem_tags).strip()
        return sem_tags
    return ""


def ler_respostas_email(desde_ts: float, emails_conhecidos: dict) -> list:
    """
    Devolve [{"company_id", "email_remetente", "assunto", "texto",
    "timestamp"}, ...] — uma entrada por e-mail novo recebido de um
    remetente conhecido, desde `desde_ts`.

    `emails_conhecidos`: email_lower -> company_id.
    """
    if not emails_conhecidos:
        return []

    try:
        env = _env_mail()
    except Exception as e:
        print(f"⚠️  secrets de e-mail indisponíveis: {e}", file=sys.stderr)
        return []

    respostas = []
    try:
        m = imaplib.IMAP4_SSL(env["IMAP_HOST"], int(env.get("IMAP_PORT", "993")))
        m.login(env["IMAP_USERNAME"], env["IMAP_PASSWORD"])
        m.select("INBOX")

        # IMAP SINCE usa resolução de DIA (ex: "27-Nov-2026"), não timestamp
        # exato — filtra por timestamp real depois de parsear a data de cada
        # e-mail (ver Step 1 do plano).
        data_busca = time.strftime("%d-%b-%Y", time.gmtime(max(desde_ts, 0)))
        tipo, dados = m.search(None, f'(SINCE "{data_busca}")')
        if tipo != "OK":
            print(f"⚠️  busca IMAP falhou: {tipo}", file=sys.stderr)
            m.logout()
            return []

        ids = dados[0].split() if dados and dados[0] else []
        for msg_id in ids:
            tipo, msg_dados = m.fetch(msg_id, "(RFC822)")
            if tipo != "OK" or not msg_dados or not msg_dados[0]:
                continue
            bruto = msg_dados[0][1]
            msg = email.message_from_bytes(bruto)

            _, remetente = parseaddr(_decodificar(msg.get("From")))
            remetente = (remetente or "").strip().lower()
            cid = emails_conhecidos.get(remetente)
            if not cid:
                continue

            try:
                dt = parsedate_to_datetime(msg.get("Date"))
                ts = dt.timestamp() if dt else time.time()
            except Exception:
                ts = time.time()
            if ts < desde_ts:
                continue

            texto = _extrair_corpo(msg)
            if not texto:
                continue

            respostas.append({
                "company_id": cid,
                "email_remetente": remetente,
                "assunto": _decodificar(msg.get("Subject")),
                "texto": texto,
                "timestamp": ts,
            })

        m.close()
        m.logout()
    except imaplib.IMAP4.error as e:
        print(f"⚠️  erro de login/IMAP: {e}", file=sys.stderr)
        return []
    except Exception as e:
        print(f"⚠️  falha ao ler e-mails: {e}", file=sys.stderr)
        return []

    return respostas


def emails_conhecidos_do_crm() -> dict:
    """email_lower -> company_id, para leads já contatados via e-mail."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from scripts.sync_schools_crm import api, PROJECT_ID
    filt = f'projetoId[eq]:"{PROJECT_ID}"'
    try:
        res = api("GET", f"/companies?filter={filt}&limit=300")
    except Exception as e:
        print(f"⚠️  Falha ao ler o CRM: {e}", file=sys.stderr)
        return {}
    companies = res.get("data", {}).get("companies", [])
    mapa = {}
    for c in companies:
        email_addr = (c.get("emailContato") or "").strip().lower()
        if not email_addr:
            continue
        if (c.get("statusProspeccao") or "") not in ("CONTATO_FEITO", "RESPONDEU",
                                                     "EM_CONVERSA", "CONTATO_INDICADO",
                                                     "REUNIAO_SOLICITADA"):
            continue
        mapa[email_addr] = c["id"]
    return mapa


def main():
    ap = argparse.ArgumentParser(description="Leitor de respostas de e-mail via IMAP")
    ap.add_argument("--desde", type=float, required=True, help="timestamp unix")
    ap.add_argument("--teste", action="store_true", help="só imprime, não processa")
    ap.add_argument("--emails", help="JSON email->company_id (padrão: ler do CRM)")
    args = ap.parse_args()

    emails = json.loads(args.emails) if args.emails else emails_conhecidos_do_crm()
    print(f"Leads monitorados (e-mail): {len(emails)}")

    respostas = ler_respostas_email(args.desde, emails)
    if not respostas:
        print("Nenhuma resposta nova de lead conhecido.")
        return

    print(f"\n=== {len(respostas)} resposta(s) encontrada(s) ===")
    print(json.dumps(respostas, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
