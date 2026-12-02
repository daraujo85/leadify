#!/usr/bin/env python3
"""
Agente conversacional BANT do funil de vendas (Garagem do Código / Leadify).

Substitui a classificação one-shot de `classificador_resposta.py`: em vez de
classificar 1 mensagem e parar, este módulo mantém o contexto do lead,
qualifica (Budget, Authority, Need, Timeline), procura quem tem poder de
decisão e decide se a resposta pode seguir sozinha ou precisa do Diego.

Fluxo de um turno (processar_turno):
  0. Estágio 0 — detector de gatekeeper automático (determinístico, sem
     LLM): menu numerado, central de triagem com link de WhatsApp
     genérico, ou resposta idêntica a uma anterior do mesmo lead. Se
     bater, NÃO chama o LLM — não se conversa com máquina. Na 2ª vez
     seguida do mesmo lead, escala pro Diego.
  1. KB de serviço — `kb_servico.carregar_kb()`. Se ausente/malformado,
     fail-closed: escala, nunca gera resposta livre.
  2. Prompt com o KB travado + histórico do lead + estado BANT atual.
  3. Chamada ao 9router (combo `claude-coder`) — devolve JSON com
     resposta sugerida, BANT, contato de autoridade, intenção e novo
     contato.
  4. Guarda determinística pós-LLM — `guarda_promessa.violou_promessa`:
     se a respostaGenerated prometer algo fora do KB (R$, %, desconto,
     contrato), bloqueia e escala, independente do que o LLM sinalizou.
  5. Shadow mode (`AGENTE_BANT_SHADOW=1`): escala SEMPRE, mesmo sem
     gatilho de risco — período de validação, nada sai sozinho.

Nunca levanta exceção pro chamador: qualquer falha vira
{"acao": "erro", "motivo": ...} e a cascata do funil segue rodando.
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))
sys.path.insert(0, str(RAIZ / "scripts"))

from scripts.deteccao_bot import eh_resposta_de_bot
from scripts.kb_servico import carregar_kb
from scripts.guarda_promessa import violou_promessa
from scripts.funil_interacoes import (
    carregar_interacoes,
    contagem_bot_consecutivo,
    contato_atual,
    marcar_escalonamento,
    registrar_interacao,
)
from scripts.escalonamento_wpp import notificar_diego

ROUTER_URL = "http://localhost:20128/v1/chat/completions"
MODELO = "claude-coder"
TIMEOUT = 30

# Enum de intenção compatível com classificador_resposta.py — o status do
# funil (respostas_funil._MAPA_STATUS_POR_INTENCAO) depende desses nomes.
INTENCOES_VALIDAS = ("indicou_contato", "interesse", "recusou",
                     "pediu_reuniao", "outro")

PROMPT_SISTEMA = """Você é o representante da Garagem do Código (DevSync), falando \
com uma escola que respondeu a uma mensagem de parceria sobre trilha de \
Robótica, Front-End e IA.

CONTEXTO DE SERVIÇO (única fonte de verdade sobre nossa oferta — NÃO \
invente nada fora daqui):
{ctx_servico}

REGRAS INVIOLÁVEIS:
- Fale SOMENTE com base no CONTEXTO DE SERVIÇO acima.
- NUNCA prometa: {nunca_prometer}
- Se a escola perguntar algo que não está no contexto (preço, desconto, \
prazo de contrato, garantia de resultado), NÃO responda o substance — \
deixe "resposta_sugerida" como null e sinalize em "escalar".
- Se a resposta for automática (menu, central de atendimento, \
auto-confirmação), não tente conduzir conversa: deixe "resposta_sugerida" \
como null.
- Mensagem curta, cordial, em português do Brasil. Sem enrolação, sem \
markdown, sem emoji em excesso. Assine como Diego Araújo (Garagem do \
Código).

Responda SOMENTE um JSON, sem texto antes ou depois:
{{
  "resposta_sugerida": "texto a enviar pro contato, ou null",
  "bant": {{"budget": "o que se sabe de orçamento, ou null",
            "authority": "quem decide, ou null",
            "need": "qual a dor/necessidade, ou null",
            "timeline": "quando/por que agora, ou null"}},
  "contato_autoridade": {{"nome": str, "cargo": str, "email": str, \
"whatsapp": str}} ou null,
  "intencao": "indicou_contato" | "interesse" | "recusou" | \
"pediu_reuniao" | "outro",
  "novo_contato": {{"nome": str, "cargo": str, "email": str, \
"whatsapp": str}} ou null,
  "escalar": {{"motivo": "por que precisa do humano"}} ou null
}}

Exemplo 1 (escola só agradeçou):
Escola: Colégio Exemplo
Texto: "Obrigado pelo contato, vamos ver."
Saída: {{"resposta_sugerida": "Perfeito, fico à disposição para tirar \
dúvidas quando for útil. Se quiser, me conta se a coordenação pedagógica \
costuma buscar projeto de tecnologia com as turmas?", \
"bant": {{"budget": null, "authority": null, "need": null, \
"timeline": null}}, "contato_autoridade": null, "intencao": "interesse", \
"novo_contato": null, "escalar": null}}

Exemplo 2 (escola pediu reunião):
Escola: Colégio Exemplo
Texto: "Podemos falar por chamada? Sou a coordenadora pedagógica."
Saída: {{"resposta_sugerida": "Claro, Marina! Pode me falar em qual \
horário funciona melhor para vocês — e me confirma o melhor e-mail para \
enviar os detalhes do piloto?", \
"bant": {{"budget": null, "authority": "coordenadora pedagógica", \
"need": "conversa sobre piloto", "timeline": null}}, \
"contato_autoridade": {{"nome": "Marina", "cargo": "coordenadora \
pedagógica", "email": null, "whatsapp": null}}, "intencao": \
"pediu_reuniao", "novo_contato": null, "escalar": null}}
"""


def _token_9router():
    """Token do 9router local. O env var vale em sessão shell interativa;
    processo iniciado por launchd (dashboard em produção) não herda —
    por isso o fallback pro arquivo de secrets (mesmo padrão de
    selector_healer.py)."""
    token = os.environ.get("ANTHROPIC_AUTH_TOKEN", "").strip()
    if token:
        return token
    try:
        arq = Path.home() / ".claude/secrets/9router-local.env"
        for linha in arq.read_text().splitlines():
            if linha.startswith("NINEROUTER_LOCAL_TOKEN="):
                return linha.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


def _extrair_json(texto):
    """Tolera o modelo envolver em ```json ... ``` ou acrescentar texto em
    volta — extrai o primeiro bloco { ... } balanceado."""
    texto = (texto or "").strip()
    texto = re.sub(r"^```(json)?", "", texto).strip()
    texto = re.sub(r"```$", "", texto).strip()
    inicio = texto.find("{")
    if inicio < 0:
        raise ValueError("sem bloco JSON na resposta do modelo")
    profundidade = 0
    for i in range(inicio, len(texto)):
        if texto[i] == "{":
            profundidade += 1
        elif texto[i] == "}":
            profundidade -= 1
            if profundidade == 0:
                return json.loads(texto[inicio:i + 1])
    raise ValueError("bloco JSON não balanceado na resposta do modelo")


def _contexto_servico(kb):
    """Monta o bloco de fatos do KB que vai no prompt."""
    if not kb:
        return "(sem contexto de serviço)"
    partes = []
    oferta = kb.get("oferta_gratuita") or []
    if oferta:
        partes.append("O que oferecemos: " + ", ".join(str(x) for x in oferta))
    if kb.get("duracao_piloto"):
        partes.append("Duração do piloto: " + str(kb["duracao_piloto"]))
    if kb.get("estudajunto"):
        partes.append("EstudaJunto: " + str(kb["estudajunto"]))
    if kb.get("link_institucional"):
        partes.append("Site: " + str(kb["link_institucional"]))
    return "\n".join(partes)


def _historico_lead(company_id, limite=3):
    """Últimas interações do lead pra dar contexto de conversa (canal +
    trecho do texto)."""
    try:
        dados = carregar_interacoes()
    except Exception:
        return []
    entrada = dados.get(company_id) or {}
    interacoes = entrada.get("interacoes") or []
    trechos = []
    for inter in interacoes[-limite:]:
        texto = (inter.get("texto") or "").strip().replace("\n", " ")
        trechos.append(f"[{inter.get('canal')}] {texto[:300]}")
    return trechos


def _chamar_llm(kb, company_id, texto, nome_escola, historico):
    """Chama o 9router e devolve o dict parseado. Levanta exceção em
    qualquer falha (o chamador trata)."""
    ctx = _contexto_servico(kb)
    nunca = ", ".join(str(x) for x in (kb.get("nunca_prometer") or [])) or "(nada)"
    prompt = PROMPT_SISTEMA.format(ctx_servico=ctx, nunca_prometer=nunca)

    hist_txt = ""
    if historico:
        hist_txt = "\n\nCONVERSA ANTERIOR COM ESTE LEAD:\n" + "\n".join(historico)

    user = f"Escola: {nome_escola}\nTexto recebido: {texto[:2000]}{hist_txt}"
    corpo = {
        "model": MODELO,
        "stream": False,
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": user},
        ],
    }
    token = _token_9router()
    if not token:
        raise RuntimeError("token do 9router indisponível")
    req = urllib.request.Request(
        ROUTER_URL,
        data=json.dumps(corpo).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        resp = json.loads(r.read().decode("utf-8"))
    conteudo = resp["choices"][0]["message"]["content"]
    return _extrair_json(conteudo)


def _resposta_vazia(acao, motivo=""):
    return {
        "acao": acao,
        "motivo": motivo,
        "resposta_sugerida": None,
        "bant": {"budget": None, "authority": None, "need": None,
                 "timeline": None},
        "intencao": "outro",
        "novo_contato": None,
    }


def processar_turno(company_id: str, texto: str, canal: str,
                    nome_escola: str) -> dict:
    """
    Processa 1 resposta de lead e devolve a decisão:
    {"acao": "bot_detectado" | "escalar" | "enviar" | "erro", ...}

    Nunca levanta exceção.
    """
    try:
        texto = (texto or "").strip()

        # ── Estágio 0: gatekeeper automático ───────────────────────────
        if texto:
            respostas_anteriores = [i.get("texto") or ""
                                    for i in ((carregar_interacoes().get(company_id) or {})
                                              .get("interacoes") or [])]
            detectado, motivo_bot = eh_resposta_de_bot(texto, respostas_anteriores)
            if detectado:
                registro = _resposta_vazia("bot_detectado", motivo_bot)
                _registrar(company_id, canal, texto, registro, bot_detectado=True)
                if contagem_bot_consecutivo(company_id) >= 2:
                    # 2ª vez seguida: não é coincidence — escala pro Diego
                    registro["acao"] = "escalar"
                    registro["motivo"] = (
                        f"bot de triagem detectado 2x seguido: {motivo_bot}")
                    _escalar(company_id, nome_escola, registro, canal)
                return registro

        # ── KB: fail-closed ────────────────────────────────────────────
        kb = carregar_kb()
        if not kb:
            registro = _resposta_vazia(
                "escalar", "KB de serviço indisponível — não respondo sem base")
            _registrar(company_id, canal, texto, registro)
            _escalar(company_id, nome_escola, registro, canal)
            return registro

        # ── LLM ────────────────────────────────────────────────────────
        historico = _historico_lead(company_id)
        try:
            dados = _chamar_llm(kb, company_id, texto, nome_escola, historico)
        except Exception as e:
            registro = _resposta_vazia("erro", f"falha na chamada ao LLM: {e}"[:200])
            _registrar(company_id, canal, texto, registro)
            return registro

        bant = dados.get("bant") or {}
        if not isinstance(bant, dict):
            bant = {}
        intencao = dados.get("intencao") or "outro"
        if intencao not in INTENCOES_VALIDAS:
            intencao = "outro"
        novo_contato = dados.get("novo_contato")
        if not isinstance(novo_contato, dict):
            novo_contato = None
        sugerida = dados.get("resposta_sugerida")
        if sugerida is not None and not isinstance(sugerida, str):
            sugerida = None

        registro = {
            "acao": "enviar",
            "motivo": "",
            "resposta_sugerida": sugerida,
            "bant": {
                "budget": bant.get("budget"),
                "authority": bant.get("authority"),
                "need": bant.get("need"),
                "timeline": bant.get("timeline"),
            },
            "intencao": intencao,
            "novo_contato": novo_contato,
        }

        # ── Guarda determinística pós-LLM ─────────────────────────────
        violou, motivo = violou_promessa(sugerida or "", kb)
        if violou:
            registro["acao"] = "escalar"
            registro["motivo"] = f"promessa fora do KB: {motivo}"

        # ── Shadow mode ───────────────────────────────────────────────
        if registro["acao"] == "enviar" and os.environ.get("AGENTE_BANT_SHADOW") == "1":
            registro["acao"] = "escalar"
            registro["motivo"] = "shadow mode — aguardando aprovação do Diego"

        # ── O próprio LLM pediu escalonamento ────────────────────────
        if registro["acao"] == "enviar" and isinstance(dados.get("escalar"), dict):
            registro["acao"] = "escalar"
            registro["motivo"] = str(dados["escalar"].get("motivo") or "escalado pelo modelo")

        _registrar(company_id, canal, texto, registro)

        if registro["acao"] == "escalar":
            _escalar(company_id, nome_escola, registro, canal)

        return registro

    except Exception as e:  # rede de segurança — nunca propaga
        return _resposta_vazia("erro", str(e)[:200])


def _registrar(company_id, canal, texto, registro, bot_detectado=False):
    """Grava o turno no histórico. Nunca deixa falhar o fluxo."""
    try:
        registrar_interacao(
            company_id, canal, texto,
            {"intencao": registro.get("intencao"),
             "novo_contato": registro.get("novo_contato"),
             "resumo": registro.get("motivo") or registro.get("acao")},
            registro.get("acao", ""),
            bant=registro.get("bant"),
            bot_detectado=bot_detectado,
        )
    except Exception:
        pass


def _escalar(company_id, nome_escola, registro, canal):
    """Avisa o Diego e marca o lead como aguardando aprovação."""
    motivo = registro.get("motivo") or registro.get("acao") or ""
    sugerida = registro.get("resposta_sugerida") or ""
    try:
        marcar_escalonamento(company_id, motivo, sugerida, {"canal": canal})
    except Exception:
        pass
    try:
        notificar_diego(company_id, nome_escola, motivo, sugerida)
    except Exception:
        pass


if __name__ == "__main__":
    def _fake_llm_bom(*_args, **_kwargs):
        return {
            "resposta_sugerida": "O piloto é gratuito por 1 mês. Faz sentido "
                                  "falar com a coordenação?",
            "bant": {"budget": None, "authority": "coordenação",
                     "need": None, "timeline": None},
            "contato_autoridade": None,
            "intencao": "interesse",
            "novo_contato": None,
            "escalar": None,
        }

    def _fake_llm_promessa(*_args, **_kwargs):
        return {
            "resposta_sugerida": "Posso te dar 20% de desconto",
            "bant": {}, "contato_autoridade": None,
            "intencao": "interesse", "novo_contato": None, "escalar": None,
        }

    def _llm_quebrado(*_args, **_kwargs):
        raise RuntimeError("9router fora do ar")

    def test_turno_detecta_bot_nao_chama_llm():
        original = _chamar_llm
        globals()["_chamar_llm"] = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("não deveria chamar o LLM"))
        try:
            r = processar_turno("cid-x", "1 - Matrículas\n2 - Vagas\n3 - Outros",
                                "whatsapp", "Escola X")
            assert r["acao"] == "bot_detectado", r
        finally:
            globals()["_chamar_llm"] = original

    def test_turno_escala_quando_guarda_promessa_bloqueia():
        original = _chamar_llm
        globals()["_chamar_llm"] = _fake_llm_promessa
        try:
            r = processar_turno("cid-y", "quanto custa?", "whatsapp", "Escola Y")
            assert r["acao"] == "escalar", r
            assert "KB" in r["motivo"], r["motivo"]
        finally:
            globals()["_chamar_llm"] = original

    def test_turno_segunda_vez_bot_escala():
        original = _chamar_llm
        globals()["_chamar_llm"] = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("não deveria chamar o LLM"))
        # menu numerado com 2+ itens (padrão real de bot de triagem)
        menu = ("Bem-vindo! Digite a opção desejada:\n\n"
                "1 - Matrículas para 2027\n2 - Vagas de Emprego\n"
                "3 - Outros assuntos")
        try:
            r1 = processar_turno("cid-z", menu, "whatsapp", "Escola Z")
            assert r1["acao"] == "bot_detectado", r1
            r2 = processar_turno("cid-z", menu, "whatsapp", "Escola Z")
            assert r2["acao"] == "escalar", r2
        finally:
            globals()["_chamar_llm"] = original

    def test_turno_com_llm_bom_manda_enviar():
        original = _chamar_llm
        globals()["_chamar_llm"] = _fake_llm_bom
        try:
            r = processar_turno("cid-w", "Podemos conversar?", "whatsapp",
                                "Escola W")
            assert r["acao"] == "enviar", r
            assert r["resposta_sugerida"]
            assert r["intencao"] == "interesse"
        finally:
            globals()["_chamar_llm"] = original

    def test_turno_com_llm_quebrado_devolve_erro():
        original = _chamar_llm
        globals()["_chamar_llm"] = _llm_quebrado
        try:
            r = processar_turno("cid-v", "oi", "whatsapp", "Escola V")
            assert r["acao"] == "erro", r
        finally:
            globals()["_chamar_llm"] = original

    def test_shadow_mode_escala_sempre():
        original = _chamar_llm
        globals()["_chamar_llm"] = _fake_llm_bom
        os.environ["AGENTE_BANT_SHADOW"] = "1"
        try:
            r = processar_turno("cid-s", "Podemos conversar?", "whatsapp",
                                "Escola S")
            assert r["acao"] == "escalar", r
            assert "shadow" in r["motivo"].lower(), r["motivo"]
        finally:
            os.environ.pop("AGENTE_BANT_SHADOW", None)
            globals()["_chamar_llm"] = original

    try:
        for _t in (test_turno_detecta_bot_nao_chama_llm,
                   test_turno_escala_quando_guarda_promessa_bloqueia,
                   test_turno_segunda_vez_bot_escala,
                   test_turno_com_llm_bom_manda_enviar,
                   test_turno_com_llm_quebrado_devolve_erro,
                   test_shadow_mode_escala_sempre):
            _t()
    finally:
        # limpeza SEMPRE, mesmo se um teste falhar — senão o resíduo
        # contamina a próxima execução (contagem de bot acumulado)
        try:
            _d = carregar_interacoes()
            for _cid in ("cid-x", "cid-y", "cid-z", "cid-w", "cid-v", "cid-s"):
                _d.pop(_cid, None)
            from scripts.funil_interacoes import _salvar
            _salvar(_d)
        except Exception:
            pass

    print("OK — smoke test do agente BANT passou.")
