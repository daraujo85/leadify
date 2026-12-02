#!/usr/bin/env python3
"""
Orquestração da validação de leads em lote.

Liga o validador (cascata JEV → heurística → modelo local) ao Twenty CRM:

  1. Lê do CRM os leads com Instagram e ainda não validados
  2. Valida cada um abrindo o perfil no Chrome logado
  3. Grava o veredito de volta (statusProspeccao + observacoes)
  4. Salva progresso em disco: se cair, retoma de onde parou

A extração continua sendo determinística e não é tocada. Esta é a rodada de
refino: separar quem é lead real de quem só tem nome parecido.

Status gravados no CRM:
  APROVADO    — perfil confirmado como sendo do alvo; pode receber DM
  DESCARTADO  — perfil não corresponde; nunca abordar
  REVISAR     — ambíguo; um humano decide
  (inalterado) — falha de acesso (perfil privado, erro de rede); tentar depois

Uso:
  python3 scripts/orquestra_validacao.py --alvo escola --limite 10 --dry-run
  python3 scripts/orquestra_validacao.py --alvo escola            # todos
  python3 scripts/orquestra_validacao.py --resumo                  # só o placar
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.sync_schools_crm import api, PROJECT_ID
from scripts.valida_perfil_ig import validar_handle

AQUI = Path(__file__).resolve().parent.parent
PROGRESSO = AQUI / ".validacao-progresso.json"
# Estado ao vivo para o dashboard: qual lead está sendo processado agora.
ESTADO = AQUI / ".validacao-estado.json"


def escrever_estado(**campos):
    """Grava o estado atual da execução. O dashboard lê este arquivo."""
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

# Mapeia veredito do validador -> status no CRM
MAPA_STATUS = {
    "ALVO": "APROVADO",
    "FORA": "DESCARTADO",
    "INCERTO": "REVISAR",
    # INACESSIVEL e TIMEOUT não alteram o status no CRM: podem ser temporários
}

# Vereditos que valem nova tentativa em rodada futura
RETENTAVEIS = ("TIMEOUT", "INACESSIVEL")

JA_VALIDADOS = ("APROVADO", "DESCARTADO", "REVISAR")


# ── progresso (retomada) ───────────────────────────────────────────────────

def carregar_progresso():
    if PROGRESSO.exists():
        try:
            return json.loads(PROGRESSO.read_text())
        except Exception:
            pass
    return {"concluidos": {}, "iniciado_em": time.strftime("%Y-%m-%dT%H:%M:%S")}


def salvar_progresso(p):
    tmp = PROGRESSO.with_suffix(".tmp")
    tmp.write_text(json.dumps(p, ensure_ascii=False, indent=2))
    tmp.replace(PROGRESSO)


# ── leitura do CRM ─────────────────────────────────────────────────────────

def leads_pendentes(limite=None, incluir_revisar=False, cidade=None,
                    revalidar=False):
    """Leads com Instagram ainda não validados. Nunca devolve duplicata."""
    # Pagina até o fim — o Twenty CRM corta a página em 200 mesmo pedindo
    # limit maior; sem paginar, leads além do 1º corte ficavam invisíveis
    # pro validador (bug encontrado 2026-11-30: mineração de Madrid/
    # Barcelona só processava os 3-4 primeiros leads de cada cidade).
    todos = []
    cursor = None
    for _ in range(50):  # teto de segurança — nunca deve chegar perto disso
        path = f'/companies?filter=projetoId[eq]:"{PROJECT_ID}"&limit=300'
        if cursor:
            path += f"&starting_after={cursor}"
        res = api("GET", path)
        pagina = res.get("data", {}).get("companies", [])
        todos.extend(pagina)
        page_info = res.get("pageInfo", {})
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")

    progresso = carregar_progresso()
    ja_feitos = set(progresso.get("concluidos", {}).keys())

    pendentes, vistos = [], set()
    for c in todos:
        ig = (c.get("instagramContato") or "").strip().lower()
        if not ig:
            continue
        status = (c.get("statusProspeccao") or "").upper()
        if not revalidar:
            if status in JA_VALIDADOS and not (incluir_revisar and status == "REVISAR"):
                continue
            if c["id"] in ja_feitos:
                continue
        # o mesmo handle em dois registros do CRM é a mesma decisão: valida 1x
        if cidade and (c.get("cidade") or "").strip().lower() != cidade.strip().lower():
            continue
        if ig in vistos:
            continue
        vistos.add(ig)
        pendentes.append({"id": c["id"], "nome": c.get("name"), "ig": ig,
                          "cidade": c.get("cidade"), "status_atual": status or None})

    pendentes.sort(key=lambda x: (x["status_atual"] or "", x["nome"] or ""))
    return pendentes[:limite] if limite else pendentes


# ── escrita no CRM ─────────────────────────────────────────────────────────

def gravar_veredito(lead, resultado, dry_run=False):
    """Atualiza status + observações, preservando o texto anterior."""
    status = MAPA_STATUS.get(resultado["veredito"])
    if not status:
        return None  # INACESSIVEL: não mexe

    nota = (f"[validação {time.strftime('%d/%m/%Y %H:%M')}] "
            f"{resultado['veredito']} ({resultado['confianca']:.2f} via {resultado['via']}): "
            f"{resultado['motivo'][:160]}")

    if dry_run:
        return f"{status} | {nota}"

    # preserva observações anteriores, acrescentando a validação
    try:
        atual = api("GET", f"/companies/{lead['id']}")
        anterior = (next(iter(atual.get("data", {}).values()), {}) or {}).get("observacoes") or ""
    except Exception:
        anterior = ""
    obs = (anterior + "\n" + nota).strip() if anterior else nota

    api("PATCH", f"/companies/{lead['id']}", {
        "statusProspeccao": status,
        "observacoes": obs[:1000],
    })
    return status


# ── execução ───────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description="Valida leads do CRM em lote")
    ap.add_argument("--alvo", default="escola", help="o que o lead deve ser (escola, pizzaria…)")
    ap.add_argument("--cidade", help="processa só os leads desta cidade")
    ap.add_argument("--revalidar", action="store_true",
                    help="reprocessa mesmo os já validados (combinar com --cidade)")
    ap.add_argument("--limite", type=int, help="máximo de leads nesta rodada")
    ap.add_argument("--dry-run", action="store_true", help="não grava no CRM")
    ap.add_argument("--resumo", action="store_true", help="só mostra o placar e sai")
    ap.add_argument("--incluir-revisar", action="store_true", help="revalida os marcados REVISAR")
    ap.add_argument("--sem-ia", action="store_true", help="pula o modelo local (estágio 3)")
    ap.add_argument("--sem-jev", action="store_true", help="pula o JEV (estágio 1)")
    ap.add_argument("--cache-perfis", action="store_true",
                    help="reaproveita leituras de perfil já feitas")
    ap.add_argument("--usar-embeddings", action="store_true",
                    help="liga similaridade por embeddings (bge-m3)")
    ap.add_argument("--modelo", default="qwen2.5:7b-instruct")
    ap.add_argument("--pausa", type=float, default=3.0,
                    help="segundos entre perfis (evita rajada no Instagram)")
    ap.add_argument("--reiniciar", action="store_true", help="zera o progresso salvo")
    args = ap.parse_args()

    if args.reiniciar and PROGRESSO.exists():
        PROGRESSO.unlink()
        print("progresso zerado.")

    progresso = carregar_progresso()
    concluidos = progresso.setdefault("concluidos", {})

    if args.resumo:
        from collections import Counter
        c = Counter(v.get("veredito") for v in concluidos.values())
        pend = len(leads_pendentes(incluir_revisar=args.incluir_revisar,
                                   cidade=args.cidade))
        print(f"Validação em andamento desde {progresso.get('iniciado_em', '?')}")
        print(f"  concluídos: {len(concluidos)}")
        for k, n in c.most_common():
            print(f"    {k}: {n}")
        print(f"  pendentes: {pend}")
        return

    pendentes = leads_pendentes(args.limite, args.incluir_revisar,
                                cidade=args.cidade, revalidar=args.revalidar)
    if not pendentes:
        print("Nada a validar — todos os leads com Instagram já foram processados.")
        return

    print(f"=== Validação de leads — alvo '{args.alvo}' ===")
    print(f"Modo: {'DRY-RUN' if args.dry_run else 'GRAVAÇÃO no CRM'}")
    print(f"Leads a processar: {len(pendentes)}"
          f"{f' (limite {args.limite})' if args.limite else ''}\n")

    # nomes reais da base: o vocabulário aprende com eles (ex: "colégio" em 34 leads)
    todos_nomes = [(l["nome"], l.get("cidade") or "")
                   for l in leads_pendentes() if l.get("nome")]

    placar = {"ALVO": 0, "FORA": 0, "INCERTO": 0,
              "INACESSIVEL": 0, "TIMEOUT": 0}
    escrever_estado(rodando=True, fase="iniciando", indice=0,
                    total=len(pendentes), lead=None, etapa=None,
                    iniciado=time.strftime("%Y-%m-%dT%H:%M:%S"), erro=None)
    t0 = time.time()
    retentar = []

    for i, lead in enumerate(pendentes, 1):
        marca = f"[{i}/{len(pendentes)}]"
        escrever_estado(rodando=True, fase="processando", indice=i,
                        total=len(pendentes),
                        lead={"nome": lead["nome"], "ig": lead["ig"]},
                        etapa="abrindo perfil no Instagram")
        print(f"{marca} {lead['nome'][:40]:42} @{lead['ig'][:26]}", end="  ", flush=True)
        try:
            r = validar_handle(lead["ig"], alvo=args.alvo,
                               usar_ia=not args.sem_ia, usar_jev=not args.sem_jev,
                               modelo=args.modelo, nome_crm=lead["nome"],
                               nomes_contexto=todos_nomes,
                               usar_embeddings=args.usar_embeddings,
                               usar_cache=args.cache_perfis)
        except Exception as e:
            print(f"ERRO: {str(e)[:60]}")
            placar["INACESSIVEL"] += 1
            continue

        placar[r["veredito"]] = placar.get(r["veredito"], 0) + 1
        escrever_estado(ultimo={"nome": lead["nome"], "ig": lead["ig"],
                                "veredito": r["veredito"],
                                "confianca": r["confianca"],
                                "via": r["via"]})
        status = gravar_veredito(lead, r, dry_run=args.dry_run)
        simbolo = {"ALVO": "✅", "FORA": "❌", "INCERTO": "⚠️",
                   "INACESSIVEL": "🚫", "TIMEOUT": "⏱️"}.get(r["veredito"], "?")
        print(f"{simbolo} {r['veredito']:11} {r['confianca']:.2f} {r['via'][:14]:16}"
              f"→ {status or '(inalterado)'}")

        # retentáveis NÃO entram no progresso: precisam ser tentados de novo
        if r["veredito"] in RETENTAVEIS:
            retentar.append({"id": lead["id"], "nome": lead["nome"],
                             "ig": lead["ig"], "veredito": r["veredito"]})
            if i < len(pendentes):
                time.sleep(args.pausa)
            continue

        # registra progresso mesmo em dry-run: evita reprocessar ao testar
        concluidos[lead["id"]] = {
            "handle": lead["ig"], "nome": lead["nome"],
            "veredito": r["veredito"], "confianca": r["confianca"],
            "via": r["via"], "motivo": r["motivo"][:200],
            "status_gravado": status, "em": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        salvar_progresso(progresso)

        if i < len(pendentes):
            time.sleep(args.pausa)

    dur = time.time() - t0
    escrever_estado(rodando=False, fase="concluido", lead=None, etapa=None,
                    duracao_min=round(dur/60, 1), placar=placar,
                    retentar=len(retentar))
    print(f"\n=== Placar ({dur/60:.1f} min) ===")
    for k, n in placar.items():
        if n:
            print(f"  {k}: {n}")
    if retentar:
        print(f"\n⏱️  {len(retentar)} lead(s) para retentar (timeout/inacessível):")
        for x in retentar[:10]:
            print(f"     {x['nome'][:40]:42} @{x['ig'][:24]} ({x['veredito']})")
        if len(retentar) > 10:
            print(f"     … e mais {len(retentar)-10}")

    if not args.dry_run:
        print(f"\nCRM atualizado. Progresso em {PROGRESSO}")
    else:
        print(f"\n[DRY-RUN] CRM não foi alterado. Progresso em {PROGRESSO}")


if __name__ == "__main__":
    main()
