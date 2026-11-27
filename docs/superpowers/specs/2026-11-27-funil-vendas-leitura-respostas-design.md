# Design: Funil de Vendas + Leitura Automática de Respostas

## Intenção e por quê

Hoje o Leadify só sabe "contato feito" ou "não contatado" — não existe nenhuma
leitura do que o lead responde. Na prática, muita interação valiosa está se
perdendo: quando uma escola responde "vou encaminhar pro setor responsável" ou
indica um novo contato (nome, cargo, e-mail/telefone), isso fica só na conversa
(WhatsApp/Instagram/e-mail), nunca entra no CRM, e ninguém sabe que aquele lead
avançou de estágio.

Objetivo: concretizar vendas. Cada interação precisa avançar o lead pelo funil
até reunião → venda, e nenhuma indicação de novo contato pode ficar perdida.

## Goals

- Ler respostas recebidas nos 3 canais (WhatsApp, Instagram, E-mail) de leads
  já contatados.
- Classificar automaticamente a intenção da resposta via LLM (9router).
- Quando a resposta indicar um novo contato (nome/cargo/e-mail/telefone),
  **substituir** o contato ativo do lead no CRM pelo novo, preservando o
  anterior em histórico.
- Avançar o status/etapa do funil automaticamente (ver "Etapas do funil"
  abaixo), tanto no Twenty CRM (`statusProspeccao` + observações legíveis)
  quanto num arquivo estruturado local (`.funil-interacoes.json`) para
  consulta programática pelo dashboard.
- Disparar contato para o novo responsável indicado, automaticamente, sem
  esperar aprovação humana (mesma política já adotada para o restante do
  fluxo de contato) — ainda respeitando o teto diário de cada canal.
- Isso roda junto do mesmo "play" de Iniciar Contato que já existe: um clique
  dispara leads novos E verifica resposta de quem já foi contatado.

## Non-goals

- Não é um CRM de vendas completo (sem relatórios de funil, metas, dashboards
  de conversão) — só o necessário para não perder o fio da prospecção.
- Não cobre leitura de resposta em canais fora de WhatsApp/Instagram/E-mail.
- Não inclui agendamento de reunião automatizado (calendário) — só o registro
  de que uma reunião foi pedida/agendada.

## Anti-goals (o que seria falha mesmo funcionando tecnicamente)

- Disparar mensagem para um contato errado por causa de uma classificação
  ruim do LLM (ex: interpretar um nome citado de passagem como "novo
  responsável"). Mitigado com prompt estruturado + validação de formato
  (e-mail/telefone reconhecíveis), mas o risco nunca é zero — aceito pelo
  Diego como parte da decisão de automatizar 100%.
- Perder o histórico de um contato substituído (sempre preservado).
- Travar o fluxo de contato normal por causa de uma falha na leitura de
  resposta (a leitura é best-effort, nunca impede o disparo de mensagens
  novas se falhar).

## Constraints

- E-mail hoje só manda (SMTP via `devsync-mail.env`) — não há leitura de caixa
  de entrada configurada. Precisa de IMAP novo.
- Instagram não tem API de leitura de DM oficial disponível no plano gratuito
  — leitura só via browser-harness vasculhando a conversa na tela (mesma
  fragilidade de Chrome/perfil já enfrentada no envio).
- WhatsApp já tem infra de leitura pronta (`wpp.sh since`/`messages`).
- Classificação por LLM via 9router, combo barato (`claude-coder`), custo
  irrisório dado o volume baixo de respostas.
- O CRM (Twenty) mantém só 1 campo de e-mail/whatsapp/instagram por empresa —
  não há campos nativos para múltiplos contatos/histórico. A solução usa o
  arquivo local `.funil-interacoes.json` para o detalhe estruturado, e o
  campo de observações do Twenty para o resumo legível (ambos, por decisão
  do Diego).

## Approaches (classificação de resposta)

Consideradas três:

1. **Regex/palavras-chave** — rápido e sem custo, mas frágil para extrair
   nome+contato de frases em linguagem natural livre (ex: o caso real do
   Colégio Exemplo Modelo, onde a indicação veio embutida em um parágrafo).
   Rejeitada: o caso mais importante é justamente o que regex erra mais.
2. **LLM puro** (escolhida) — manda o texto da resposta para um modelo via
   9router com prompt estruturado, pedindo JSON:
   `{intencao, novo_contato: {nome, cargo, email, whatsapp} | null,
   pedido_reuniao: bool, resumo: string}`. Entende variação de linguagem,
   extrai dados estruturados de texto corrido. Custo pequeno dado o volume.
3. **Híbrido regex+LLM** — regex resolve os óbvios, LLM só quando a regra
   falha. Rejeitada por complexidade extra sem ganho relevante de custo no
   volume esperado (poucas respostas por dia).

Decisão do Diego: **Approach 2 (LLM puro)**, classificação e disparo 100%
automáticos, sem aprovação humana no meio.

## Etapas do funil (statusProspeccao no Twenty + espelhado no arquivo local)

Construídas a partir da descrição do Diego ("prospecção → captação →
interação → novo contato → avançar → reunião → venda"):

| Status | Significado |
|---|---|
| `APROVADO` | Validado pela IA, pronto para primeiro contato (já existe) |
| `CONTATO_FEITO` | Mensagem inicial enviada (já existe) |
| `RESPONDEU` | Lead respondeu, ainda sem classificação específica (já existe no CRM, sem automação até agora) |
| `CONTATO_INDICADO` | Resposta indicou um novo responsável — contato do CRM já foi substituído, nova mensagem automática disparada para ele |
| `EM_CONVERSA` | Trocando mensagens com o contato atual, sem indicação de novo nem pedido de reunião ainda |
| `REUNIAO_SOLICITADA` | O lead pediu uma reunião/call — fica sinalizado para o Diego agir (marcar a reunião é manual, fora de escopo) |
| `GANHO` | Venda fechada (marcação manual, fora de escopo desta automação) |
| `PERDIDO` | Lead recusou ou parou de responder após N tentativas (critério de "parado" a definir na implementação) |
| `DESCARTADO` | Já existe — lead fora do perfil, nunca deveria ter entrado |
| `REVISAR` | Já existe — IA incerta na validação inicial |

`GANHO`/`PERDIDO` ficam fora do escopo de automação desta v1 (são decisões de
negócio do Diego), mas o schema já reserva o valor para uso manual futuro.

## O que fica decidido (pelo Diego, nesta conversa)

- Classificação 100% automática, sem aprovação intermediária.
- Disparo automático para o novo contato indicado, sem aprovação.
- Histórico guardado nos dois lugares: observações do Twenty (texto legível,
  no padrão já usado manualmente) **e** arquivo local estruturado.
- Escopo da v1: todos os 3 canais (WhatsApp, Instagram, E-mail) — inclui
  configurar IMAP para e-mail, que hoje não existe.
- Novo contato indicado substitui o contato ativo do CRM; o anterior vira
  histórico, nunca é descartado.
- A leitura de resposta roda integrada ao mesmo "Iniciar contato" que já
  existe (não é uma tela/botão separado).

## O que fica para o builder decidir

- Detalhe exato do prompt de classificação do LLM (campos do JSON, poucos
  exemplos de few-shot a partir dos casos reais já vistos no CRM).
- Qual critério marca um lead como "parado" o suficiente para `PERDIDO`
  automaticamente (ex: N dias sem resposta após N tentativas) — proposta:
  não automatizar `PERDIDO` nesta v1, deixar manual, e só automatizar os
  demais estados de avanço.
- Esquema exato do `.funil-interacoes.json` (uma entrada por interação, por
  lead, com canal/timestamp/texto bruto/classificação/ação tomada).
- Setup de IMAP: qual provedor/config usar para `devsync-mail.env` já ter
  (ou precisar de) acesso de leitura, e qual mecanismo de polling.
- Mecanismo de leitura de Instagram DM (reuso do fluxo de browser-harness já
  usado para envio, navegando até a conversa e extraindo o texto).
