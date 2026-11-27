#!/usr/bin/env python3
"""
Leitor de respostas do WhatsApp para o funil de vendas.

Task 1 do plano "Funil de Vendas + Leitura Automática de Respostas".
WhatsApp já tem infra de leitura pronta via wpp.sh (instância devsync) —
este módulo só casa as mensagens recebidas com os leads conhecidos.

Uso:
  python3 scripts/leitor_whatsapp_respostas.py --desde <timestamp unix> --teste
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

WPP_COMPANY_SLUG = os.environ.get("WPP_COMPANY_SLUG", "")
WPP_BASE_URL = os.environ.get("WPP_BASE_URL", "")
WPP_SH = Path.home() / ".claude/skills/whatsapp-message/wpp.sh"


def _normalizar_numero(numero: str) -> str:
    """Só dígitos — mesma normalização usada em whatsapp_direct_sender.py."""
    return re.sub(r"\D", "", numero or "")


# Cache de resolução @lid -> telefone real. O WhatsApp migrou pro "LID
# addressing mode": mensagens recebidas trazem from/chatId como
# "<numero_interno>@lid" em vez do telefone — o número interno NÃO bate
# com o whatsappContato guardado no CRM. getAllContacts expõe o telefone
# real em formattedName ("+55 21 97109-8107") mesmo para contato @lid.
_CACHE_LID = {"em": 0, "mapa": {}}
_TTL_CACHE_LID = 600  # 10min — contatos não mudam de telefone a cada chamada


def _resolver_lid_para_numero(lid: str) -> str:
    """'172783078252548@lid' ou '172783078252548' -> dígitos do telefone
    real ('5521971098107'), via getAllContacts. '' se não achar."""
    import urllib.request
    user = (lid or "").split("@")[0]
    if not user:
        return ""

    if time.time() - _CACHE_LID["em"] > _TTL_CACHE_LID or not _CACHE_LID["mapa"]:
        try:
            req = urllib.request.Request(
                f"{WPP_BASE_URL}/getAllContacts",
                headers={"User-Agent": "leadify-dashboard/1.0 (uso interno)"})
            with urllib.request.urlopen(req, timeout=20) as r:
                dados = json.loads(r.read().decode("utf-8"))
            itens = dados if isinstance(dados, list) else (dados.get("response") or dados.get("data") or [])
            mapa = {}
            for c in itens:
                cid = c.get("id") or {}
                if cid.get("server") != "lid":
                    continue
                nome_fmt = _normalizar_numero(c.get("formattedName") or "")
                if nome_fmt:
                    mapa[cid.get("user")] = nome_fmt
            _CACHE_LID.update({"em": time.time(), "mapa": mapa})
        except Exception as e:
            print(f"⚠️  falha ao resolver @lid via getAllContacts: {e}", file=sys.stderr)

    return _CACHE_LID["mapa"].get(user, "")


def ler_respostas_whatsapp(desde_ts: float, numeros_conhecidos: dict) -> list:
    """
    Devolve [{"company_id", "numero", "texto", "timestamp"}, ...] — uma
    entrada por mensagem nova recebida (fromMe=False) de um número
    conhecido, desde `desde_ts`.

    `numeros_conhecidos`: numero_limpo (só dígitos) -> company_id.
    """
    if not numeros_conhecidos:
        return []
    if not WPP_SH.exists():
        print(f"⚠️  wpp.sh não encontrado em {WPP_SH}", file=sys.stderr)
        return []

    env = os.environ.copy()
    env["WPP_BASE_URL"] = WPP_BASE_URL
    try:
        res = subprocess.run(
            [str(WPP_SH), "since", str(int(desde_ts)), "--json"],
            env=env, capture_output=True, text=True, timeout=60,
        )
    except subprocess.TimeoutExpired:
        print("⚠️  timeout ao chamar wpp.sh since", file=sys.stderr)
        return []
    except Exception as e:
        print(f"⚠️  erro ao chamar wpp.sh: {e}", file=sys.stderr)
        return []

    if res.returncode != 0:
        print(f"⚠️  wpp.sh since saiu com código {res.returncode}: "
              f"{(res.stderr or '')[:200]}", file=sys.stderr)
        return []

    # wpp.sh anexa um trailer "HTTP_CODE:<n>" depois do corpo JSON (ver
    # wpp.sh:229/360) — remove antes de parsear, senão json.loads falha com
    # "Extra data" por causa dessa linha extra no final.
    corpo = re.sub(r"\nHTTP_CODE:\d+\s*$", "", res.stdout or "").strip()
    try:
        dados = json.loads(corpo)
    except Exception as e:
        print(f"⚠️  resposta de wpp.sh since não é JSON válido: {e}", file=sys.stderr)
        return []

    # O envelope pode ser {"messages": [...]} (formato --json do `since`) ou,
    # em versões antigas da API, um array puro — aceita os dois.
    if isinstance(dados, dict):
        mensagens = dados.get("messages") or []
    elif isinstance(dados, list):
        mensagens = dados
    else:
        mensagens = []

    respostas = []
    for m in mensagens:
        if not isinstance(m, dict):
            continue
        if m.get("fromMe"):
            continue
        texto = (m.get("body") or "").strip()
        if not texto:
            continue
        origem = m.get("from") or m.get("chatId") or ""
        if origem.endswith("@lid"):
            numero = _resolver_lid_para_numero(origem)
        else:
            numero = _normalizar_numero(origem)
        if not numero:
            continue
        cid = None
        # casa pelo sufixo: o remetente pode vir com código de país completo
        # ou o CRM só ter o número local — tenta exato, depois sufixo.
        if numero in numeros_conhecidos:
            cid = numeros_conhecidos[numero]
        else:
            for num_crm, c in numeros_conhecidos.items():
                if num_crm and (numero.endswith(num_crm) or num_crm.endswith(numero)):
                    cid = c
                    break
        if not cid:
            continue
        ts = m.get("t")
        try:
            ts = float(ts)
        except (TypeError, ValueError):
            ts = time.time()
        if ts < desde_ts:
            continue
        respostas.append({
            "company_id": cid,
            "numero": numero,
            "texto": texto,
            "timestamp": ts,
        })

    return respostas


def numeros_conhecidos_do_crm() -> dict:
    """numero_limpo -> company_id, para leads já contatados via WhatsApp."""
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
        wa = _normalizar_numero(c.get("whatsappContato") or "")
        if not wa:
            continue
        if (c.get("statusProspeccao") or "") not in ("CONTATO_FEITO", "RESPONDEU",
                                                     "EM_CONVERSA", "CONTATO_INDICADO",
                                                     "REUNIAO_SOLICITADA"):
            continue
        mapa[wa] = c["id"]
    return mapa


def main():
    ap = argparse.ArgumentParser(description="Leitor de respostas de WhatsApp")
    ap.add_argument("--desde", type=float, required=True, help="timestamp unix")
    ap.add_argument("--teste", action="store_true", help="só imprime, não processa")
    ap.add_argument("--numeros", help="JSON numero->company_id (padrão: ler do CRM)")
    args = ap.parse_args()

    numeros = json.loads(args.numeros) if args.numeros else numeros_conhecidos_do_crm()
    print(f"Leads monitorados (WhatsApp): {len(numeros)}")

    respostas = ler_respostas_whatsapp(args.desde, numeros)
    if not respostas:
        print("Nenhuma resposta nova de lead conhecido.")
        return

    print(f"\n=== {len(respostas)} resposta(s) encontrada(s) ===")
    print(json.dumps(respostas, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
