# WPP fixos ignorados + conta Instagram configurável — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** WhatsApp deixa de retentar número fixo BR e o painel explica os ignorados; conta Instagram esperada fica configurável no painel e é verificada antes de cada envio IG.

**Architecture:** Novo `scripts/config_leadify.py` (JSON `.leadify-config.json` na raiz) + `scripts/conta_instagram.py` (verificação via browser-harness, classificação pura testável). Senders leem/verificam; dash expõe status e grava config por `/api/config`.

**Tech Stack:** Python 3.9 stdlib, browser-harness (subprocess), pytest.

**Spec:** `docs/superpowers/specs/2026-12-21-wpp-fixo-e-conta-ig-design.md`

## Global Constraints

- Não alterar `statusProspeccao` no CRM ao registrar fixo.
- `.leadify-config.json` e `.ig-conta-status.json` gitignored.
- Default `instagram_conta` = `devsyncoficial`.
- Estado existente `.whatsapp-send-state.json` compatível (`setdefault`).
- Todos os textos de UI/log em pt-BR.

## Review Focus

- Número fixo `55` + 12 dígitos nunca conta como tentativa nem pausa 30s.
- Lead `CONTATO_INDICADO`/`DM_INDISPONIVEL` continua elegível no WhatsApp (não é mais "Pulando").
- Conta IG inválida configurada (vazia/ilegal) rejeitada com 400 — não corrompe config.
- `.ig-conta-status.json` de conta antiga não passa por ok após admin trocar a conta esperada.
- Dash não chama browser-harness em GET — só lê arquivo de status (evita conflito com envio ao vivo).

---

### Task 1: `config_leadify` + `.gitignore`

**Files:**
- Create: `scripts/config_leadify.py`
- Modify: `.gitignore`
- Test: `scripts/test_contato.py` (append)

**Interfaces:**
- Consumes: nada.
- Produces: `CONFIG_FILE: Path`, `DEFAULT_INSTAGRAM_CONTA = "devsyncoficial"`, `carregar() -> dict`, `conta_instagram() -> str`, `salvar(**campos) -> dict`, `normalizar_conta(valor) -> str` (lower, sem `@`, vazio se inválido; regex `^[a-z0-9._]{2,30}$`).

- [ ] **Step 1: Write failing tests** in `scripts/test_contato.py`:

```python
def test_config_leadify_default_salvar_e_preservar(tmp_path, monkeypatch):
    cfg = _carregar("config_leadify")
    monkeypatch.setattr(cfg, "CONFIG_FILE", tmp_path / "cfg.json")
    assert cfg.conta_instagram() == "devsyncoficial"
    cfg.salvar(instagram_conta="@DevSync_Oficial", outro_campo=1)
    assert cfg.conta_instagram() == "devsync_oficial"
    cfg.salvar(instagram_conta="nova.conta")
    assert cfg.carregar().get("outro_campo") == 1
    assert cfg.normalizar_conta("@Abc") == "abc"
    assert cfg.normalizar_conta("") == ""
    assert cfg.normalizar_conta("a b") == ""
```

- [ ] **Step 2: Run** `python3 -m pytest scripts/test_contato.py::test_config_leadify_default_salvar_e_preservar -v` → FAIL (arquivo ausente).
- [ ] **Step 3: Implement** `scripts/config_leadify.py` (Path raiz = `Path(__file__).resolve().parent.parent`; escrita atômica tmp+replace; `except` corrompido → `{}`). Append `.leadify-config.json` e `.ig-conta-status.json` ao `.gitignore`.
- [ ] **Step 4: Run test** → PASS.
- [ ] **Step 5: Commit:**

```bash
git add scripts/config_leadify.py scripts/test_contato.py .gitignore
git commit -m "feat: config_leadify com conta Instagram esperada"
```

### Task 2: `conta_instagram` (verificação)

**Files:**
- Create: `scripts/conta_instagram.py`
- Test: `scripts/test_contato.py` (append)

**Interfaces:**
- Consumes: `config_leadify.conta_instagram()`.
- Produces: `STATUS_FILE: Path` (raiz/`.ig-conta-status.json`), `classificar(sinais: dict, esperada: str) -> dict` → `{"ok": bool, "status": "ok"|"deslogado"|"outra_conta", "dica": str}`; sinais = `{"login": bool, "edit": bool}`; `verificar(conta=None) -> dict` → `{"ok", "status", "esperada", "dica", "em"}` e grava `STATUS_FILE`; `ler_status() -> dict` (lê `STATUS_FILE`, `{}` se ausente).

- [ ] **Step 1: Write failing tests:**

```python
def test_conta_instagram_classificar():
    ci = _carregar("conta_instagram")
    assert ci.classificar({"login": False, "edit": True}, "x")["status"] == "ok"
    assert ci.classificar({"login": True, "edit": False}, "x")["status"] == "deslogado"
    r = ci.classificar({"login": False, "edit": False}, "x")
    assert r["ok"] is False and r["status"] == "outra_conta" and "x" in r["dica"]
```

- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** `conta_instagram.py`. `verificar(conta=None)`: abre `https://www.instagram.com/{conta}/` via `subprocess.run(["browser-harness"], input=script, ...)` (timeout 120), `js()` devolve `{"login": /Entrar|Log in|Create new account/.test(texto), "edit": /Editar perfil|Edit profile/.test(texto)}`, `finally: close_tab()`. Erro/timeout → `{"ok": False, "status": "erro", "dica": "..."}`. Grava `STATUS_FILE` atômico com `esperada` e `em`.
- [ ] **Step 4: Run test** → PASS.
- [ ] **Step 5: Commit** `feat: verificação da conta Instagram logada`.

### Task 3: WhatsApp — fixos em `sem_whatsapp` + elegibilidade

**Files:**
- Modify: `scripts/whatsapp_direct_sender.py` (estado, `get_pending_schools`, loop `main`, `ainda_elegivel`)
- Modify: `scripts/ig_direct_sender.py` / `scripts/email_direct_sender.py` (`ainda_elegivel`)
- Modify: `scripts/fila_contato.py` (`contar_pendentes`)
- Test: `scripts/test_contato.py` (append)

**Interfaces:**
- Produces: `whatsapp_direct_sender.eh_fixo_br(numero) -> bool` (só dígitos, startswith `55`, len 12); estado ganha `sem_whatsapp: {cid: {"numero","em"}}`; `ainda_elegivel` usa `status_elegivel(status, "whatsapp"|"instagram"|"email")`.

- [ ] **Step 1: Write failing tests:**

```python
def test_eh_fixo_br_e_sem_whatsapp(wpp, monkeypatch):
    assert wpp.eh_fixo_br("+552225228089") is True
    assert wpp.eh_fixo_br("+5522998015948") is False
    assert wpp.eh_fixo_br("593962044567") is False

def test_ainda_elegivel_aceita_contato_indicado(wpp, monkeypatch):
    monkeypatch.setattr(wpp, "api", lambda *a, **k: {"data": {"c": {"statusProspeccao": "CONTATO_INDICADO"}}})
    assert wpp.ainda_elegivel("c") is True
    monkeypatch.setattr(wpp, "api", lambda *a, **k: {"data": {"c": {"statusProspeccao": "CONTATO_FEITO"}}})
    assert wpp.ainda_elegivel("c") is False
```

- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement:** `eh_fixo_br`; `carregar_estado` `setdefault("sem_whatsapp", {})`; `get_pending_schools` pula `cid in st["sem_whatsapp"]`; loop `main` antes de `ainda_elegivel`/envio: `if eh_fixo_br(whatsapp): st["sem_whatsapp"][cid] = {...}; salvar_estado(st); print ignorado; ultimo_resultado = {"nome","ig":whatsapp,"veredito":"SEM_WHATSAPP_FIXO","via":"whatsapp"}; fixos_ignorados += 1; continue`; estado exec final inclui `fixos_ignorados`; `ainda_elegivel` dos 3 senders troca tupla por `status_elegivel(..., canal)` (remover `_STATUS_ELEGIVEL`). `fila_contato.contar_pendentes`: pendência whatsapp ignora `cid in sem_whatsapp` e `eh_fixo_br(whatsapp)`.
- [ ] **Step 4: Run** `python3 -m pytest scripts/test_contato.py -v` → PASS.
- [ ] **Step 5: Commit** `fix(wpp): ignora fixo BR sem retentar e alinha elegibilidade`.

### Task 4: Instagram sender/funil/monitor usam config + verificação

**Files:**
- Modify: `scripts/ig_direct_sender.py` (main: verificar antes de enviar; print inicial)
- Modify: `scripts/respostas_funil.py` (`_enviar_aprovado` ramo instagram)
- Modify: `scripts/monitor_replies.py` (`CONTA_PROPRIA`)

**Interfaces:**
- Consumes: `conta_instagram.verificar()`, `config_leadify.conta_instagram()`.

- [ ] **Step 1:** Em `ig_direct_sender.main()`, após `pode_enviar` e antes de `get_pending_schools` (quando não dry-run): `r = conta_instagram.verificar()`; se `not r["ok"]`: print `🛑 {r['dica']}`, `escrever_estado_exec(rodando=False, fase="bloqueado", erro=f"conta Instagram não confere — {r['dica']}", ...)`, `return EXIT_FALHA`.
- [ ] **Step 2:** Em `respostas_funil._enviar_aprovado` ramo `instagram` (não dry-run): `r = conta_instagram.verificar(); if not r["ok"]: print(...); return disparados` antes do `send_direct_to_profile`.
- [ ] **Step 3:** `monitor_replies.CONTA_PROPRIA = config_leadify.conta_instagram()`; print do IG sender usa `conta_instagram()`.
- [ ] **Step 4:** Verificar import rodando `python3 -c "import sys; sys.path.insert(0,'.'); import scripts.ig_direct_sender, scripts.respostas_funil, scripts.monitor_replies"` → sem erro.
- [ ] **Step 5: Commit** `feat(ig): bloqueia envio quando conta logada não é a configurada`.

### Task 5: Dash — `/api/config`, status no painel, aviso de fixos

**Files:**
- Modify: `scripts/dash.py` (`status_contato`, `do_POST /api/config`, JS `painelContatoHtml`/`bindEvents`/CSS mínimo)

**Interfaces:**
- Consumes: `config_leadify`, `conta_instagram.ler_status()`, `whatsapp_direct_sender.carregar_estado()`.
- Produces: `GET /api/dados` → `contato.instagram_conta = {"esperada", "verificada": bool, "ok": bool, "status", "dica"}`; `contato.whatsapp_sem_numero = {"ignorados": int}`; `POST /api/config {"instagram_conta": str}` → `200 {"ok": True, "instagram_conta": str}` ou `400`.

- [ ] **Step 1:** `status_contato()` adiciona `instagram_conta` (lê config + `.ig-conta-status.json`; `verificada` só True se `st.get("esperada") == esperada`) e `whatsapp_sem_numero`.
- [ ] **Step 2:** `do_POST`: `if rota == "/api/config":` (após checagem de auth) exige `chave == "instagram_conta"`, `normalizar_conta`; vazio → 400; senão `config_leadify.salvar(...)` e apaga `.ig-conta-status.json` (força reverificar).
- [ ] **Step 3:** JS: bloco de config dentro de `painelContatoHtml` (input `#ig-conta-input`, botão `#btn-ig-conta-salvar`, texto de status); aviso em `.canal-alerta` do box Instagram quando `verificada && !ok`; no box WhatsApp chip `N fixo(s) ignorado(s)`; no click de `#btn-contato-iniciar`: se instagram marcado e `igConta.verificada && !igConta.ok` → `alert(...)/confirm` igual WPP; listener do salvar → `POST /api/config` → `carregar(); render()`.
- [ ] **Step 4: Verificar:** `python3 scripts/dash.py --porta 8098` rápido + `curl -s localhost:8098/api/health`; parar. (ou `python3 -c "import ast; ast.parse(open('scripts/dash.py').read())"` + checar `APP_JS` com node `new Function`.)
- [ ] **Step 5: Commit** `feat(painel): configura conta IG esperada e mostra fixos WPP ignorados`.

## Verificação final

- `python3 -m pytest scripts/test_contato.py -v` verde.
- `python3 -c "...conta_instagram.verificar()"` real → `ok=True, status=ok` para `devsyncoficial`.
- Restart do dash via `launchctl kickstart -k gui/$(id -u) dev.boletoazap.leadify`.
