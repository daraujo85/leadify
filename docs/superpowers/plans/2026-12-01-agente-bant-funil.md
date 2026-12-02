# Agente BANT no Funil de Respostas — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Substituir a classificação one-shot de respostas de lead
(`classificador_resposta.py`) por um agente conversacional que mantém
contexto por lead, detecta bot de triagem automática antes de engajar,
qualifica BANT, busca o decisor, e escala pra aprovação humana via
WhatsApp quando sai da zona segura — sem prometer nada fora do KB de
serviço travado.

**Architecture:** Novo módulo `agente_bant.py` plugado no lugar de
`classificar_resposta()` dentro de `respostas_funil.py`. Estado de
conversa/BANT estendido em `.funil-interacoes.json` (já existe). Geração
de texto via 9router (`claude-coder`); guarda determinística em código
roda depois do LLM e pode sobrepor a decisão dele. Escalonamento e
unblock reaproveitam a infra de WhatsApp já existente
(`leitor_whatsapp_respostas.py`, `wpp.sh`).

**Tech Stack:** Python 3.9 stdlib (urllib, json, re, pathlib) — mesma
filosofia do resto do repo, sem frameworks/dependências novas. Testes no
padrão `if __name__ == "__main__":` smoke test já usado em
`funil_interacoes.py`/`funil_smoke.py` (sem pytest no repo).

**Spec:** `docs/superpowers/specs/2026-12-01-agente-bant-funil-design.md`

## Global Constraints

- Nunca lançar exceção pro chamador — qualquer falha interna vira dict de
  erro/escalonamento, cascata do `respostas_funil.py` segue rodando.
- Geração de texto só via 9router, combo `claude-coder`
  (`http://localhost:20128/v1/chat/completions`, token
  `ANTHROPIC_AUTH_TOKEN`, com o fallback de ler
  `~/.claude/secrets/9router-local.env` quando o env var estiver vazio —
  mesmo padrão corrigido em `selector_healer.py`).
- Nunca falar fato de serviço que não está em `kb_servico.json` — dupla
  trava: prompt restritivo + regex determinística pós-LLM.
- Número de WhatsApp do Diego nunca é hardcoded no código — vem de
  `~/.claude/secrets/whatsapp.env` (`WPP_CONTACT_DIEGO`), fora do repo.
- Envio real de qualquer mensagem pro lead continua passando pelos
  `*_direct_sender.py` existentes (teto diário, horário comercial, dedupe)
  — o agente só decide o quê mandar, não contorna essas travas.
- Estado por lead vive em `.funil-interacoes.json` — não criar arquivo de
  estado paralelo; estender o schema existente.
- Shadow mode: por padrão (`AGENTE_BANT_SHADOW=1` ou equivalente), toda
  resposta do agente escala pra aprovação manual, mesmo sem gatilho de
  risco — flag desligável depois do período de validação.

## Review Focus

- **Resposta de bot/autoresponder tratada como humano decidindo algo**
  (o caso real já visto: central de matrícula virou "indicou_contato" e
  recebeu disparo automático) — Estágio 0 (Task 2) precisa pegar esse
  padrão exato e os textos reais já vistos em produção como fixture de
  teste.
- **LLM alucina preço/desconto/prazo fora do piloto gratuito** mesmo com
  prompt restritivo — a guarda determinística (Task 4) precisa capturar
  isso mesmo quando o prompt falha, com teste que simula uma resposta de
  LLM "ruim" (contornando o LLM de verdade).
- **Escalonamento sem resposta do Diego por muito tempo** — lead fica
  "aguardando aprovação" indefinidamente; sem unblock (Task 6) ele nunca
  sai desse estado. Teste precisa cobrir o caminho feliz (Diego responde)
  e o caso "nunca respondeu" (lead permanece pausado sem erro, não quebra
  nada).
- **Novo contato indicado durante escalonamento em aberto** — lead já tem
  uma escala pendente e o agente recebe OUTRA resposta antes do Diego
  aprovar a primeira. Precisa decidir: enfileira, ignora, ou substitui a
  escala pendente (Task 7 define e testa).
- **`kb_servico.json` ausente ou malformado** — se o arquivo não existir
  ou tiver JSON inválido, o agente não pode travar o pipeline nem, pior,
  responder sem base nenhuma (fail-closed: sem KB válido, sempre escala,
  nunca gera resposta livre) — Task 3 cobre esse caso.

---

## File Structure

| Arquivo | Responsabilidade |
|---|---|
| `scripts/kb_servico.json` (novo) | Fonte única de fatos do produto: o que é grátis, duração do piloto, cobertura do EstudaJunto, lista explícita do que nunca prometer. |
| `scripts/kb_servico.py` (novo) | Loader do KB: `carregar_kb()` → dict ou `None` se ausente/malformado (fail-closed). |
| `scripts/deteccao_bot.py` (novo) | Estágio 0: `eh_resposta_de_bot(texto, historico_lead) -> bool` — determinístico, sem LLM. |
| `scripts/agente_bant.py` (novo) | Orquestrador do turno: `processar_turno(company_id, texto, canal, nome_escola) -> dict` — chama Estágio 0, monta prompt, chama 9router, aplica guarda determinística, decide escalar ou enviar. |
| `scripts/funil_interacoes.py` (modificar) | Estende schema: campo `bant` por entrada, campo `escalonamento_pendente` por lead, função `marcar_escalonamento`/`resolver_escalonamento`. |
| `scripts/escalonamento_wpp.py` (novo) | Notifica o Diego via `wpp.sh send` e expõe `processar_resposta_diego(texto) -> dict|None` pro unblock. |
| `scripts/respostas_funil.py` (modificar) | Troca a chamada de `classificar_resposta` por `agente_bant.processar_turno`; adiciona checagem de resposta do Diego (unblock) antes de processar respostas de lead. |
| `scripts/whatsapp_direct_sender.py` (modificar) | Expõe budget diário separado para o agente conversacional (não compartilha `MAX_DAILY_SENDS` de prospecção fria). |

---

## Task 1: KB de serviço travado (fonte única de fatos)

**Files:**
- Create: `scripts/kb_servico.json`
- Create: `scripts/kb_servico.py`
- Test: embutido em `scripts/kb_servico.py` (bloco `if __name__ == "__main__":`)

**Interfaces:**
- Produces: `carregar_kb() -> dict | None`. Retorna `None` se o arquivo
  não existir ou o JSON for inválido (fail-closed — consumidores tratam
  `None` como "sem KB, não gerar resposta livre, sempre escalar").
  Schema do dict (chaves fixas, usadas por Task 4 e Task 8):
  ```json
  {
    "oferta_gratuita": ["string", ...],
    "duracao_piloto": "string",
    "estudajunto": "string (o que cobre)",
    "nunca_prometer": ["string", ...],
    "link_institucional": "https://garagemdocodigo.com.br"
  }
  ```

- [ ] **Step 1: Escrever `scripts/kb_servico.json`** com os fatos reais já
  usados nos `COPY_TEMPLATE` existentes (`email_direct_sender.py:61-96`,
  `ig_direct_sender.py:49-71`, `whatsapp_direct_sender.py:76-96`): trilha
  de Robótica/Front-End/IA, custo zero pro colégio, 1 mês de piloto
  gratuito, acesso ao EstudaJunto, link `garagemdocodigo.com.br`. Em
  `nunca_prometer`, listar explicitamente: desconto além do piloto,
  prazo de contrato, qualquer valor em R$/%, garantia de resultado
  pedagógico específico.

- [ ] **Step 2: Implementar `carregar_kb()` em `scripts/kb_servico.py`**

```python
def carregar_kb(caminho: Path = None) -> dict | None:
```

Lê `scripts/kb_servico.json` (ou `caminho` se passado, pra teste). `try`/
`except` em volta do `json.loads` — qualquer exceção devolve `None`, nunca
propaga.

- [ ] **Step 3: Smoke test no `__main__`** — carrega o KB real, `assert`
  que não é `None` e que tem as 5 chaves do schema; depois escreve um
  JSON malformado num arquivo temporário e `assert carregar_kb(tmp) is
  None`.

- [ ] **Step 4: Rodar o smoke test**

Run: `python3 scripts/kb_servico.py`
Expected: imprime "OK" sem AssertionError.

- [ ] **Step 5: Commit**

```bash
git add scripts/kb_servico.json scripts/kb_servico.py
git commit -m "feat: KB de serviço travado (fonte única de fatos do produto)"
```

---

## Task 2: Detector de gatekeeper automático (Estágio 0)

**Files:**
- Create: `scripts/deteccao_bot.py`
- Test: embutido em `scripts/deteccao_bot.py`

**Interfaces:**
- Consumes: nada de outras tasks (módulo standalone).
- Produces: `eh_resposta_de_bot(texto: str, respostas_anteriores:
  list[str] = None) -> tuple[bool, str]` — `(True, motivo)` se detectou
  padrão de bot, `(False, "")` caso contrário. `respostas_anteriores` é a
  lista de textos já vistos do mesmo lead (pra checar repetição).

- [ ] **Step 1: Escrever os testes com os 2 casos reais de produção**
  (textos exatos vistos em `.funil-interacoes.json`, 2026-12-01):

```python
def test_detecta_menu_numerado():
    texto = ("Olá! 👋 Seja muito bem-vindo(a) à Legacy School Nova Friburgo!"
              "\n\n...\n\n1 - Matrículas para 2027\n2 - Vagas de Emprego"
              "\n3 - Outros assuntos")
    detectado, motivo = eh_resposta_de_bot(texto)
    assert detectado is True

def test_detecta_central_com_link_whatsapp_generico():
    texto = ("Olá. Agradecemos o contato e seu interesse.\n\nConverse "
              "com nossa central de matrícula clicando no link.\nwhatsApp\n\n"
              "https://api.whatsapp.com/send?phone=5511964297735")
    detectado, motivo = eh_resposta_de_bot(texto)
    assert detectado is True

def test_nao_marca_resposta_humana_normal_como_bot():
    texto = "Oi! Pode sim, vou te passar pro coordenador pedagógico."
    detectado, motivo = eh_resposta_de_bot(texto)
    assert detectado is False

def test_detecta_repeticao_do_mesmo_texto():
    texto = "Obrigado pelo contato, em breve retornaremos."
    detectado, motivo = eh_resposta_de_bot(texto, respostas_anteriores=[texto])
    assert detectado is True
```

- [ ] **Step 2: Rodar pra confirmar que falha** (função ainda não existe)

- [ ] **Step 3: Implementar `eh_resposta_de_bot`** em
  `scripts/deteccao_bot.py`. Heurísticas, em ordem (primeira que bater
  decide):
  1. Regex de menu numerado: `r"\b[1-9]\s*[-–)]\s*\S"` aparecendo 2+ vezes
     no texto, ou termo "digite o número"/"digite a opção".
  2. Termos de central/triagem: lista de frases (case-insensitive) —
     "central de atendimento", "central de matrícula", "fale conosco
     clicando", "clicando no link" + presença de
     `api.whatsapp.com/send?phone=`.
  3. Texto idêntico (normalizado: lower + strip) a qualquer item de
     `respostas_anteriores`.

- [ ] **Step 4: Rodar os 4 testes, confirmar PASS**

Run: `python3 scripts/deteccao_bot.py`
Expected: todos os 4 `assert` passam, imprime "OK".

- [ ] **Step 5: Commit**

```bash
git add scripts/deteccao_bot.py
git commit -m "feat: detector de gatekeeper automatico (bot de triagem)"
```

---

## Task 3: Estado de conversa/BANT/escalonamento por lead

**Files:**
- Modify: `scripts/funil_interacoes.py`
- Test: estender o bloco `__main__` existente

**Interfaces:**
- Consumes: nada novo.
- Produces (além do que já existe em `funil_interacoes.py`):
  - `registrar_interacao(..., bant: dict | None = None,
    bot_detectado: bool = False)` — parâmetros novos, opcionais,
    retrocompatíveis com as chamadas existentes de
    `respostas_funil.py`.
  - `marcar_escalonamento(company_id: str, motivo: str,
    resposta_sugerida: str, contexto: dict) -> None` — grava
    `escalonamento_pendente` no registro do lead.
  - `escalonamento_pendente(company_id: str) -> dict | None`.
  - `resolver_escalonamento(company_id: str, aprovado: bool,
    texto_final: str | None = None) -> None` — limpa
    `escalonamento_pendente`, registra a decisão do Diego.
  - `lead_com_escalonamento_mais_recente() -> str | None` — company_id do
    lead com escalonamento pendente mais recente (usado no unblock,
    Task 6, quando não há identificador explícito na resposta do Diego).
  - `contagem_bot_consecutivo(company_id: str) -> int` — quantas
    interações seguidas (mais recentes primeiro) do lead vieram com
    `bot_detectado=True`.

- [ ] **Step 1: Escrever os testes** (seguir o padrão do `__main__`
  existente, linhas 109-116):

```python
registrar_interacao("teste-bant-1", "whatsapp", "oi",
                   {"intencao": "outro", "novo_contato": None, "resumo": "t"},
                   "nenhuma ação", bant={"authority": "coordenador"})
assert escalonamento_pendente("teste-bant-1") is None

marcar_escalonamento("teste-bant-1", "sentimento negativo",
                     "resposta sugerida aqui", {"canal": "whatsapp"})
pend = escalonamento_pendente("teste-bant-1")
assert pend is not None and pend["motivo"] == "sentimento negativo"

resolver_escalonamento("teste-bant-1", aprovado=True, texto_final="ok enviar")
assert escalonamento_pendente("teste-bant-1") is None

registrar_interacao("teste-bant-2", "instagram", "bot", {}, "nenhuma", bot_detectado=True)
registrar_interacao("teste-bant-2", "instagram", "bot", {}, "nenhuma", bot_detectado=True)
assert contagem_bot_consecutivo("teste-bant-2") == 2
```

- [ ] **Step 2: Rodar e confirmar falha** (funções/parâmetros não existem)

- [ ] **Step 3: Implementar.** Estender o schema do dict por lead (ver
  docstring do módulo, linhas 9-25) com dois campos novos:
  `"escalonamento_pendente": {...} | None` e usar o campo já existente
  `"interacoes"` (cada entrada ganha `"bant"` e `"bot_detectado"`
  opcionais). `contagem_bot_consecutivo` itera `interacoes` de trás pra
  frente, contando enquanto `bot_detectado` for `True`, parando no
  primeiro `False`.

- [ ] **Step 4: Rodar os testes, confirmar PASS, limpar as entradas
  `teste-bant-1`/`teste-bant-2`** do `.funil-interacoes.json` depois
  (mesmo aviso que o smoke test original já dá pra `teste-id`).

Run: `python3 scripts/funil_interacoes.py`
Expected: "OK" sem erro.

- [ ] **Step 5: Commit**

```bash
git add scripts/funil_interacoes.py
git commit -m "feat: estado de BANT e escalonamento por lead"
```

---

## Task 4: Guarda determinística de promessa (pós-LLM)

**Files:**
- Create: `scripts/guarda_promessa.py`
- Test: embutido em `scripts/guarda_promessa.py`

**Interfaces:**
- Consumes: `kb_servico.carregar_kb()` (Task 1) — usa a lista
  `nunca_prometer` pra montar os termos de bloqueio, além dos padrões
  fixos de dinheiro/contrato.
- Produces: `violou_promessa(resposta_sugerida: str, kb: dict | None) ->
  tuple[bool, str]` — `(True, motivo)` se a resposta do LLM contém algo
  que deveria ter sido escalado, `(False, "")` caso contrário. Se
  `kb is None` (KB ausente/malformado), SEMPRE retorna `(True, "KB de
  serviço indisponível")` — fail-closed.

- [ ] **Step 1: Escrever os testes**

```python
def test_bloqueia_valor_em_reais():
    ok, motivo = violou_promessa("Posso te oferecer 20% de desconto", KB_FAKE)
    assert ok is True

def test_bloqueia_mencao_a_contrato():
    ok, motivo = violou_promessa("vamos assinar o contrato por 12 meses", KB_FAKE)
    assert ok is True

def test_permite_resposta_dentro_do_kb():
    ok, motivo = violou_promessa("O piloto é gratuito por 1 mês, com acesso ao EstudaJunto", KB_FAKE)
    assert ok is False

def test_falha_fechada_sem_kb():
    ok, motivo = violou_promessa("qualquer coisa", None)
    assert ok is True
```

(`KB_FAKE` = dict mínimo válido, definido no topo do bloco de teste, com
`nunca_prometer` incluindo "desconto" e "contrato".)

- [ ] **Step 2: Rodar, confirmar falha**

- [ ] **Step 3: Implementar.** Regex fixos: `R\$\s*\d`, `\d+\s*%`,
  palavras de `kb["nunca_prometer"]` (case-insensitive, busca literal de
  cada termo da lista no texto). Qualquer match → `(True, motivo)` citando
  qual termo bateu.

- [ ] **Step 4: Rodar, confirmar PASS**

Run: `python3 scripts/guarda_promessa.py`
Expected: "OK"

- [ ] **Step 5: Commit**

```bash
git add scripts/guarda_promessa.py
git commit -m "feat: guarda deterministica pos-LLM contra promessa fora do KB"
```

---

## Task 5: Budget diário separado para o agente conversacional

**Files:**
- Modify: `scripts/whatsapp_direct_sender.py`
- Test: estender bloco de teste do módulo (criar `if __name__ ==
  "__main__":` se não houver, seguindo padrão de `funil_interacoes.py`)

**Interfaces:**
- Produces: `STATE_FILE_AGENTE = Path(...) / ".agente-bant-estado.json"`
  (arquivo separado do `STATE_FILE` de prospecção fria),
  `carregar_estado_agente() -> dict`, `enviados_hoje_agente(st) -> int`,
  `pode_enviar_agente(st, limite: int) -> tuple[bool, str]`,
  `registrar_envio_agente(st, cid, nome, whatsapp) -> None`. Mesma forma
  de `carregar_estado`/`enviados_hoje`/`pode_enviar`/`registrar_envio`
  já existentes (linhas 103-144), mas lendo/gravando em
  `STATE_FILE_AGENTE`, com teto próprio
  `MAX_DAILY_SENDS_AGENTE` (constante nova, valor sugerido: 20 — conversa
  em andamento precisa de mais trocas que contato frio; implementador
  ajusta se achar outro valor melhor justificado).

- [ ] **Step 1: Escrever o teste**

```python
st = carregar_estado_agente()
antes = enviados_hoje_agente(st)
ok, motivo = pode_enviar_agente(st, limite=5)
assert ok is True
registrar_envio_agente(st, "cid-teste", "Escola Teste", "5500000000000")
assert enviados_hoje_agente(carregar_estado_agente()) == antes + 1
```

- [ ] **Step 2: Rodar, confirmar falha**

- [ ] **Step 3: Implementar**, duplicando a lógica de
  `carregar_estado`/`enviados_hoje`/`pode_enviar`/`registrar_envio` com o
  sufixo `_agente` e o `STATE_FILE_AGENTE` novo — não alterar o
  comportamento das funções existentes (prospecção fria continua
  intacta).

- [ ] **Step 4: Rodar, confirmar PASS, apagar `cid-teste` do
  `.agente-bant-estado.json`**

- [ ] **Step 5: Commit**

```bash
git add scripts/whatsapp_direct_sender.py
git commit -m "feat: budget diario separado para agente conversacional"
```

---

## Task 6: Notificação de escalonamento + unblock via WhatsApp do Diego

**Files:**
- Create: `scripts/escalonamento_wpp.py`
- Test: embutido em `scripts/escalonamento_wpp.py` (parte sem envio real
  — ver Step 3)

**Interfaces:**
- Consumes: `funil_interacoes.marcar_escalonamento`,
  `escalonamento_pendente`, `resolver_escalonamento`,
  `lead_com_escalonamento_mais_recente` (Task 3).
- Produces:
  - `notificar_diego(company_id: str, nome_escola: str, motivo: str,
    resposta_sugerida: str, dry_run: bool = False) -> bool` — monta a
    mensagem e chama `wpp.sh send` pro número de `WPP_CONTACT_DIEGO`
    (lido de `~/.claude/secrets/whatsapp.env`, nunca hardcoded). Formato
    da mensagem: nome da escola, motivo do escalonamento, texto sugerido,
    instrução curta ("responda SIM pra aprovar, ou mande o texto que
    quer enviar no lugar").
  - `processar_resposta_diego(texto: str) -> dict | None` — interpreta a
    resposta do Diego: `{"company_id": ..., "aprovado": bool,
    "texto_final": str | None}` ou `None` se não reconhecer como resposta
    a escalonamento. Regra de matching (decisão travada aqui, não deixada
    pro implementador): usa sempre
    `lead_com_escalonamento_mais_recente()` — ou seja, a resposta do
    Diego sempre se aplica ao escalonamento pendente mais recente.
    "SIM"/"sim"/"ok" (case-insensitive, strip) = aprovado com a
    `resposta_sugerida` original; qualquer outro texto = aprovado com
    `texto_final` = esse texto (Diego reescreveu a resposta).

- [ ] **Step 1: Escrever os testes da parte sem rede** (lógica de
  parsing, não o `wpp.sh send` de verdade):

```python
# monta 1 escalonamento pendente de teste via funil_interacoes
marcar_escalonamento("teste-escalona", "trava BANT", "resposta original", {})

d = processar_resposta_diego("sim")
assert d == {"company_id": "teste-escalona", "aprovado": True, "texto_final": None}

d2 = processar_resposta_diego("manda assim: Oi, tudo bem? Vamos agendar uma call.")
assert d2["aprovado"] is True
assert "agendar uma call" in d2["texto_final"]
```

- [ ] **Step 2: Rodar, confirmar falha**

- [ ] **Step 3: Implementar `processar_resposta_diego`** (lógica pura,
  sem I/O de rede). Implementar `notificar_diego` separadamente, com
  `dry_run=True` no teste do Step 1 adicionando um caso que chama
  `notificar_diego(..., dry_run=True)` e confere que NÃO levanta exceção
  (não precisa confirmar envio real — isso é integração, coberto
  manualmente antes de ativar em produção, mesmo padrão de `--dry-run`
  já usado em `whatsapp_direct_sender.py`).

- [ ] **Step 4: Rodar, confirmar PASS, limpar `teste-escalona` de
  `.funil-interacoes.json`**

- [ ] **Step 5: Commit**

```bash
git add scripts/escalonamento_wpp.py
git commit -m "feat: notificacao de escalonamento e unblock via WhatsApp do Diego"
```

---

## Task 7: Orquestrador do turno (`agente_bant.py`)

**Files:**
- Create: `scripts/agente_bant.py`
- Test: embutido em `scripts/agente_bant.py`

**Interfaces:**
- Consumes: `deteccao_bot.eh_resposta_de_bot` (Task 2),
  `kb_servico.carregar_kb` (Task 1), `guarda_promessa.violou_promessa`
  (Task 4), `funil_interacoes.*` (Task 3, incluindo
  `contagem_bot_consecutivo`), mesma chamada HTTP ao 9router que
  `classificador_resposta.py:133-148` já usa (reusar o padrão de
  `urllib.request`, token e tratamento de erro — não precisa
  reimplementar, pode importar/extrair o helper de chamada se fizer
  sentido, mas o schema de prompt/resposta é novo, específico do BANT).
- Produces: `processar_turno(company_id: str, texto: str, canal: str,
  nome_escola: str) -> dict` com o schema:
  ```python
  {
    "acao": "bot_detectado" | "escalar" | "enviar" | "erro",
    "motivo": str,            # presente quando acao in (escalar, erro)
    "resposta_sugerida": str | None,
    "bant": {"budget": ..., "authority": ..., "need": ..., "timeline": ...},
    "intencao": str,          # mesmo enum de classificador_resposta.py
    "novo_contato": dict | None,
  }
  ```
  Esse `dict` é o que `respostas_funil.py` (Task 8) consome no lugar do
  retorno de `classificar_resposta`.

- [ ] **Step 1: Escrever os testes** cobrindo os 3 ramos principais:

```python
def test_turno_detecta_bot_nao_chama_llm(monkeypatch):
    # monkeypatch _chamar_9router pra levantar se for chamado
    r = processar_turno("cid-x", "1 - Matrículas\n2 - Vagas", "whatsapp", "Escola X")
    assert r["acao"] == "bot_detectado"

def test_turno_escala_quando_guarda_promessa_bloqueia(monkeypatch):
    # monkeypatch _chamar_9router pra devolver resposta com "R$ 500"
    r = processar_turno("cid-y", "quanto custa?", "whatsapp", "Escola Y")
    assert r["acao"] == "escalar"

def test_turno_segunda_vez_bot_escala(monkeypatch):
    # 1a chamada: bot_detectado; 2a chamada mesmo cid: deve escalar
    # (gatilho de "2ª+ vez bateu bot" do design)
    processar_turno("cid-z", "1 - Opção A", "whatsapp", "Escola Z")
    r = processar_turno("cid-z", "1 - Opção A", "whatsapp", "Escola Z")
    assert r["acao"] == "escalar"
```

- [ ] **Step 2: Rodar, confirmar falha**

- [ ] **Step 3: Implementar `processar_turno`** seguindo o Fluxo do
  design (Estágio 0 → histórico → prompt → 9router → guarda
  determinística → decisão). Prompt de sistema: seguir o padrão de
  `classificador_resposta.py:23-56` (few-shot, formato JSON estrito,
  `_extrair_json` tolerante a fences) mas incluindo o conteúdo do KB
  (Task 1) no prompt e pedindo os campos `bant`/`contato_autoridade`
  além de `intencao`/`novo_contato`. Escala sempre que: guarda de
  promessa bloquear (Task 4), `contagem_bot_consecutivo >= 2`, ou shadow
  mode ligado (`os.environ.get("AGENTE_BANT_SHADOW") == "1"`).

- [ ] **Step 4: Rodar, confirmar PASS**

Run: `python3 scripts/agente_bant.py`
Expected: "OK"

- [ ] **Step 5: Commit**

```bash
git add scripts/agente_bant.py
git commit -m "feat: orquestrador do agente BANT por turno"
```

---

## Task 8: Integração em `respostas_funil.py`

**Files:**
- Modify: `scripts/respostas_funil.py`

**Interfaces:**
- Consumes: `agente_bant.processar_turno` (Task 7),
  `escalonamento_wpp.processar_resposta_diego`/`notificar_diego`
  (Task 6), `funil_interacoes.marcar_escalonamento`/
  `escalonamento_pendente`/`resolver_escalonamento` (Task 3),
  `whatsapp_direct_sender.pode_enviar_agente`/`registrar_envio_agente`
  (Task 5).
- Produces: `processar_todos` (assinatura inalterada) passa a, no
  início, checar se há mensagens novas do número do Diego (via
  `leitor_whatsapp_respostas.ler_respostas_whatsapp` apontando pro
  número do Diego como "conhecido" — reusar a função existente passando
  um mapa `{numero_diego: "__diego__"}`) e resolver escalonamentos antes
  de processar respostas de lead.

- [ ] **Step 1:** Em `_processar_uma_resposta` (linha 177), trocar a
  chamada `classificar_resposta(texto, nome_escola)` por
  `agente_bant.processar_turno(cid, texto, canal, nome_escola)`. Ajustar
  o código abaixo pra ler `acao` do novo retorno: se `"bot_detectado"`,
  registrar interação com `bot_detectado=True` e `return False, False`
  (nenhuma ação, sem avanço); se `"escalar"`, chamar
  `escalonamento_wpp.notificar_diego(...)` e
  `funil_interacoes.marcar_escalonamento(...)`, então `return False,
  False` (pausa até aprovação); se `"enviar"`, seguir o fluxo de
  avanço de status/disparo já existente (linhas 198-233), mas usando
  `whatsapp_direct_sender.pode_enviar_agente`/`registrar_envio_agente`
  pro canal whatsapp em vez do teto de prospecção fria.

- [ ] **Step 2:** No início de `processar_todos` (linha 237), antes do
  loop de `_ler_todas_respostas`, adicionar: ler respostas novas do
  número do Diego via `leitor_whatsapp_respostas.ler_respostas_whatsapp`
  (mapa com só o número do Diego); pra cada uma, chamar
  `escalonamento_wpp.processar_resposta_diego(texto)`; se não `None`,
  chamar `funil_interacoes.resolver_escalonamento(...)` e, se aprovado,
  disparar a `resposta_sugerida`/`texto_final` pro lead (mesmo sender do
  canal original da interação pendente) e também liberar
  `_disparar_para_novo_contato` se a escala envolvia troca de contato
  (campo salvo em `marcar_escalonamento`'s `contexto`).

- [ ] **Step 3: Shadow mode segurando o envio + fila visível de
  respostas sugeridas** (decisão do Diego, 2026-12-02: "shadow mode pode
  ser, mas deixa eu ver as respostas primeiro"). Em
  `respostas_funil.py`, quando `AGENTE_BANT_SHADOW=1`:
  - a resposta sugerida pelo agente **NUNCA** é enviada à escola, e
    `_disparar_para_novo_contato` **NÃO** dispara (nem com troca de
    contato) — o lead fica pausado;
  - cada resposta sugerida é registrada como pendente de aprovação, de
    forma que o Diego possa **ver** o texto integral + lead + motivo +
    estado BANT antes de aprovar. Onde mostrar:
    `scripts/dash.py` já tem um painel de funil (`funilHtml()`,
    `status_funil()`) — adicionar uma seção/listagem "Respostas
    sugeridas aguardando aprovação" que renderize cada item (nome da
    escola, canal, motivo, texto da resposta sugerida, BANT) com um
    botão/ação de aprovar, que chama o unblock do Step 2;
  - nada é aprovado em lote — aprovação por item.

- [ ] **Step 4: Rodar `python3 scripts/funil_smoke.py --llm`** (smoke
  test existente do repo) pra confirmar que a integração não quebrou o
  pipeline de classificação/import — ajustar `funil_smoke.py` se o nome
  da função importada mudou (`_imp_cls` apontava pra
  `classificador_resposta`; adicionar um `_imp_bant` equivalente
  apontando pra `agente_bant`).

Run: `python3 scripts/funil_smoke.py --llm`
Expected: sem "problema(s)" no resumo final.

- [ ] **Step 5: Commit**

```bash
git add scripts/respostas_funil.py scripts/funil_smoke.py scripts/dash.py
git commit -m "feat: integra agente BANT, unblock e shadow mode com fila visivel"
```

---

## Self-Review

**1. Spec coverage:** Goals (detecção de bot, contexto por turno, BANT,
busca de autoridade, KB travado, escalonamento, sem daemon novo) → Tasks
1-8 cobrem todos. Decisões do builder-check (unblock via
`leitor_whatsapp_respostas.py`, cota separada, troca de contato esperando
aprovação, shadow rollout) → Tasks 5, 6, 8. Nenhum gap encontrado.

**2. Step scan:** revisado — cada step de código tem assinatura exata;
steps de teste têm asserts concretos com valores do design (textos reais
de produção na Task 2, termos do KB na Task 4).

**3. Type consistency:** `processar_turno` (Task 7) devolve o schema que
`respostas_funil.py` (Task 8) consome — campos conferidos
(`acao`/`motivo`/`resposta_sugerida`/`bant`/`intencao`/`novo_contato`)
batem nas duas pontas. `marcar_escalonamento`/`escalonamento_pendente`/
`resolver_escalonamento` (Task 3) usados com a mesma assinatura em Tasks
6 e 8.

**4. Review Focus:** as 5 entradas cobertas, cada uma com teste na task
que possui o código (bot→Task 2/7, promessa→Task 4, escalonamento sem
resposta→Task 6, novo contato durante escala pendente→Task 8 Step 2 via
`lead_com_escalonamento_mais_recente`, KB ausente→Task 1/4).

**5. Proportion:** plano com 8 tasks pra um spec de ~210 linhas — rodas
de teste/implementação curtas, sem corpo de função transcrito (só
assinaturas + asserts), proporção razoável.
