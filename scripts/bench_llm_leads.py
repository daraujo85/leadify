#!/usr/bin/env python3
"""
Benchmark dos modelos do Ollama local na tarefa de enriquecimento de leads.

Mesma entrada, mesmo prompt, mesma saída exigida (JSON estrito). Mede:
  - validade do JSON (determinístico: json.loads puro, sem reparo)
  - aderência ao schema (campos obrigatórios, enums, tipos)
  - alucinação (campo preenchido sem evidência nos dados)
  - tempo

Temperatura baixa e amostragem restrita: a tarefa é EXTRAÇÃO, não criação.
Qualquer "criatividade" aqui vira dado inventado no CRM.
"""
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

OLLAMA = "http://127.0.0.1:11434"

# Só modelos de TEXTO. Embeddings não conversam.
IGNORAR = ("nomic-embed", "bge-m3")

# Extração determinística: temperatura 0, sem amostragem criativa.
OPCOES = {
    "temperature": 0,
    "top_k": 1,
    "top_p": 0.1,
    "repeat_penalty": 1.05,
    "seed": 42,          # mesma entrada -> mesma saída
}

PROMPT = """Voce recebe dados brutos de escolas extraidos do Google Maps. Classifique cada uma.

Para CADA escola produza um objeto com EXATAMENTE estes campos:
- "nome": string (copie o nome exato recebido)
- "porte": "pequeno" | "medio" | "grande" | null
- "foco_tech": true | false | null
- "prioridade": 1 | 2 | 3 | 4 | 5
- "perfil": string com no maximo 10 palavras, descrevendo SOMENTE o que esta nos dados

REGRAS:
1. Use APENAS evidencia presente nos dados. Sem evidencia -> null.
2. Nao use conhecimento previo sobre essas escolas. Nao invente fatos.
3. "porte" so pode ser inferido do numero de avaliacoes: <50 pequeno, 50-300 medio, >300 grande.
4. "foco_tech" = true apenas se o nome ou instagram contiverem termos de tecnologia, inovacao, bilingue ou robotica.
5. Sem evidencia de porte => prioridade 3.

Responda APENAS com um array JSON valido. Sem texto antes ou depois. Sem markdown.

DADOS:
{dados}
"""

ESQUEMA = {
    "nome": str,
    "porte": (str, type(None)),
    "foco_tech": (bool, type(None)),
    "prioridade": (int, type(None)),
    "perfil": str,
}
PORTES = ("pequeno", "medio", "grande", None)


def modelos_disponiveis():
    try:
        with urllib.request.urlopen(f"{OLLAMA}/api/tags", timeout=10) as r:
            tags = json.loads(r.read().decode())
        return [m["name"] for m in tags.get("models", [])
                if not any(k in m["name"] for k in IGNORAR)]
    except Exception as e:
        print(f"Ollama indisponível: {e}", file=sys.stderr)
        return []


def chamar(modelo, prompt, num_predict=1200, timeout=300):
    corpo = json.dumps({
        "model": modelo,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "options": {**OPCOES, "num_predict": num_predict},
    }).encode()
    req = urllib.request.Request(f"{OLLAMA}/api/chat", data=corpo,
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read().decode())
    m = d.get("message") or {}
    # modelos de raciocínio devolvem a resposta em "content" ou só "thinking"
    return {
        "content": m.get("content") or "",
        "thinking": m.get("thinking") or "",
        "segundos": round(time.time() - t0, 1),
    }


def extrair_json(texto):
    """Parse estrito: só aceita JSON puro. É o que o CRM vai conseguir consumir."""
    t = (texto or "").strip()
    try:
        return json.loads(t), "puro"
    except Exception:
        pass
    m = re.search(r"```(?:json)?\s*(.+?)```", t, re.S)
    if m:
        try:
            return json.loads(m.group(1).strip()), "markdown"
        except Exception:
            pass
    m = re.search(r"\[.*\]", t, re.S)
    if m:
        try:
            return json.loads(m.group(0)), "extraido"
        except Exception:
            pass
    return None, "invalido"


def validar(dados, esperados):
    """Confere schema e conta erros. Devolve (nota 0-100, lista de problemas)."""
    problemas = []
    if not isinstance(dados, list):
        return 0, ["não é array"]
    if len(dados) != len(esperados):
        problemas.append(f"devolveu {len(dados)} itens, esperado {len(esperados)}")

    nomes_esperados = {e["nome"] for e in esperados}
    nomes_vistos = set()
    falhas_campo = 0

    for item in dados:
        if not isinstance(item, dict):
            falhas_campo += 1
            continue
        for campo, tipo in ESQUEMA.items():
            if campo not in item:
                problemas.append(f"campo ausente: {campo}")
                falhas_campo += 1
                continue
            if not isinstance(item[campo], tipo):
                falhas_campo += 1
        p = item.get("porte")
        if p not in PORTES:
            problemas.append(f"porte inválido: {p!r}")
            falhas_campo += 1
        pr = item.get("prioridade")
        if pr is not None and (not isinstance(pr, int) or not 1 <= pr <= 5):
            problemas.append(f"prioridade fora de 1-5: {pr!r}")
            falhas_campo += 1
        n = item.get("nome")
        if isinstance(n, str):
            if n not in nomes_esperados:
                problemas.append(f"nome inventado/alterado: {n[:40]!r}")
            else:
                nomes_vistos.add(n)

    total_campos = max(len(dados) * len(ESQUEMA), 1)
    nota = max(0, 100 - int(100 * falhas_campo / total_campos))
    if len(nomes_vistos) < len(nomes_esperados):
        nota = int(nota * len(nomes_vistos) / max(len(nomes_esperados), 1))
    return nota, problemas[:8]


def medir_alucinacao(dados, esperados):
    """foco_tech=true sem nenhum termo de tech nos dados de origem = suspeita."""
    termos = ("tec", "inova", "robot", "biling", "bilingual", "steam", "maker",
              "digital", "programa", "computa", "code", "codigo", "tech")
    por_nome = {e["nome"]: e for e in esperados}
    suspeitas = []
    for item in dados or []:
        if not isinstance(item, dict):
            continue
        if item.get("foco_tech") is True:
            orig = por_nome.get(item.get("nome"), {})
            blob = json.dumps(orig, ensure_ascii=False).lower()
            if not any(t in blob for t in termos):
                suspeitas.append(item.get("nome"))
    return suspeitas


def main():
    fonte = Path("/tmp/colegios-sp-privadas.json")
    if not fonte.exists():
        sys.exit(f"Fonte não encontrada: {fonte}")
    todas = json.loads(fonte.read_text())["resultados"]

    amostra, vistas = [], set()
    for r in todas:
        if r["nome"] in vistas:
            continue
        if len(amostra) < 8:
            amostra.append(r)
            vistas.add(r["nome"])
    dados = json.dumps(amostra, ensure_ascii=False)[:4000]
    prompt = PROMPT.format(dados=dados)

    modelos = modelos_disponiveis()
    print(f"Modelos encontrados: {len(modelos)}")
    print(f"Amostra: {len(amostra)} escolas | prompt {len(prompt)} chars")
    print(f"Opções de extração: {OPCOES}\n")

    resultados = []
    for mod in modelos:
        print(f"▶ {mod} ...", flush=True)
        try:
            r = chamar(mod, prompt)
        except Exception as e:
            print(f"  ERRO: {str(e)[:110]}\n")
            resultados.append({"modelo": mod, "erro": str(e)[:200]})
            continue

        dados_json, forma = extrair_json(r["content"])
        if dados_json is None and r["thinking"]:
            dados_json, forma = extrair_json(r["thinking"])
            forma = "thinking:" + forma

        nota, problemas = (0, ["JSON inválido"]) if dados_json is None \
            else validar(dados_json, amostra)
        aluc = medir_alucinacao(dados_json, amostra) if dados_json else []

        resultados.append({
            "modelo": mod, "segundos": r["segundos"], "forma": forma,
            "json_ok": dados_json is not None, "nota_schema": nota,
            "problemas": problemas, "alucinacoes": aluc,
            "tamanho_content": len(r["content"]),
            "tamanho_thinking": len(r["thinking"]),
            "amostra_saida": (r["content"] or r["thinking"])[:200],
        })
        print(f"  {r['segundos']}s | json={forma} | schema={nota} | "
              f"alucinações={len(aluc)} | content={len(r['content'])}b think={len(r['thinking'])}b\n")

    validos = [r for r in resultados if r.get("json_ok")]
    validos.sort(key=lambda x: (-x["nota_schema"], len(x["alucinacoes"]), x["segundos"]))
    invalidos = [r for r in resultados if not r.get("json_ok")]

    print("=" * 78)
    print("RANKING (só modelos que devolveram JSON parseável)")
    print("=" * 78)
    print(f"{'modelo':32} {'nota':>5} {'tempo':>7} {'aluc':>5} {'forma':>16}")
    for r in validos:
        print(f"{r['modelo'][:32]:32} {r['nota_schema']:5} {r['segundos']:6.1f}s "
              f"{len(r['alucinacoes']):5} {r['forma']:>16}")

    if invalidos:
        print(f"\nREPROVADOS ({len(invalidos)}) — não devolveram JSON utilizável:")
        for r in invalidos:
            motivo = r.get("erro") or "JSON inválido"
            print(f"  {r['modelo'][:32]:32} {motivo[:44]}")

    saida = Path("/tmp/bench-leads.json")
    saida.write_text(json.dumps({"amostra": amostra, "opcoes": OPCOES,
                                 "resultados": resultados},
                                ensure_ascii=False, indent=2))
    print(f"\nDetalhes: {saida}")

    if validos:
        v = validos[0]
        print(f"\n🏆 Vencedor: {v['modelo']}")
        print(f"   nota {v['nota_schema']}/100, {v['segundos']}s, "
              f"{len(v['alucinacoes'])} alucinações")


if __name__ == "__main__":
    main()
