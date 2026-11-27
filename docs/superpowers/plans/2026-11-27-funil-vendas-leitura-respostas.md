# Funil de Vendas + Leitura Automática de Respostas — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ler respostas dos leads já contatados em WhatsApp, Instagram e E-mail,
classificar a intenção via LLM, atualizar o CRM/funil automaticamente, e
disparar contato pro novo responsável quando um é indicado — tudo integrado
ao mesmo "Iniciar contato" que já existe.

**Architecture:** Um novo módulo `respostas_funil.py` concentra: leitura
crua por canal (WhatsApp via `wpp.sh since`, Instagram via browser-harness
reaproveitando `monitor_replies.py`, E-mail via IMAP novo), um classificador
único via 9router que normaliza as 3 fontes pro mesmo esquema de saída, e
a aplicação do resultado (atualizar `statusProspeccao`+observações no Twenty,
gravar em `.funil-interacoes.json`, e opcionalmente disparar contato pro novo
responsável reusando `email_direct_sender.enviar_email`/
`ig_direct_sender.send_direct_to_profile`/`whatsapp_direct_sender._enviar_whatsapp_real`).
`fila_contato.py` ganha uma 4ª "etapa" no mesmo worker que já dispara
email/instagram/whatsapp — chamando `respostas_funil.processar_todos()` antes
ou depois dos 3 canais de envio.

**Tech Stack:** Python 3.9 (stdlib: `imaplib`, `email`, `json`, `urllib`),
9router (`http://localhost:20128/v1/chat/completions`, combo `claude-coder`),
`wpp.sh` (skill whatsapp-message), browser-harness (reaproveitando
`scripts/monitor_replies.py`), Twenty CRM REST (`scripts/sync_schools_crm.py`).

**Spec:** `docs/superpowers/specs/2026-11-27-funil-vendas-leitura-respostas-design.md`

## Global Constraints

- Sem suite de testes automatizados no projeto — toda verificação é manual,
  rodando o script real contra dados/serviços reais e inspecionando a saída
  (mesmo padrão já usado em `email_direct_sender.py`/`ig_direct_sender.py`).
  Cada task troca "escreva o teste que falha" por "rode o script e confira
  a saída esperada".
- IMAP já está configurado e testado: `~/.claude/secrets/devsync-mail.env`
  tem `IMAP_HOST=mail.devsync.com.br`, `IMAP_PORT=993`,
  `IMAP_USERNAME=<seu-usuario@seu-dominio>`, `IMAP_PASSWORD` (mesmo arquivo
  do SMTP existente). Login confirmado via `imaplib.IMAP4_SSL` nesta sessão.
- 9router responde em `http://localhost:20128/v1/chat/completions`, formato
  OpenAI-compatible, `Authorization: Bearer $ANTHROPIC_AUTH_TOKEN`. Combo
  `claude-coder` confirmado respondendo (`stream: false` pra resposta única).
- Classificação e disparo automático SEM aprovação humana intermediária —
  decisão explícita do Diego (ver spec).
- Novo contato indicado SUBSTITUI o campo de contato ativo no CRM
  (`emailContato`/`whatsappContato`/`instagramContato`), preservando o
  anterior em `.funil-interacoes.json` e nas observações do Twenty.
- `GANHO`/`PERDIDO` ficam de fora da automação desta v1 (ver spec Non-goals)
  — só os status intermediários são setados automaticamente.
- Todo PATCH no Twenty preserva `observacoes` anteriores (append, nunca
  sobrescreve) — mesmo padrão já usado em `email_direct_sender.py:210-214`.
- Nunca travar o fluxo de envio normal por falha na leitura de resposta —
  toda falha de leitura é best-effort (log + segue em frente).

## Review Focus

- **Resposta ambígua sem contato nem indicação clara** ("vamos ver", "ok
  obrigado") — o classificador tem que devolver `intencao: "outro"` e
  `novo_contato: null` sem inventar dado, e o funil avança só para
  `EM_CONVERSA`, nunca para `CONTATO_INDICADO`.
- **Mensagem com e-mail/telefone de formato inválido** (ex: "manda pro
  contato dela" sem e-mail/telefone real no texto) — a validação de formato
  tem que rejeitar e não substituir o contato do CRM com lixo.
- **Resposta chega de um número/perfil que não está em nenhum lead
  conhecido** (ex: alguémте respondeu de um número diferente do cadastrado)
  — não deve criar nem atualizar nenhum registro, só logar e ignorar.
- **IMAP com credencial errada ou caixa vazia** — o leitor de e-mail não
  pode lançar exceção não tratada que derruba o resto do fluxo de contato;
  tem que logar erro e continuar os outros canais.
- **O mesmo e-mail/mensagem é lido duas vezes** (reprocessamento numa
  rodada seguinte) — precisa de um cursor/marca de "já processado" por
  canal, pra nunca reclassificar nem disparar duas vezes pra cima da mesma
  resposta.

---

## Task 1: Leitor de respostas do WhatsApp

**Files:**
- Create: `scripts/leitor_whatsapp_respostas.py`
- Test: manual (rodar o script contra um lead real que já recebeu mensagem)

**Interfaces:**
- Produces: `ler_respostas_whatsapp(desde_ts: float, numeros_conhecidos: dict[str, str]) -> list[dict]`
  onde `numeros_conhecidos` mapeia `numero_limpo -> company_id`, e cada item
  da lista devolvida é
  `{"company_id": str, "numero": str, "texto": str, "timestamp": float}`
  — uma entrada por mensagem nova recebida (`fromMe: False`) de um número
  conhecido, desde `desde_ts`.

- [ ] **Step 1: Escrever o script com a função `ler_respostas_whatsapp`**

Usa `subprocess.run([WPP_SH, "since", str(int(desde_ts)), "--json"], ...)`
com `WPP_BASE_URL=<WPP_BASE_URL>` no ambiente (mesmo
padrão de `whatsapp_direct_sender._enviar_whatsapp_real`). Faz parse do JSON
devolvido (array ou `{"messages": [...]}"`, ver comentário em `wpp.sh:232-280`
sobre o formato enxuto), filtra por `fromMe == False`, extrai dígitos do
campo `chatId`/`from` e casa contra `numeros_conhecidos` (normalizando com
`re.sub(r"\D", "", ...)` igual já feito em `whatsapp_direct_sender.py`).

- [ ] **Step 2: Rodar manualmente contra um lead real**

Comando: `python3 scripts/leitor_whatsapp_respostas.py --desde <timestamp de
1 dia atrás> --teste` (adicionar um bloco `if __name__ == "__main__"` com
`argparse` que imprime o resultado em JSON legível).
Esperado: lista vazia ou com as respostas reais já recebidas nesta sessão
(ex: o "chegou" que o Diego confirmou sobre Restaurante Escola Maricá, se
ainda estiver na janela de tempo).

- [ ] **Step 3: Commit**

```bash
git add scripts/leitor_whatsapp_respostas.py
git commit -m "feat: leitor de respostas de WhatsApp para o funil"
```

---

## Task 2: Leitor de respostas do Instagram

**Files:**
- Modify: `scripts/monitor_replies.py` (reaproveitar `check_inbox_via_harness`)
- Create: `scripts/leitor_instagram_respostas.py`

**Interfaces:**
- Consumes: `check_inbox_via_harness() -> list[dict]` de
  `scripts/monitor_replies.py` (já existe, devolve
  `[{"url": str, "preview": str, "unread": bool}, ...]`)
- Produces: `ler_respostas_instagram(handles_conhecidos: dict[str, str]) -> list[dict]`
  onde `handles_conhecidos` mapeia `handle_lower -> company_id`, devolve
  `[{"company_id": str, "handle": str, "texto": str}, ...]` — uma entrada
  por thread não lida cujo handle bate com um lead conhecido.

- [ ] **Step 1: Ajustar `check_inbox_via_harness` para extrair o handle do `url`**

Em `scripts/monitor_replies.py`, a URL de cada thread é
`https://www.instagram.com/direct/t/<thread_id>/` — não dá pra extrair
handle da URL sozinha. Em vez disso, abrir cada thread não lida
(`new_tab(t["url"])`, `wait_for_load()`) e extrair o nome do contato do
cabeçalho da conversa (`document.querySelector('header')` ou título da
página, já usado em outros pontos do projeto, ver `ig_direct_sender.py:220`
para o padrão de busca por texto no header). Adicionar essa extração como
nova função `extrair_handle_da_thread(url: str) -> str | None` neste mesmo
arquivo.

- [ ] **Step 2: Escrever `ler_respostas_instagram` em `scripts/leitor_instagram_respostas.py`**

Chama `check_inbox_via_harness()`, filtra `unread == True`, para cada uma
chama `extrair_handle_da_thread`, casa contra `handles_conhecidos`, e para
as que baterem, extrai o texto da última mensagem recebida da própria
thread (reaproveitar a mesma aba já aberta antes de fechar, via
`js(...)` buscando o último `div[dir="auto"]`/`div[role="row"]` que não
seja `fromMe` — mesmo tipo de seletor tentado nesta sessão ao verificar
"Restaurante Escola Maricá").

- [ ] **Step 3: Rodar manualmente**

Comando: `python3 scripts/leitor_instagram_respostas.py --teste`
Esperado: lista com pelo menos 1 entrada se houver resposta não lida de
um lead conhecido (ex: confirmar contra o Chrome correto, não o headless
nem o app SessionFlow — ver lição desta sessão sobre identificar a aba
certa por título antes de usar).

- [ ] **Step 4: Commit**

```bash
git add scripts/monitor_replies.py scripts/leitor_instagram_respostas.py
git commit -m "feat: leitor de respostas de Instagram para o funil"
```

---

## Task 3: Leitor de respostas de E-mail (IMAP)

**Files:**
- Create: `scripts/leitor_email_respostas.py`

**Interfaces:**
- Produces: `ler_respostas_email(desde_ts: float, emails_conhecidos: dict[str, str]) -> list[dict]`
  onde `emails_conhecidos` mapeia `email_lower -> company_id`, devolve
  `[{"company_id": str, "email_remetente": str, "assunto": str, "texto": str, "timestamp": float}, ...]`.

- [ ] **Step 1: Escrever a conexão IMAP**

Usa `imaplib.IMAP4_SSL(env["IMAP_HOST"], int(env["IMAP_PORT"]))` +
`m.login(env["IMAP_USERNAME"], env["IMAP_PASSWORD"])`, reusando o parser de
`.claude/secrets/devsync-mail.env` já existente em
`email_direct_sender._env_smtp()` (mover essa função pro novo arquivo ou
importar — decisão do implementador, mas sem duplicar o parser).
Seleciona `INBOX`, busca `SINCE <data>` (IMAP usa resolução de dia, não
timestamp exato — filtrar por timestamp exato depois de parsear cada
e-mail), lista mensagens, decodifica remetente via `email.message_from_bytes`
+ `email.header.decode_header`.

- [ ] **Step 2: Escrever `ler_respostas_email`**

Para cada mensagem no range, extrai o e-mail do remetente (campo `From`,
parseado com `email.utils.parseaddr`), casa contra `emails_conhecidos`
(case-insensitive), extrai o corpo de texto puro (preferir
`get_payload(decode=True)` da parte `text/plain`; se só houver `text/html`,
decidir entre usar como está ou extrair texto — decisão do implementador,
mantendo simples: regex básica de remoção de tags é aceitável aqui).

- [ ] **Step 3: Rodar manualmente**

Comando: `python3 scripts/leitor_email_respostas.py --desde <data de alguns
dias atrás> --teste`
Esperado: roda sem exceção mesmo que a caixa esteja vazia de respostas reais
(login OK já confirmado nesta sessão); se houver alguma resposta real de
teste enviada propositalmente, ela aparece na lista.

- [ ] **Step 4: Commit**

```bash
git add scripts/leitor_email_respostas.py
git commit -m "feat: leitor de respostas de e-mail via IMAP para o funil"
```

---

## Task 4: Classificador de intenção via LLM

**Files:**
- Create: `scripts/classificador_resposta.py`

**Interfaces:**
- Produces: `classificar_resposta(texto: str, nome_escola: str) -> dict`
  devolvendo exatamente:
  ```python
  {
      "intencao": "indicou_contato" | "interesse" | "recusou" | "pediu_reuniao" | "outro",
      "novo_contato": {"nome": str, "cargo": str | None, "email": str | None, "whatsapp": str | None} | None,
      "resumo": str,  # 1 frase, para a observação do CRM
  }
  ```
  Em caso de falha (API fora, resposta mal-formada), devolve
  `{"intencao": "outro", "novo_contato": None, "resumo": "erro ao classificar: <motivo>"}`
  — nunca lança exceção para o chamador.

- [ ] **Step 1: Escrever o prompt e a chamada ao 9router**

POST em `http://localhost:20128/v1/chat/completions`,
`model: "claude-coder"`, `stream: false`, mensagem única com o texto da
resposta + nome da escola + instrução pedindo APENAS o JSON acima (sem
texto fora do JSON). Usar `os.environ["ANTHROPIC_AUTH_TOKEN"]` para o header
`Authorization: Bearer`. Incluir no prompt 2-3 exemplos few-shot baseados
nos casos reais já vistos: a resposta real do Colégio Exemplo Modelo (texto
de observações já no CRM — reaproveitar como exemplo de `indicou_contato`),
e um exemplo de `outro` (resposta vaga).

- [ ] **Step 2: Fazer o parse defensivo da resposta do LLM**

Extrai o `content` da resposta, tenta `json.loads` (tolerando o modelo
envolver em ```` ```json ```` — strip antes de parsear), valida que
`intencao` é um dos 5 valores aceitos (senão cai em `"outro"`), valida que
se `novo_contato.email` existir, bate num regex simples de e-mail (senão
descarta o campo `email` mas mantém o resto), mesmo para `whatsapp` (regex
de dígitos, mínimo 10).

- [ ] **Step 3: Rodar manualmente com os casos do Review Focus**

Testar via `python3 -c` chamando a função com:
1. O texto real do Colégio Exemplo Modelo → esperado `intencao:
   "indicou_contato"`, `novo_contato.email == "joao.silva@exemplomodelo.edu.br"`.
2. `"vamos ver, obrigado"` → esperado `intencao: "outro"`,
   `novo_contato: None`.
3. `"manda pro contato dela"` (sem e-mail/telefone no texto) → esperado
   `novo_contato: None` (ou com campos de contato vazios/None mesmo que
   `nome` apareça).
4. Simular a API fora do ar (ex: `ANTHROPIC_AUTH_TOKEN` errado) → esperado
   não lançar exceção, devolver `intencao: "outro"` com `resumo` explicando
   o erro.

- [ ] **Step 4: Commit**

```bash
git add scripts/classificador_resposta.py
git commit -m "feat: classificador de intenção de resposta via LLM"
```

---

## Task 5: Esquema e persistência do histórico (`.funil-interacoes.json`)

**Files:**
- Create: `scripts/funil_interacoes.py`

**Interfaces:**
- Produces:
  - `carregar_interacoes() -> dict` (carrega `.funil-interacoes.json`, `{}` se não existir)
  - `registrar_interacao(company_id: str, canal: str, texto: str, classificacao: dict, acao_tomada: str) -> None`
    (adiciona uma entrada à lista de interações do lead e salva atomicamente,
    mesmo padrão `tmp + replace` já usado em `fila_contato.salvar_estado`)
  - `contato_atual(company_id: str) -> dict | None` (devolve o último
    contato ativo registrado para esse lead, se já foi substituído alguma
    vez; `None` se nunca mudou do cadastro original do CRM)
  - `ja_processado(company_id: str, canal: str, timestamp: float) -> bool`
    (evita reprocessar a mesma resposta — ver Review Focus sobre
    reprocessamento)

- [ ] **Step 1: Definir e escrever o esquema do arquivo**

```python
# .funil-interacoes.json
{
  "<company_id>": {
    "interacoes": [
      {
        "canal": "whatsapp" | "instagram" | "email",
        "texto": str,
        "timestamp": float,
        "classificacao": {...},  # saída de classificar_resposta
        "acao_tomada": str,  # ex: "status->CONTATO_INDICADO; contato substituído; mensagem disparada"
        "em": str,  # ISO timestamp de quando foi processado
      },
      ...
    ],
    "contato_ativo": {"email": str|None, "whatsapp": str|None, "instagram": str|None} | None
  }
}
```

- [ ] **Step 2: Implementar as 4 funções da interface**

`registrar_interacao` sempre faz append (nunca sobrescreve histórico) e
atualiza `contato_ativo` só quando `classificacao["novo_contato"]` não é
`None` e tem pelo menos um campo de contato válido. `ja_processado` compara
contra o último timestamp já registrado para aquele canal.

- [ ] **Step 3: Rodar manualmente**

```python
from scripts.funil_interacoes import registrar_interacao, contato_atual, ja_processado
registrar_interacao("teste-id", "whatsapp", "oi", {"intencao": "outro", "novo_contato": None, "resumo": "teste"}, "status mantido")
assert contato_atual("teste-id") is None  # sem novo_contato, não muda
assert ja_processado("teste-id", "whatsapp", 0) is True  # já tem registro mais novo
```
Rodar isso via `python3 -c "..."`, conferir que `.funil-interacoes.json` foi
criado com o formato esperado, e limpar a entrada de teste manualmente
depois.

- [ ] **Step 4: Commit**

```bash
git add scripts/funil_interacoes.py
git commit -m "feat: histórico estruturado de interações do funil"
```

---

## Task 6: Orquestrador do funil — `respostas_funil.py`

**Files:**
- Create: `scripts/respostas_funil.py`

**Interfaces:**
- Consumes:
  - `ler_respostas_whatsapp`, `ler_respostas_instagram`, `ler_respostas_email`
    (Tasks 1-3)
  - `classificar_resposta` (Task 4)
  - `registrar_interacao`, `contato_atual`, `ja_processado` (Task 5)
  - `sync_schools_crm.api` (já existe)
  - `email_direct_sender.enviar_email`, `ig_direct_sender.send_direct_to_profile`,
    `whatsapp_direct_sender._enviar_whatsapp_real` (já existem, reusados para
    disparar pro novo contato indicado)
- Produces: `processar_todos(desde_ts: float) -> dict` devolvendo um resumo
  `{"processadas": int, "avancaram": int, "novos_contatos": int, "erros": list[str]}`
  — chamado por `fila_contato.py` (Task 7).

- [ ] **Step 1: Montar os mapas de "conhecidos" a partir do CRM**

Consulta `GET /companies?filter=projetoId...&limit=300` (mesmo padrão já
usado em `*_direct_sender.get_pending_schools`), monta 3 dicts
(`numeros_conhecidos`, `handles_conhecidos`, `emails_conhecidos`) a partir de
`whatsappContato`/`instagramContato`/`emailContato` de empresas com
`statusProspeccao` em `("CONTATO_FEITO", "RESPONDEU", "EM_CONVERSA",
"CONTATO_INDICADO")` — só vale ler resposta de quem já foi contatado.

- [ ] **Step 2: Para cada resposta lida (dos 3 canais), aplicar o fluxo de classificação + ação**

Pseudocódigo do core (sem código, é o fluxo que o implementador escreve):
para cada resposta, checar `ja_processado`; se já processado, pular; senão
chamar `classificar_resposta`; mapear `intencao` para o novo
`statusProspeccao` conforme a tabela da spec (`indicou_contato` →
`CONTATO_INDICADO`, `pediu_reuniao` → `REUNIAO_SOLICITADA`, `interesse`/
`outro` → `EM_CONVERSA` caso ainda não estivesse em um estágio mais
avançado, `recusou` → não mexe automaticamente, fica para decisão manual —
ver spec Anti-goals sobre não fechar `PERDIDO` sozinho); fazer o PATCH no
Twenty (status + observações append, nota com canal/data/resumo, mesmo
formato de `[validação ...]`/`[manual] ...` já usado em
`orquestra_validacao.gravar_veredito` e `dash.py:2122`); chamar
`registrar_interacao`; se `novo_contato` tiver e-mail/whatsapp válido,
fazer PATCH trocando o campo de contato correspondente no CRM E disparar
mensagem de apresentação pro novo contato usando o sender do canal
correspondente (reaproveitando os templates de `format_copy` já existentes
em cada `*_direct_sender.py`, adaptando a saudação para citar quem indicou,
ex: "Fulana me indicou seu contato...").

- [ ] **Step 3: Escrever `processar_todos`**

Chama os 3 leitores, agrega todas as respostas, processa cada uma pelo
fluxo do Step 2, acumula contadores, devolve o resumo. Cada canal é isolado
em `try/except` — falha de 1 canal não impede os outros 2 (ver Review
Focus sobre IMAP com credencial errada).

- [ ] **Step 4: Rodar manualmente ponta a ponta**

Comando: `python3 scripts/respostas_funil.py --desde <timestamp recente>
--dry-run` (adicionar flag dry-run que classifica e loga mas não faz PATCH
nem dispara mensagem — útil pra validar sem efeito colateral).
Esperado: roda sem exceção, imprime o resumo, e se houver resposta real
pendente de processar (ex: confirmar manualmente se sobrou alguma das
respostas já confirmadas nesta sessão), mostra a classificação feita.

- [ ] **Step 5: Rodar sem `--dry-run` uma vez, com confirmação explícita do Diego antes**

Antes deste passo, mostrar ao Diego exatamente qual(is) resposta(s) serão
processadas e qual ação cada uma vai tomar (igual à regra de preview do
WhatsApp já em vigor no projeto) — esta é a primeira execução real que pode
substituir um contato do CRM e disparar mensagem automática; pedir
aprovação explícita desta vez, mesmo a automação sendo 100% automática
daqui em diante.

- [ ] **Step 6: Commit**

```bash
git add scripts/respostas_funil.py
git commit -m "feat: orquestrador do funil de leitura e classificação de respostas"
```

---

## Task 7: Integração no fluxo de "Iniciar contato"

**Files:**
- Modify: `scripts/fila_contato.py:369-453` (`_executar_fila_worker`)
- Modify: `scripts/dash.py` (painel de contato, para refletir a nova etapa "funil" no `.fila-contato-execucao.json`)

**Interfaces:**
- Consumes: `respostas_funil.processar_todos(desde_ts: float) -> dict` (Task 6)

- [ ] **Step 1: Adicionar a chamada do funil ao final do worker**

Em `_executar_fila_worker`, depois do loop `for canal in canais` (ou seja,
depois de email/instagram/whatsapp terem rodado), adicionar uma chamada a
`respostas_funil.processar_todos(desde_ts=<início desta rodada ou última
execução>)`, protegida por `try/except` (nunca derruba o resto do fluxo se
o funil falhar) e registrando no mesmo `escrever_estado` usado pelos
outros 3 canais (reaproveitar `fila_contato.escrever_estado_exec` se já
existir essa convenção, ou seguir o padrão de
`email_direct_sender.escrever_estado_exec` com `canal="funil"`).

- [ ] **Step 2: Rodar manualmente via "Iniciar contato" no dashboard**

Clicar "Iniciar contato" com pelo menos 1 canal marcado, observar que a
etapa do funil roda depois dos envios e aparece no painel de detalhe (ver
bloco `contato-exec-live` já implementado nesta sessão).

- [ ] **Step 3: Commit**

```bash
git add scripts/fila_contato.py scripts/dash.py
git commit -m "feat: integra leitura de respostas do funil ao Iniciar contato"
```

---

## Self-Review Notes

- **Spec coverage:** leitura dos 3 canais (Tasks 1-3), classificação LLM
  (Task 4), histórico duplo Twenty+arquivo local (Task 5 + PATCH em Task 6),
  substituição de contato preservando histórico (Task 6 Step 2), disparo
  automático pro novo contato (Task 6 Step 2), integração ao "Iniciar
  contato" (Task 7). `GANHO`/`PERDIDO` deliberadamente fora do escopo
  automatizado (spec Non-goals), refletido na tabela de mapeamento da
  Task 6 Step 2.
- **Verificação manual em vez de testes automatizados**: decisão
  deliberada — o projeto inteiro (email/ig/whatsapp senders) já segue esse
  padrão, sem suite de testes; cada task tem um passo de execução real
  contra serviços reais (CRM, IMAP, 9router, WhatsApp) em vez de mocks.
- **Review Focus**: os 5 casos (resposta ambígua, contato inválido,
  remetente desconhecido, IMAP com erro, reprocessamento) estão cobertos —
  os 3 primeiros na Task 4 Step 3 e Task 6 Step 1 (filtro por conhecidos);
  o 4º na Task 6 Step 3 (try/except por canal); o 5º na Task 5
  (`ja_processado`) e usado na Task 6 Step 2.
