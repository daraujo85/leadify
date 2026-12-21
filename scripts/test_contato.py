#!/usr/bin/env python3
"""Testes do fluxo de contato (WhatsApp/email/Instagram).

Cobrem os dois bugs achados em 08/12/2026:

BUG 1 — o canal era marcado como "concluído" mesmo com ZERO envios.
  A fila (_executar_fila_worker) fazia `canais_concluidos.append(canal)`
  sempre que o subprocesso do sender terminava, sem olhar o código de
  saída: um canal bloqueado (teto/horário) ou com a sessão caída entrava
  como "concluído" e o estado dizia que o contato tinha sido feito. Foi o
  que escondeu a queda do WhatsApp por 12 dias.

BUG 2 — garantir_sessao_ativa() gastava ~45s por ciclo em turnoff/turnon
  sem chance de sucesso, porque não distinguia "cliente não inicializado"
  (precisa reiniciar o worker da empresa no host do WPP) de "deslogado"
  (precisa escanear QR). Nenhuma chamada de API conserta o primeiro caso.

Rodar: python3 -m pytest scripts/test_contato.py -v
"""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

AQUI = Path(__file__).resolve().parent.parent
SCRIPTS = AQUI / "scripts"


def _carregar(nome):
    """Importa um módulo do repo sem depender de o repo estar no path."""
    spec = importlib.util.spec_from_file_location(f"t_{nome}", SCRIPTS / f"{nome}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"t_{nome}"] = mod
    spec.loader.exec_module(mod)
    return mod


class _StopEventFalso:
    """Finge o _THREAD_STOP_EVENT da fila.

    A worker chama is_set() 3x por canal: (1) antes de iniciar o canal,
    (2) depois do subprocesso terminar e (3) no passo do funil (que chama
    LLM). Só a 3ª precisa ser True — senão o teste dispara a leitura de
    respostas por LLM e demora 15s.
    """

    def __init__(self):
        self.chamadas = 0

    def is_set(self):
        self.chamadas += 1
        return self.chamadas >= 3


@pytest.fixture(scope="module")
def wpp():
    return _carregar("whatsapp_direct_sender")


@pytest.fixture(scope="module")
def fila():
    return _carregar("fila_contato")


# ───────────────────────── BUG 2: estado da sessão ─────────────────────────

class _FakeWpp:
    """Falsifica as 3 chamadas de rede do sender e conta cada uma."""

    def __init__(self, status, cliente_inicializado=True, status_apos=None):
        self.status = status
        self.status_apos = status_apos
        self.cliente_inicializado = cliente_inicializado
        self.chamadas = []

    def status_wpp(self):
        self.chamadas.append("getStatus")
        return self.status

    def cliente_wpp(self):
        self.chamadas.append("getOwnContactId")
        return self.cliente_inicializado

    def get(self, path):
        self.chamadas.append(path)
        return "true"


def _patch_wpp(monkeypatch, wpp, fake):
    monkeypatch.setattr(wpp, "_consultar_status_wpp", fake.status_wpp)
    monkeypatch.setattr(wpp, "_consultar_cliente_wpp", fake.cliente_wpp)
    monkeypatch.setattr(wpp, "_chamar_wpp_get", fake.get)
    monkeypatch.setattr(wpp.time, "sleep", lambda *_: None)


def test_sessao_ok_nao_toca_em_nada(wpp, monkeypatch):
    """Sessão no ar: segue direto, sem turnon/turnoff."""
    fake = _FakeWpp("inChat")
    _patch_wpp(monkeypatch, wpp, fake)
    ok, status, _dica = wpp.garantir_sessao_ativa()
    assert ok is True
    assert status == "inChat"
    assert "turnonbot" not in fake.chamadas
    assert "turnoffbot" not in fake.chamadas


def test_cliente_nao_inicializado_falha_rapido_sem_tentar_ligar(wpp, monkeypatch):
    """Cliente não inicializado: NENHUMA chamada de API resolve — precisa
    reiniciar o worker no host. Não deve gastar tentativa nenhuma."""
    fake = _FakeWpp("browserClose", cliente_inicializado=False)
    _patch_wpp(monkeypatch, wpp, fake)
    ok, status, dica = wpp.garantir_sessao_ativa()
    assert ok is False
    assert "nao_inicializado" in status or "não inicializado" in status
    assert "worker" in dica.lower() or "reinici" in dica.lower()
    # o ponto do fix: não tentar ligar/desligar 3x à toa
    assert "turnonbot" not in fake.chamadas
    assert "turnoffbot" not in fake.chamadas


def test_deslogado_orienta_qr_e_nao_faz_turnoff_troca(wpp, monkeypatch):
    """notLogged = sessão deslogada: precisa QR. Tenta ligar UMA vez e
    desiste explicando (o turnoff/turnon em loop não reconecta sessão
    deslogada)."""
    fake = _FakeWpp("notLogged", status_apos="notLogged")
    _patch_wpp(monkeypatch, wpp, fake)
    ok, status, dica = wpp.garantir_sessao_ativa()
    assert ok is False
    assert "notLogged" in status
    assert "qr" in dica.lower()
    assert fake.chamadas.count("turnonbot") <= 1
    assert "turnoffbot" not in fake.chamadas


def test_browser_close_tenta_ligar_uma_vez(wpp, monkeypatch):
    """browserClose = browser fechado: um turnonbot resolve se for
    transitório; se não resolver, desiste (sem loop turnoff/turnon)."""
    fake = _FakeWpp("browserClose")
    _patch_wpp(monkeypatch, wpp, fake)
    ok, status, _dica = wpp.garantir_sessao_ativa()
    assert ok is False
    assert fake.chamadas.count("turnonbot") <= 2
    assert "turnoffbot" not in fake.chamadas


# ───────────────────────── BUG 1: canal concluído sem enviar ─────────────────

def test_classifica_canal_por_codigo_de_saida(fila):
    """Só código 0 marca o canal como concluído."""
    assert fila._classificar_resultado_canal("whatsapp", 0, "") == ("concluido", None)
    assert fila._classificar_resultado_canal("whatsapp", 3, "fora do horário") == (
        "bloqueado", "fora do horário")
    assert fila._classificar_resultado_canal("whatsapp", 4, "sessão caiu") == (
        "erro", "sessão caiu")
    # código desconhecido = erro, nunca "concluído"
    assert fila._classificar_resultado_canal("whatsapp", 9, "?")[0] == "erro"


def test_fila_nao_marca_concluido_quando_o_sender_falha(tmp_path, monkeypatch, fila):
    """Integração: sender que sai com 4 (falha) NÃO pode virar
    'canais_concluidos' — tem que aparecer como erro com o motivo."""
    # diretório falso com um sender stub que sai com 4
    fake_aqui = tmp_path / "leadify"
    (fake_aqui / "scripts").mkdir(parents=True)
    stub = fake_aqui / "scripts" / "whatsapp_direct_sender.py"
    stub.write_text("import sys\nsys.exit(4)\n")
    (fake_aqui / "scripts" / "email_direct_sender.py").write_text("import sys\nsys.exit(0)\n")
    (fake_aqui / "scripts" / "ig_direct_sender.py").write_text("import sys\nsys.exit(0)\n")

    monkeypatch.setattr(fila, "AQUI", fake_aqui)
    monkeypatch.setattr(fila, "STATE_FILE", fake_aqui / ".fila-contato-estado.json")
    monkeypatch.setattr(fila, "_THREAD_STOP_EVENT", _StopEventFalso())
    monkeypatch.setattr(fila, "_sincronizar_historico_apos_canal", lambda canal: None)
    # o reason do erro vem do estado de execução escrito pelo sender
    monkeypatch.setattr(fila, "_ler_erro_execucao", lambda canal: "sessão WPP caída")

    fila._executar_fila_worker(["whatsapp"], {"whatsapp": 5})

    st = json.loads((fake_aqui / ".fila-contato-estado.json").read_text())
    assert st.get("canais_concluidos") == [], (
        f"canal com falha entrou como concluído: {st.get('canais_concluidos')}")
    assert "whatsapp" in (st.get("canais_com_erro") or {})
    assert (st.get("canais_com_erro") or {}).get("whatsapp") == "sessão WPP caída"


def test_fila_marca_concluido_quando_o_sender_da_ok(tmp_path, monkeypatch, fila):
    """Sender que sai com 0 entra como concluído (comportamento normal)."""
    fake_aqui = tmp_path / "leadify2"
    (fake_aqui / "scripts").mkdir(parents=True)
    for nome in ("whatsapp_direct_sender.py", "email_direct_sender.py",
                 "ig_direct_sender.py"):
        (fake_aqui / "scripts" / nome).write_text("import sys\nsys.exit(0)\n")

    monkeypatch.setattr(fila, "AQUI", fake_aqui)
    monkeypatch.setattr(fila, "STATE_FILE", fake_aqui / ".fila-contato-estado.json")
    monkeypatch.setattr(fila, "_THREAD_STOP_EVENT", _StopEventFalso())
    monkeypatch.setattr(fila, "_sincronizar_historico_apos_canal", lambda canal: None)
    monkeypatch.setattr(fila, "_ler_erro_execucao", lambda canal: "")

    fila._executar_fila_worker(["whatsapp"], {"whatsapp": 5})

    st = json.loads((fake_aqui / ".fila-contato-estado.json").read_text())
    assert st.get("canais_concluidos") == ["whatsapp"]
    assert not (st.get("canais_com_erro") or {})


def test_cliente_404_com_json_no_corpo_e_nao_inicializado(wpp, monkeypatch):
    """getOwnContactId responde HTTP 404 com {"error":"Cliente ... não
    inicializado"} quando o worker da empresa não subiu. O corpo precisa
    ser lido no erro — se o except engolir, o sender cai no loop
    turnoff/turnon (o bug de 08/12/2026)."""
    import io
    import urllib.error

    corpo = json.dumps({"error": "Cliente devsync não inicializado"}).encode()
    erro = urllib.error.HTTPError("http://x/getOwnContactId", 404, "Not Found", {}, io.BytesIO(corpo))

    def _urlopen(req, timeout=None):
        raise erro

    monkeypatch.setattr(wpp, "WPP_BASE_URL", "http://x")
    monkeypatch.setattr("urllib.request.urlopen", _urlopen)
    assert wpp._consultar_cliente_wpp() is False


def test_cliente_404_sem_json_nao_inicializado_nao_e_afirmado(wpp, monkeypatch):
    """404 com corpo não-JSON (ex: rota inexistente) = não deu pra saber,
    não pode ser interpretado como "cliente não inicializado"."""
    import io
    import urllib.error

    corpo = b"<!DOCTYPE html><pre>Cannot GET /getOwnContactId</pre>"
    erro = urllib.error.HTTPError("http://x/getOwnContactId", 404, "Not Found", {}, io.BytesIO(corpo))

    def _urlopen(req, timeout=None):
        raise erro

    monkeypatch.setattr(wpp, "WPP_BASE_URL", "http://x")
    monkeypatch.setattr("urllib.request.urlopen", _urlopen)
    assert wpp._consultar_cliente_wpp() is None


# ───────────────── paginação do CRM (mesmo bug do dash, nos senders) ────────

def test_listar_companies_pagina_ate_o_fim(monkeypatch):
    """A API do Twenty devolve no máximo 200 por página e ignora limit
    maior — sem percorrer o cursor, a lista para nos 200 primeiros ids e o
    resto do funil fica invisível (bug de 08/12/2026: a fila do WhatsApp
    via não achava lead nenhum com 4 elegíveis no CRM)."""
    from scripts import sync_schools_crm as crm

    paginas = [
        {"data": {"companies": [{"id": f"a{i}"} for i in range(200)]},
         "pageInfo": {"hasNextPage": True, "endCursor": "CUR1"}},
        {"data": {"companies": [{"id": f"b{i}"} for i in range(200)]},
         "pageInfo": {"hasNextPage": True, "endCursor": "CUR2"}},
        {"data": {"companies": [{"id": "z0"}]},
         "pageInfo": {"hasNextPage": False, "endCursor": "CUR3"}},
    ]
    chamadas = []

    def _api(method, path, body=None):
        chamadas.append(path)
        return paginas[len(chamadas) - 1]

    monkeypatch.setattr(crm, "api", _api)
    out = crm.listar_companies("PROJ")
    assert len(out) == 401, f"esperava 401 empresas, veio {len(out)}"
    # o cursor tem que ser enviado a partir da 2a página
    assert "starting_after=CUR1" in chamadas[1]
    assert "starting_after=CUR2" in chamadas[2]
    assert "starting_after" not in chamadas[0]
    # e o limit tem que ser o máximo aceito, não 300 (é ignorado)
    assert "limit=300" not in chamadas[0]


def test_sender_enxerga_lead_depois_da_primeira_pagina(monkeypatch):
    """O sender tem que enxergar um lead que está além dos 200 primeiros."""
    import importlib.util as _il
    spec = _il.spec_from_file_location("t_wpp2", SCRIPTS / "whatsapp_direct_sender.py")
    mod = _il.module_from_spec(spec)
    sys.modules["t_wpp2"] = mod
    spec.loader.exec_module(mod)

    def _fake_listar(projeto_id=None, **kw):
        return [{"id": "além200", "name": "Escola Depois", "whatsappContato": "5522999999999",
                 "statusProspeccao": "APROVADO", "cidade": "Niterói"}]

    monkeypatch.setattr(mod, "listar_companys_elegiveis",
                        lambda canal, pid=None, **kw: _fake_listar(pid))
    pend = mod.get_pending_schools(limit=5, st={})
    assert [p["id"] for p in pend] == ["além200"]


# ─────────────── o JS embutido no dash.py tem que ser JS válido ──────────────

def test_app_js_do_dashboard_e_js_valido():
    """O dashboard tem o JS embutido numa string Python — um `}` ou backtick
    faltando quebra a página INTEIRA com "Uncaught SyntaxError" e o painel
    fica em branco (aconteceu em 09/12/2026 ao editar o painel de contato).
    node --check pega isso antes de subir."""
    import re
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node não disponível")

    src = (SCRIPTS / "dash.py").read_text(encoding="utf-8")
    m = re.search(r'APP_JS = r"""(.*?)"""', src, re.S)
    assert m, "não achei APP_JS no dash.py"
    js = m.group(1)

    tmp = SCRIPTS.parent / ".app-js-check.tmp.js"
    tmp.write_text(js, encoding="utf-8")
    try:
        r = subprocess.run([node, "--check", str(tmp)], capture_output=True, text=True)
    finally:
        tmp.unlink(missing_ok=True)
    assert r.returncode == 0, f"JS inválido:\n{r.stderr[:600]}"


# ─────────── o painel tem que GRITAR quando o WhatsApp está fora ───────────

def _dash_mod():
    import importlib.util as _il
    spec = _il.spec_from_file_location("t_dash", SCRIPTS / "dash.py")
    mod = _il.module_from_spec(spec)
    sys.modules["t_dash"] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeWppMod:
    """Falsifica o módulo do sender (só o que o painel usa)."""
    _STATUS_OK = ("inChat", "isLogged", "qrReadSuccess", "chatsAvailable")
    DICA_NAO_INICIALIZADA = "cliente não inicializado (reiniciar worker no host)"
    DICA_DESLOGADO = "sessão deslogada (precisa QR)"
    DICA_NAO_VOLTOU = "navegador não voltou (reiniciar worker no host)"

    def __init__(self, status, cliente=True):
        self.status = status
        self.cliente = cliente

    def _consultar_status_wpp(self):
        return self.status

    def _consultar_cliente_wpp(self):
        return self.cliente


def test_painel_reporta_sessao_deslogada(monkeypatch):
    dash = _dash_mod()
    monkeypatch.setitem(sys.modules, "whatsapp_direct_sender", _FakeWppMod("notLogged", True))
    monkeypatch.setattr(dash, "_WPP_CACHE",
                        {"em": 0, "ok": True, "status": None, "dica": "", "qr_url": ""})
    st = dash._status_whatsapp()
    assert st["ok"] is False
    assert st["status"] == "notLogged"
    assert "QR" in st["dica"]
    assert st["qr_url"].endswith("/getQrCodeWpp")


def test_painel_reporta_cliente_nao_inicializado(monkeypatch):
    dash = _dash_mod()
    monkeypatch.setitem(sys.modules, "whatsapp_direct_sender", _FakeWppMod("browserClose", False))
    monkeypatch.setattr(dash, "_WPP_CACHE",
                        {"em": 0, "ok": True, "status": None, "dica": "", "qr_url": ""})
    st = dash._status_whatsapp()
    assert st["ok"] is False
    assert "reiniciar worker" in st["dica"]


def test_painel_reporta_sessao_ok(monkeypatch):
    dash = _dash_mod()
    monkeypatch.setitem(sys.modules, "whatsapp_direct_sender", _FakeWppMod("inChat", True))
    monkeypatch.setattr(dash, "_WPP_CACHE",
                        {"em": 0, "ok": True, "status": None, "dica": "", "qr_url": ""})
    st = dash._status_whatsapp()
    assert st["ok"] is True
    assert st["dica"] == ""


# ─────────── contador de envios: feitos × restantes ──────────────────────

def test_contar_envios_soma_feitos_e_restantes(monkeypatch):
    """O painel precisa mostrar quantos ENVIOS já saíram e quantos restam
    (o contador de contatos não respondia "quanto ainda tem que sair")."""
    import importlib.util as _il
    spec = _il.spec_from_file_location("t_fila2", SCRIPTS / "fila_contato.py")
    fila = _il.module_from_spec(spec)
    sys.modules["t_fila2"] = fila
    spec.loader.exec_module(fila)

    monkeypatch.setattr(fila, "carregar_estado", lambda: {
        "historico": {"c1": {"canal": "email"}, "c2": {"canal": "instagram"},
                      "c3": {"canal": "whatsapp"}, "c4": {"canal": "email"}}})
    monkeypatch.setattr(fila, "_carregar_historico_externo", lambda p: {})
    monkeypatch.setattr(fila, "contar_pendentes",
                        lambda: {"email": 2, "instagram": 5, "whatsapp": 1})

    env = fila.contar_envios()
    assert env["feitos_por_canal"] == {"email": 2, "instagram": 1, "whatsapp": 1}
    assert env["feitos_total"] == 4
    assert env["contatos_unicos"] == 4
    assert env["restante_por_canal"] == {"email": 2, "instagram": 5, "whatsapp": 1}
    assert env["envios_restantes"] == 8


def test_contar_pendentes_pagina_o_crm(monkeypatch):
    """contar_pendentes usava limit=300 (que a API ignora) e via só as 200
    primeiras empresas — 2/3 do funil ficava fora da contagem."""
    import importlib.util as _il
    spec = _il.spec_from_file_location("t_fila3", SCRIPTS / "fila_contato.py")
    fila = _il.module_from_spec(spec)
    sys.modules["t_fila3"] = fila
    spec.loader.exec_module(fila)

    chamadas = []

    def _fake(canal, pid=None, **kw):
        chamadas.append(canal)
        if canal == "email":
            return [{"id": "a", "statusProspeccao": "APROVADO", "emailContato": "a@b.c"}]
        if canal == "instagram":
            return [{"id": "b", "statusProspeccao": "APROVADO", "instagramContato": "b"}]
        return []

    monkeypatch.setattr(fila, "listar_companys_elegiveis", _fake)
    monkeypatch.setattr(fila, "carregar_estado", lambda: {"historico": {}})
    monkeypatch.setattr(fila, "_carregar_historico_externo", lambda p: {})

    p = fila.contar_pendentes()
    assert sorted(chamadas) == ["email", "instagram", "whatsapp"], f"canais consultados: {chamadas}"
    assert p == {"email": 1, "instagram": 1, "whatsapp": 0}


# ─────── rate limit do CRM (~100 registros/min) ────────────────────────────

def test_api_retenta_no_429(monkeypatch):
    """429 do CRM não pode derrubar o sender no meio da rodada (bug de
    09/12/2026: o DM já tinha saído e o 429 no PATCH matou o processo)."""
    from scripts import sync_schools_crm as crm

    chamadas = {"n": 0}

    class _Resp:
        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _urlopen(req, timeout=None):
        chamadas["n"] += 1
        if chamadas["n"] == 1:
            import io
            import urllib.error
            raise urllib.error.HTTPError("u", 429, "Too Many Requests", {}, io.BytesIO(b'{"error":"Limit reached (100 tokens per 60000 ms)"}'))
        return _Resp()

    monkeypatch.setattr(crm.urllib.request, "urlopen", _urlopen)
    monkeypatch.setattr(crm.time, "sleep", lambda *_: None) if hasattr(crm, "time") else None
    monkeypatch.setitem(sys.modules, "time", type("T", (), {"sleep": staticmethod(lambda *_: None)}))
    try:
        res = crm.api("GET", "/companies?limit=10")
    finally:
        monkeypatch.undo()
    assert chamadas["n"] == 2, f"deveria ter retentado, chamou {chamadas['n']}x"
    assert res.get("ok") is True


def test_listar_companies_cacheia_entre_chamadas(monkeypatch):
    """A varredura completa custa ~8,5 min do budget do CRM (~100/min).
    Sem cache, o painel (poll de 4s) comia o budget inteiro e os senders
    tomavam 429 no meio da rodada."""
    from scripts import sync_schools_crm as crm

    chamadas = {"n": 0}

    def _api(method, path, body=None, **kw):
        chamadas["n"] += 1
        return {"data": {"companies": [{"id": f"c{i}"} for i in range(200)]},
                "pageInfo": {"hasNextPage": False}}

    monkeypatch.setattr(crm, "api", _api)
    crm._LISTA_CACHE.pop(("PROJ_TESTE", None), None)

    a = crm.listar_companies("PROJ_TESTE")
    n_apos_1 = chamadas["n"]
    b = crm.listar_companies("PROJ_TESTE")
    assert chamadas["n"] == n_apos_1, "a 2a chamada refez a varredura (cache não funcionou)"
    assert len(a) == len(b) == 200


def test_listar_companies_devolve_cache_stale_no_429(monkeypatch):
    """Se a varredura tomar 429, devolve a última lista boa em vez de
    explodir (dado velho > nenhum dado)."""
    from scripts import sync_schools_crm as crm

    estado = {"n": 0}

    def _api(method, path, body=None, **kw):
        estado["n"] += 1
        if estado["n"] == 1:
            return {"data": {"companies": [{"id": "bom"}]}, "pageInfo": {"hasNextPage": False}}
        raise RuntimeError("GET /companies -> HTTP 429")

    monkeypatch.setattr(crm, "api", _api)
    crm._LISTA_CACHE.pop(("PROJ_STALE", None), None)
    assert len(crm.listar_companies("PROJ_STALE")) == 1
    # agora forçamos TTL vencido + 429 -> tem que devolver o stale
    crm._LISTA_CACHE[("PROJ_STALE", None)]["em"] = 0
    out = crm.listar_companies("PROJ_STALE")
    assert [c["id"] for c in out] == ["bom"], f"esperava a lista boa, veio {out}"


def test_sender_usa_query_estreita_do_canal():
    """O orçamento do CRM é ~100 registros/min e o custo de cada request é o
    `limit` pedido. Varrer as 843 empresas a cada rodada matava o sender
    com 429 (bug de 09/12/2026). Cada sender tem que buscar SÓ os
    elegíveis COM o canal dele."""
    import importlib.util as _il
    for mod, canal in (("whatsapp_direct_sender", "whatsappContato"),
                       ("email_direct_sender", "emailContato"),
                       ("ig_direct_sender", "instagramContato")):
        spec = _il.spec_from_file_location(f"t_{mod}", SCRIPTS / f"{mod}.py")
        m = _il.module_from_spec(spec)
        sys.modules[f"t_{mod}"] = m
        spec.loader.exec_module(m)
        src = (SCRIPTS / f"{mod}.py").read_text(encoding="utf-8")
        assert "listar_companys_elegiveis(" in src, f"{mod} não usa a query por canal"
        assert "status_elegivel(" in src, f"{mod} não filtra elegibilidade por canal"
        assert m.CANAL_CRM == canal, f"{mod}: campo {m.CANAL_CRM} != {canal}"


def test_status_elegivel_por_canal():
    """O statusProspeccao é COMPARTILHADO entre os canais. Um status de
    bloqueio de um canal não pode impedir o contato por outro — bug de
    09/12/2026: 3 leads com WhatsApp de celular nunca foram tentados
    porque o Instagram tinha marcado DM_INDISPONIVEL."""
    from scripts.sync_schools_crm import status_elegivel

    # bloqueio global
    for st in ("CONTATO_FEITO", "RESPONDEU", "DESCARTADO"):
        assert status_elegivel(st, "whatsapp") is False
        assert status_elegivel(st, "instagram") is False
    # DM_INDISPONIVEL é do Instagram: bloqueia o Instagram, NÃO o WhatsApp
    assert status_elegivel("DM_INDISPONIVEL", "instagram") is False
    assert status_elegivel("DM_INDISPONIVEL", "whatsapp") is True
    assert status_elegivel("DM_INDISPONIVEL", "email") is True
    # lead quente (indicado por alguém) tem que entrar
    assert status_elegivel("CONTATO_INDICADO", "whatsapp") is True
    assert status_elegivel("CONTATO_INDICADO", "instagram") is True
    # status vazio/não cadastrado é elegível
    for st in ("", None, "APROVADO", "PENDENTE", "NOVO"):
        assert status_elegivel(st, "whatsapp") is True


def test_selector_healer_ev_usa_queryselectorall_e_polling(tmp_path):
    """Corrige as 4 causas do COMPOSER_NAO_ENCONTRADO (09/12/2026):
    1. _ev() usava querySelector (singular) — testava só o 1º <button> da página.
    2. _achar() ignorava timeout_ms (zero polling no cold-start da 1ª DM).
    3. Passos opcionais (botao_seguir/botao_agora_nao) chamavam IA quando ausentes.
    4. _aprender() gravava seletor alucinado no disco ANTES de validar _casa()."""
    from scripts.selector_healer import BLOCO_BROWSER, TEXTO_ESPERADO

    assert "querySelectorAll(sel)" in BLOCO_BROWSER
    assert "document.querySelector(sel)" not in BLOCO_BROWSER

    ns = {"json": json, "TEXTO_ESPERADO": {k: list(v) for k, v in TEXTO_ESPERADO.items()}}
    exec(BLOCO_BROWSER, ns)

    sel_file = tmp_path / "selectors.json"
    sel_file.write_text('{"composer": "div[role=\\"textbox\\"]"}')

    # 1) Passo opcional ausente NÃO chama _aprender nem altera selectors.json
    ia_calls = []
    ns["js"] = lambda script: False
    ns["_aprender"] = lambda passo, motivo, path_json: (ia_calls.append(passo) or "a[href='#']")
    ok, _sel, _novo = ns["_achar"]("botao_seguir", {"botao_seguir": "button"}, str(sel_file), timeout_ms=0, opcional=True)
    assert ok is False
    assert ia_calls == [], "passo opcional não deve acionar IA quando ausente"
    assert json.loads(sel_file.read_text()) == {"composer": 'div[role="textbox"]'}

    # 2) Polling em _achar encontra composer que monta no 2º tick sem chamar IA
    ticks = {"n": 0}

    def _js_delayed(_script):
        ticks["n"] += 1
        return ticks["n"] >= 2

    ns["js"] = _js_delayed
    ok, sel, novo = ns["_achar"]("composer", {"composer": 'div[role="textbox"]'}, str(sel_file), timeout_ms=1500)
    assert ok is True and novo is False
    assert ticks["n"] >= 2
    assert ia_calls == []



# ───────── seletor POR PERFIL + decisão 403 vs seletor (09/12/2026) ─────────

def test_seletor_por_perfil_isola_o_global(tmp_path, monkeypatch):
    """O layout de UM perfil não pode contaminar o seletor global (que é o
    fallback de todos os outros). O aprendizado por perfil fica em
    .selectors.json["perfis"][handle], o global continua no topo do arquivo."""
    import scripts.selector_healer as sh

    sel_file = tmp_path / "selectors.json"
    sel_file.write_text(json.dumps({"composer": "GLOBAL"}))
    monkeypatch.setattr(sh, "SELECTORS_FILE", sel_file)

    # sem seletor de perfil ainda
    assert sh.carregar_seletores_perfil("colegiocil") == {}

    sh.salvar_selector_perfil("@ColegioCIL", "composer", 'div[role="textbox"]')
    # normaliza handle (@ e caixa) e não toca no global
    assert sh.carregar_seletores_perfil("colegiocil") == {"composer": 'div[role="textbox"]'}
    dados = json.loads(sel_file.read_text())
    assert dados["composer"] == "GLOBAL", "o seletor global não pode ser sobrescrito"
    assert dados["perfis"]["colegiocil"]["composer"] == 'div[role="textbox"]'

    # outro perfil não vê nada
    assert sh.carregar_seletores_perfil("outroperfil") == {}


def test_carregar_seletores_global_ignora_a_chave_perfis(tmp_path, monkeypatch):
    """carregar_seletores() (usada pelo sender) tem que devolver só strings de
    passo — a sub-chave "perfis" é um dict e não pode entrar como seletor."""
    import scripts.selector_healer as sh

    sel_file = tmp_path / "selectors.json"
    sel_file.write_text(json.dumps({
        "composer": "GLOBAL",
        "perfis": {"colegiocil": {"composer": "POR_PERFIL"}},
    }))
    monkeypatch.setattr(sh, "SELECTORS_FILE", sel_file)
    sel = sh.carregar_seletores()
    assert sel["composer"] == "GLOBAL"
    assert "perfis" not in sel


def test_contagem_de_falhas_do_perfil(tmp_path, monkeypatch):
    """Falhas do composer são contadas por perfil, para o sender decidir
    quando parar de reprocessar o lead."""
    import scripts.selector_healer as sh

    sel_file = tmp_path / "selectors.json"
    sel_file.write_text("{}")
    monkeypatch.setattr(sh, "SELECTORS_FILE", sel_file)

    assert sh.falhas_perfil("colegiocil") == 0
    assert sh.registrar_falha_perfil("colegiocil") == 1
    assert sh.registrar_falha_perfil("colegiocil") == 2
    assert sh.falhas_perfil("colegiocil") == 2
    assert sh.falhas_perfil("outroperfil") == 0


def test_achar_usa_seletor_do_perfil_antes_do_global(tmp_path):
    """_achar(handle=...) tem que testar o seletor do perfil ANTES do global."""
    from scripts.selector_healer import BLOCO_BROWSER, TEXTO_ESPERADO

    ns = {"json": json, "TEXTO_ESPERADO": {k: list(v) for k, v in TEXTO_ESPERADO.items()}}
    exec(BLOCO_BROWSER, ns)

    sel_file = tmp_path / "selectors.json"
    sel_file.write_text(json.dumps({
        "composer": "GLOBAL",
        "perfis": {"colegiocil": {"composer": "POR_PERFIL"}},
    }))

    testados = []

    def _js(script):
        # registra qual seletor foi consultado e só casa com o do perfil
        if "POR_PERFIL" in script:
            testados.append("POR_PERFIL")
            return True
        if "GLOBAL" in script:
            testados.append("GLOBAL")
        return False

    ns["js"] = _js
    ok, sel, novo = ns["_achar"]("composer", {"composer": "GLOBAL"}, str(sel_file),
                                 timeout_ms=0, handle="colegiocil")
    assert ok is True and sel == "POR_PERFIL" and novo is False
    assert testados and testados[0] == "POR_PERFIL", f"ordem errada: {testados}"


def test_decisao_403_vs_seletor():
    """O sinal de rede separa os dois casos:
    - IG recusou a thread (4xx em create_group_thread) -> DM_INDISPONIVEL
    - thread abriu (200) e o composer não casou          -> COMPOSER_NAO_ENCONTRADO
    Simula window.__igWatch sem browser."""
    from scripts.selector_healer import decidir_status_sem_composer as decidir

    # @colegiocil real: 403 (error_code 1404006)
    assert decidir([["https://www.instagram.com/api/v1/direct_v2/create_group_thread/", 403]]) == "DM_INDISPONIVEL"
    # perfil que funciona: 200 -> problema é seletor
    assert decidir([["/api/v1/direct_v2/create_group_thread/", 200]]) == "COMPOSER_NAO_ENCONTRADO"
    # nada observado -> trata como seletor (não pune sem evidência)
    assert decidir([]) == "COMPOSER_NAO_ENCONTRADO"
    assert decidir(None) == "COMPOSER_NAO_ENCONTRADO"
    # chamada irrelevante não decide nada
    assert decidir([["/api/v1/direct_v2/inbox/", 500]]) == "COMPOSER_NAO_ENCONTRADO"
    # 4xx em outro endpoint do direct não é recusa de thread
    assert decidir([["/api/v1/direct_v2/create_group_thread/", 199]]) == "COMPOSER_NAO_ENCONTRADO"
    # entradas malformadas não derrubam
    assert decidir([None, ["x", "abc"], ["/api/v1/direct_v2/create_group_thread/", 400]]) == "DM_INDISPONIVEL"


def test_sender_marca_dm_indisponivel_apos_falhas_repetidas(monkeypatch):
    """COMPOSER_NAO_ENCONTRADO repetido (sem recusa do IG) tem que sair da
    fila do Instagram depois do limiar — via DM_INDISPONIVEL, que não tira o
    lead de WhatsApp/e-mail."""
    import scripts.ig_direct_sender as ig

    assert ig.COMPOSER_FALHAS_ATE_INDISPONIVEL >= 1
    # a regra de status do CRM: DM_INDISPONIVEL bloqueia só o Instagram
    from scripts.sync_schools_crm import status_elegivel
    assert status_elegivel("DM_INDISPONIVEL", "instagram") is False
    assert status_elegivel("DM_INDISPONIVEL", "whatsapp") is True
    # e o lead não some do filtro do funil: o filtro real do CRM (não o
    # exemplo no docstring) tem que listar DM_INDISPONIVEL.
    src = (SCRIPTS / "sync_schools_crm.py").read_text(encoding="utf-8")
    filtros = [c.split("]")[0] for c in src.split("statusProspeccao[in]:[")[1:]]
    assert any("DM_INDISPONIVEL" in f for f in filtros), filtros


# ───────────── config local + conta Instagram esperada (21/12/2026) ─────────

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


def test_conta_instagram_classificar():
    ci = _carregar("conta_instagram")
    assert ci.classificar({"login": False, "edit": True}, "x")["status"] == "ok"
    assert ci.classificar({"login": True, "edit": False}, "x")["status"] == "deslogado"
    r = ci.classificar({"login": False, "edit": False}, "x")
    assert r["ok"] is False and r["status"] == "outra_conta" and "x" in r["dica"]


def test_eh_fixo_br_e_get_pending_registra_sem_whatsapp(wpp, monkeypatch):
    assert wpp.eh_fixo_br("+552225228089") is True
    assert wpp.eh_fixo_br("+5522998015948") is False
    assert wpp.eh_fixo_br("593962044567") is False

    monkeypatch.setattr(wpp, "listar_companys_elegiveis", lambda *a, **k: [
        {"id": "fixo", "name": "Fixo", "whatsappContato": "+552225228089", "statusProspeccao": "APROVADO"},
        {"id": "cel", "name": "Cel", "whatsappContato": "+5522998015948", "statusProspeccao": "APROVADO"},
    ])
    st = {"historico": {}, "sem_whatsapp": {}}
    pend = wpp.get_pending_schools(limit=10, st=st)
    assert [c["id"] for c in pend] == ["cel"]
    assert "fixo" in st["sem_whatsapp"]
    # volta a rodar: fixo já está em sem_whatsapp e não reaparece
    pend2 = wpp.get_pending_schools(limit=10, st=st)
    assert [c["id"] for c in pend2] == ["cel"]


def test_ainda_elegivel_usa_status_elegivel_por_canal(wpp, monkeypatch):
    monkeypatch.setattr(wpp, "api", lambda *a, **k: {"data": {"c": {"statusProspeccao": "CONTATO_INDICADO"}}})
    assert wpp.ainda_elegivel("c") is True
    monkeypatch.setattr(wpp, "api", lambda *a, **k: {"data": {"c": {"statusProspeccao": "DM_INDISPONIVEL"}}})
    assert wpp.ainda_elegivel("c") is True
    monkeypatch.setattr(wpp, "api", lambda *a, **k: {"data": {"c": {"statusProspeccao": "CONTATO_FEITO"}}})
    assert wpp.ainda_elegivel("c") is False


def test_status_conta_instagram_status_antigo_nao_vale(tmp_path, monkeypatch):
    """Admin trocou a conta esperada: o status gravado para a conta ANTIGA
    não pode continuar valendo como ok (Review Focus)."""
    sys.path.insert(0, str(SCRIPTS))
    import config_leadify as cfg
    import conta_instagram as ci
    monkeypatch.setattr(cfg, "CONFIG_FILE", tmp_path / "cfg.json")
    monkeypatch.setattr(ci, "STATUS_FILE", tmp_path / "status.json")
    ci.STATUS_FILE.write_text(json.dumps({"ok": False, "status": "outra_conta",
                                          "esperada": "devsyncoficial", "dica": "x"}))
    import scripts.dash as dash
    r = dash._status_conta_instagram()
    assert r["esperada"] == "devsyncoficial" and r["verificada"] is True and r["ok"] is False
    cfg.salvar(instagram_conta="outraconta")
    r2 = dash._status_conta_instagram()
    assert r2["esperada"] == "outraconta"
    assert r2["verificada"] is False
    assert r2["ok"] is True, "status da conta antiga não pode bloquear a nova conta"


def test_reset_da_fila_zera_chaves_antigas_dos_canais(tmp_path, monkeypatch, fila):
    """Rodada nova não pode herdar canais_com_erro/bloqueados da anterior."""
    fake_aqui = tmp_path / "leadify"
    (fake_aqui / "scripts").mkdir(parents=True)
    (fake_aqui / "scripts" / "whatsapp_direct_sender.py").write_text("import sys\nsys.exit(0)\n")
    monkeypatch.setattr(fila, "AQUI", fake_aqui)
    monkeypatch.setattr(fila, "STATE_FILE", fake_aqui / ".fila-contato-estado.json")
    monkeypatch.setattr(fila, "_THREAD_STOP_EVENT", _StopEventFalso())
    monkeypatch.setattr(fila, "_sincronizar_historico_apos_canal", lambda canal: None)
    monkeypatch.setattr(fila, "_ler_erro_execucao", lambda canal: "")
    fila.STATE_FILE.write_text(json.dumps({
        "rodando": False,
        "canais_com_erro": {"whatsapp": "erro antigo"},
        "canais_bloqueados": {"instagram": "teto antigo"},
        "canais_concluidos": ["email"],
    }))
    fila._executar_fila_worker(["whatsapp"], {"whatsapp": 5})
    st = json.loads(fila.STATE_FILE.read_text())
    assert st["canais_com_erro"] == {}
    assert st["canais_bloqueados"] == {}
    assert st["canais_concluidos"] == ["whatsapp"]
