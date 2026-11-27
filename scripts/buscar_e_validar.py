#!/usr/bin/env python3
"""
Wrapper do botão "Iniciar" do dashboard: termo + cidade SEMPRE dispara
mineração de escolas novas na web (SearXNG) ANTES de validar — nunca olha
só a base existente no CRM (decisão do Diego, 2026-11-26: "quando eu boto
um termo ali e escolho uma cidade, é pra ele ligar o minerador").

Fluxo:
  1. Minera escolas novas pra <cidade> via miner_escolas.py (SearXNG,
     dedupe automático contra o CRM — não recadastra quem já existe).
  2. Roda orquestra_validacao.py pra validar TODOS os pendentes da cidade
     (os recém-minerados + qualquer um que já estivesse pendente).

Processo único: o dashboard monitora este script (PID, log), que por sua
vez chama os dois internamente — não dois subprocessos separados pro
dashboard gerenciar.

Uso:
  python3 scripts/buscar_e_validar.py --alvo escola --cidade Recife --limite 15
"""
import argparse
import subprocess
import sys
from pathlib import Path

AQUI = Path(__file__).resolve().parent.parent


def main():
    ap = argparse.ArgumentParser(description="Minera + valida escolas de uma cidade")
    ap.add_argument("--alvo", default="escola")
    ap.add_argument("--cidade", required=True)
    ap.add_argument("--limite", type=int, default=15)
    ap.add_argument("--pausa", type=float, default=3.0)
    args = ap.parse_args()

    print(f"=== Buscar + Validar: {args.alvo} em {args.cidade} ===")

    # 1. Minera escolas novas da cidade (sempre, nunca pula essa etapa)
    print(f"\n[1/2] Minerando escolas novas em {args.cidade}...")
    cmd_miner = [
        sys.executable, "-u", str(AQUI / "scripts" / "miner_escolas.py"),
        "--cidade", args.cidade, "--limite", str(args.limite),
    ]
    ret = subprocess.run(cmd_miner, cwd=str(AQUI))
    if ret.returncode != 0:
        print(f"⚠️ Mineração terminou com código {ret.returncode} — seguindo pra validação mesmo assim.")

    # 2. Valida tudo que está pendente na cidade (os novos + quem já estava)
    print(f"\n[2/2] Validando leads de {args.cidade}...")
    cmd_validar = [
        sys.executable, "-u", str(AQUI / "scripts" / "orquestra_validacao.py"),
        "--alvo", args.alvo, "--pausa", str(args.pausa),
        "--cidade", args.cidade, "--revalidar", "--cache-perfis",
    ]
    if args.limite:
        cmd_validar += ["--limite", str(args.limite)]
    ret2 = subprocess.run(cmd_validar, cwd=str(AQUI))
    sys.exit(ret2.returncode)


if __name__ == "__main__":
    main()
