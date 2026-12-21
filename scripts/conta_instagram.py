#!/usr/bin/env python3
"""Confere se a conta logada no Chrome é a conta Instagram que o admin
configurou (config_leadify.conta_instagram()).

Detecção determinística (medida no Chrome real em 21/12/2026):
  - abrir instagram.com/<conta>/ -> conta própria mostra "Editar perfil"
  - deslogado -> tela de login ("Entrar" / "Log in" / "Create new account")
  - logado em outra conta -> perfil de terceiro (nem "Editar perfil" nem login)
"""
import json
import subprocess
import time
from pathlib import Path

try:
    import config_leadify
except ImportError:
    from scripts import config_leadify

STATUS_FILE = Path(__file__).resolve().parent.parent / ".ig-conta-status.json"

DICA_DESLOGADO = ("Instagram deslogado no Chrome — entre na conta "
                  "{esperada} no Chrome principal e tente de novo")
DICA_OUTRA = ("conta logada no Chrome NÃO é {esperada} — troque para a conta "
              "certa (ou ajuste 'Conta Instagram esperada' no painel)")


def classificar(sinais, esperada):
    """sinais = {"login": bool, "edit": bool}. Puro — testável sem browser."""
    if sinais.get("login"):
        return {"ok": False, "status": "deslogado",
                "dica": DICA_DESLOGADO.format(esperada=esperada)}
    if sinais.get("edit"):
        return {"ok": True, "status": "ok", "dica": ""}
    return {"ok": False, "status": "outra_conta",
            "dica": DICA_OUTRA.format(esperada=esperada)}


def _sinais_via_browser(conta):
    script = f'''
import json, time
out = {{"login": False, "edit": False, "erro": None}}
try:
    new_tab("https://www.instagram.com/{conta}/")
    wait_for_load()
    time.sleep(6)
    out.update(js("""(() => {{
      const t = (document.body.innerText || "").slice(0, 1500);
      return {{login: /Entrar|Log in|Create new account/.test(t),
              edit: /Editar perfil|Edit profile/.test(t)}};
    }})()"""))
except Exception as e:
    out["erro"] = str(e)[:200]
finally:
    try: close_tab()
    except Exception: pass
print(json.dumps(out, ensure_ascii=False))
'''
    p = subprocess.run(["browser-harness"], input=script, text=True,
                       capture_output=True, timeout=150)
    if p.returncode != 0:
        return {"erro": (p.stderr or "browser-harness falhou").strip()[:200]}
    for linha in reversed((p.stdout or "").strip().split("\n")):
        linha = linha.strip()
        if linha.startswith("{"):
            try:
                return json.loads(linha)
            except Exception:
                continue
    return {"erro": "sem JSON de saída"}


def verificar(conta=None):
    esperada = config_leadify.normalizar_conta(conta) or config_leadify.conta_instagram()
    try:
        sinais = _sinais_via_browser(esperada)
    except Exception as e:
        sinais = {"erro": str(e)[:200]}
    if sinais.get("erro"):
        res = {"ok": False, "status": "erro",
               "dica": f"não deu pra conferir a conta Instagram: {sinais['erro']}"}
    else:
        res = classificar(sinais, esperada)
    res.update({"esperada": esperada, "em": time.strftime("%Y-%m-%dT%H:%M:%S")})
    tmp = STATUS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATUS_FILE)
    return res


def ler_status():
    try:
        d = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


if __name__ == "__main__":
    print(json.dumps(verificar(), ensure_ascii=False, indent=2))
