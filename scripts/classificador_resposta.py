#!/usr/bin/env python3
"""
Classificador de intenção de resposta de lead, via LLM (9router).

Task 4 do plano "Funil de Vendas + Leitura Automática de Respostas".
Nunca lança exceção para o chamador: qualquer falha (API fora, resposta
mal-formada) vira {"intencao": "outro", "novo_contato": None, "resumo": "erro
ao classificar: <motivo>"}.
"""
import json
import os
import re
import urllib.error
import urllib.request

ROUTER_URL = "http://localhost:20128/v1/chat/completions"
MODELO = "claude-coder"

INTENCOES_VALIDAS = ("indicou_contato", "interesse", "recusou", "pediu_reuniao", "outro")

# Few-shot com casos REAIS vistos nesta base de leads (ver Twenty CRM,
# Colégio Exemplo Modelo, observações de 28/10).
PROMPT_SISTEMA = """Você classifica respostas de escolas a uma mensagem de prospecção comercial \
(oferta de trilha de Robótica/Front-End/IA, parceria gratuita).

Devolva SOMENTE um JSON, sem nenhum texto antes ou depois, exatamente neste formato:
{
  "intencao": "indicou_contato" | "interesse" | "recusou" | "pediu_reuniao" | "outro",
  "novo_contato": {"nome": "...", "cargo": "..." ou null, "email": "..." ou null, "whatsapp": "..." ou null} ou null,
  "resumo": "uma frase curta, para registrar como observação no CRM"
}

Regras:
- "indicou_contato": a resposta aponta outra pessoa/área como responsável (nome, cargo, e-mail ou telefone).
  "novo_contato" só é null se a indicação não tiver NENHUM dado utilizável (nem nome).
- "pediu_reuniao": pediu uma call/reunião/visita, mesmo sem data marcada.
- "interesse": demonstrou interesse real mas sem indicar outro contato nem pedir reunião.
- "recusou": recusou explicitamente a proposta.
- "outro": qualquer coisa vaga, automática (bot de atendimento), ou que não se encaixa acima.
- Extraia e-mail/whatsapp do texto só se estiverem literalmente escritos ali. Nunca invente.

Exemplo 1 (caso real):
Escola: Colégio Exemplo Modelo
Texto: "Marina Souza (coord. pedagógica) indicou a vice-diretor João (joao.silva@exemplomodelo.edu.br) para dar continuidade."
Saída: {"intencao": "indicou_contato", "novo_contato": {"nome": "Roberta", "cargo": "vice-diretora", "email": "joao.silva@exemplomodelo.edu.br", "whatsapp": null}, "resumo": "Adriana indicou a vice-diretor João (joao.silva@exemplomodelo.edu.br) para seguir a conversa."}

Exemplo 2:
Escola: Colégio Teste
Texto: "vamos ver, obrigado"
Saída: {"intencao": "outro", "novo_contato": null, "resumo": "Resposta vaga, sem indicação de próximo passo."}

Exemplo 3:
Escola: Colégio Exemplo
Texto: "manda pro contato dela"
Saída: {"intencao": "indicou_contato", "novo_contato": {"nome": null, "cargo": null, "email": null, "whatsapp": null}, "resumo": "Indicou outro contato, mas sem nome/e-mail/telefone no texto."}
"""

RE_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _validar_contato(novo_contato):
    """Garante email/whatsapp plausíveis; descarta campo inválido mas
    preserva o resto (nome/cargo)."""
    if not isinstance(novo_contato, dict):
        return None
    nome = novo_contato.get("nome")
    cargo = novo_contato.get("cargo")
    email_c = novo_contato.get("email")
    whatsapp = novo_contato.get("whatsapp")

    if email_c and not RE_EMAIL.match(str(email_c).strip()):
        email_c = None
    if whatsapp:
        digitos = re.sub(r"\D", "", str(whatsapp))
        whatsapp = digitos if len(digitos) >= 10 else None

    if not any([nome, cargo, email_c, whatsapp]):
        return None
    return {
        "nome": nome or None,
        "cargo": cargo or None,
        "email": email_c or None,
        "whatsapp": whatsapp or None,
    }


def _extrair_json(texto: str):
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


def classificar_resposta(texto: str, nome_escola: str) -> dict:
    """
    Classifica a intenção de uma resposta de lead via LLM (9router,
    combo `claude-coder`). Nunca lança exceção: falha vira
    {"intencao": "outro", "novo_contato": None, "resumo": "erro ao
    classificar: <motivo>"}.
    """
    erro_padrao = lambda motivo: {
        "intencao": "outro", "novo_contato": None,
        "resumo": f"erro ao classificar: {motivo}"[:300],
    }

    texto = (texto or "").strip()
    if not texto:
        return erro_padrao("texto vazio")

    token = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
    payload = {
        "model": MODELO,
        "stream": False,
        "messages": [
            {"role": "system", "content": PROMPT_SISTEMA},
            {"role": "user", "content": f"Escola: {nome_escola}\nTexto: {texto[:2000]}"},
        ],
    }

    try:
        req = urllib.request.Request(
            ROUTER_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            resp = json.loads(r.read().decode("utf-8"))
    except urllib.error.URLError as e:
        return erro_padrao(f"9router indisponível: {e}")
    except Exception as e:
        return erro_padrao(f"falha na chamada ao LLM: {e}")

    try:
        conteudo = resp["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return erro_padrao(f"resposta do 9router sem conteúdo esperado: {json.dumps(resp)[:200]}")

    try:
        dados = _extrair_json(conteudo)
    except Exception as e:
        return erro_padrao(f"resposta do modelo não é JSON válido: {e}")

    intencao = dados.get("intencao")
    if intencao not in INTENCOES_VALIDAS:
        intencao = "outro"

    novo_contato = _validar_contato(dados.get("novo_contato"))
    resumo = str(dados.get("resumo") or "").strip()[:300] or "sem resumo gerado"

    return {"intencao": intencao, "novo_contato": novo_contato, "resumo": resumo}


if __name__ == "__main__":
    import sys
    texto_teste = sys.argv[1] if len(sys.argv) > 1 else "vamos ver, obrigado"
    escola_teste = sys.argv[2] if len(sys.argv) > 2 else "Colégio Teste"
    print(json.dumps(classificar_resposta(texto_teste, escola_teste),
                     ensure_ascii=False, indent=2))
