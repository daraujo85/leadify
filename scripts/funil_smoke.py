#!/usr/bin/env python3
"""
Smoke test local do subsistema "Funil de Vendas" (Tasks 1,3,4,5,6,7).

Roda na máquina do dono, com credenciais reais — o worker remoto não tem
acesso a elas. Não substitui a verificação manual: só garante que os
módulos importam, que as interfaces do plano existem e que o classificador
devolve JSON no schema esperado.

Uso:
  python3 scripts/funil_smoke.py            # só checa imports/interfaces
  python3 scripts/funil_smoke.py --llm      # chama o classificador de verdade
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

OK = "\033[32mOK\033[0m"
FALHA = "\033[31mFALHOU\033[0m"
avisos = []


def checar(nome, fn):
    try:
        r = fn()
        print(f"{OK}  {nome}" + (f" — {r}" if r else ""))
        return True
    except Exception as e:
        print(f"{FALHA}  {nome} — {type(e).__name__}: {e}")
        avisos.append(nome)
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--llm", action="store_true", help="chama o classificador de verdade (9router)")
    args = ap.parse_args()

    print("=== Smoke test do funil de vendas ===\n")

    mods = {}

    def _imp():
        import leitor_whatsapp_respostas
        mods["wa"] = leitor_whatsapp_respostas
        return "ler_respostas_whatsapp" in dir(leitor_whatsapp_respostas)

    def _imp_email():
        import leitor_email_respostas
        mods["email"] = leitor_email_respostas
        return "ler_respostas_email" in dir(leitor_email_respostas)

    def _imp_ig():
        import leitor_instagram_respostas
        mods["ig"] = leitor_instagram_respostas
        return "ler_respostas_instagram" in dir(leitor_instagram_respostas)

    def _imp_cls():
        import classificador_resposta
        mods["cls"] = classificador_resposta
        return "classificar_resposta" in dir(classificador_resposta)

    def _imp_inter():
        import funil_interacoes
        mods["inter"] = funil_interacoes
        faltando = [f for f in ("carregar_interacoes", "registrar_interacao",
                                "contato_atual", "ja_processado")
                    if not hasattr(funil_interacoes, f)]
        if faltando:
            raise AttributeError("faltam: " + ", ".join(faltando))
        return "4 funções ok"

    def _imp_funil():
        import respostas_funil
        mods["funil"] = respostas_funil
        if not hasattr(respostas_funil, "processar_todos"):
            raise AttributeError("falta processar_todos")
        return "processar_todos ok"

    def _imp_fila():
        import fila_contato
        src = Path(fila_contato.__file__).read_text(encoding="utf-8")
        return ("funil integrado na fila" if "respostas_funil" in src
                else "fila_contato ainda NÃO chama o funil")

    checar("Task 1 — leitor WhatsApp", _imp)
    checar("Task 3 — leitor E-mail (IMAP)", _imp_email)
    checar("Task 2 — leitor Instagram (local)", _imp_ig)
    checar("Task 4 — classificador LLM", _imp_cls)
    checar("Task 5 — histórico .funil-interacoes.json", _imp_inter)
    checar("Task 6 — orquestrador respostas_funil", _imp_funil)
    checar("Task 7 — integração na fila de contato", _imp_fila)

    if args.llm and "cls" in mods:
        print("\n--- classificador de verdade ---")
        def _llm():
            r = mods["cls"].classificar_resposta(
                "Olá, vou encaminhar seu contato para a-coordinate, responsiveness.",
                "Colégio Teste")
            chaves = set(r or {})
            faltando = {"intencao", "resumo"} - chaves
            if faltando:
                raise ValueError(f"JSON sem chaves {faltando}: {json.dumps(r, ensure_ascii=False)[:200]}")
            return json.dumps(r, ensure_ascii=False)[:200]
        checar("classificar_resposta (LLM real)", _llm)

    print()
    if avisos:
        print(f"{len(avisos)} problema(s): {', '.join(avisos)}")
        sys.exit(1)
    print("Tudo certo.")


if __name__ == "__main__":
    main()
