# Agente BANT no funil de respostas — design

## Intenção e por quê

Hoje `classificador_resposta.py` classifica 1 resposta de lead e para: decide
intenção (indicou contato / interesse / recusou / pediu reunião / outro),
avança status no CRM, e — só se veio contato novo — dispara 1 mensagem fixa
de apresentação. Não há continuidade: se a escola responde de novo, o
sistema classifica de novo do zero, sem lembrar o que já foi dito, sem
qualificar quem decide, sem conduzir pra reunião.

O pedido: um agente que atue como representante da Garagem do Código,
conduzindo a conversa — tirando dúvida, qualificando (BANT: Budget, Authority,
Need, Timeline), buscando chegar em quem tem autoridade de decisão — até
avançar o lead no funil (idealmente até REUNIAO_SOLICITADA/GANHO). Autônomo:
não depende de uma sessão de Claude Code aberta (mesma decisão já tomada em
2026-11-26 pro restante do pipeline).

**Achado na auditoria dos dados reais (2026-12-01):** das 200 escolas no
CRM, só 2 geraram qualquer resposta registrada em `.funil-interacoes.json`
— e as duas são **bot de atendimento automático**, não humano (menu
numerado "1-Matrículas 2-Vagas 3-Outros"; "fale com nossa central,
clicando no link https://api.whatsapp.com/send?phone=..."). O
classificador atual não distingue isso de resposta humana: um desses
casos foi classificado `indicou_contato` e o sistema **já disparou**
mensagem de apresentação pro número da central de matrícula (não um
decisor, um canal de triagem genérico) — falso-positivo real, já
aconteceu em produção. Hoje não há nenhum caso onde um humano respondeu
e o funil avançou organicamente; a barreira real ainda não superada é
passar do gatekeeper automático, não qualificar quem já está no chat.
Isso muda o design: BANT só faz sentido depois de confirmar que do outro
lado tem gente, não bot — ver Estágio 0 no Fluxo.

## Goals

- Detecta bot/triagem automática (menu numerado, central de atendimento,
  link genérico de WhatsApp) ANTES de engajar BANT — não trata resposta
  de bot como humano decidindo nada.
- Agente mantém contexto entre turnos por lead (não reclassifica do zero).
- Qualifica BANT ao longo da conversa, registra o que já sabe por lead.
- Busca ativamente identificar quem tem autoridade de decisão (coordenação
  pedagógica, direção) quando quem respondeu não é essa pessoa.
- Só fala fatos do serviço que estão no KB travado — nunca inventa
  preço/prazo/condição fora do que está definido.
- Escalonamento para humano (Diego) quando a conversa sai da zona segura.
- Roda dentro da infraestrutura reativa já existente — sem daemon novo.

## Non-goals

- Não substitui a aprovação humana no 1º contato (copy de abertura por
  canal continua como está — isso é outro fluxo, já funcional).
- Não decide `recusou` → `PERDIDO` sozinho (regra já existente, mantida).
- Não inicia conversa proativamente (ex: "lead sumiu, vou cutucar sozinho")
  — só responde quando o lead responde. Iniciativa proativa é feature
  futura, fora de escopo aqui.
- Não negocia preço/desconto/condição contratual — isso é sempre escalado.
- Não tenta "convencer" ou insistir com um bot de triagem automática
  (menu numerado, central de atendimento genérica) — detecta e escala
  pra decisão humana (tentar outro canal? aguardar? pedir ao Diego achar
  contato direto?) em vez de gastar turnos de LLM conversando com máquina.

## Anti-goals

- Nunca prometer algo que o KB de serviço não cobre.
- Nunca deixar uma reclamação/sentimento negativo sem chegar no Diego.
- Nunca mandar mensagem fora do teto diário/horário comercial já aplicado
  pelos `*_direct_sender.py` — o agente gera o texto, mas o envio real
  continua passando pelas mesmas travas de canal (teto, horário, dedupe).

## Constraints

- Python stdlib + urllib (mesma filosofia do resto do repo — "Determinístico:
  sem LLM" nos módulos que não precisam, mas aqui o LLM é o ponto central).
- Estado por lead já existe em `.funil-interacoes.json`
  (`funil_interacoes.py`) — reusar, não duplicar histórico.
- Geração de texto via 9router (`localhost:20128`), combo `claude-coder`.
- Nunca lançar exceção pro chamador — mesmo padrão de
  `classificar_resposta()` (falha vira dict de erro, cascata segue).
- Escalonamento via `wpp.sh send` pro WhatsApp pessoal do Diego — mas
  esse envio TAMBÉM passa pela regra global de preview+aprovação? Não:
  aqui é notificação PARA o Diego, não mensagem de prospecção pra
  terceiro — a regra de preview existe pra proteger contra enviar coisa
  errada pra lead/contato externo. Mandar um alerta pro próprio operador
  não precisa desse gate (mesmo padrão que o Pratinha já usa pra avisos).

## Approaches consideradas

**A — Agente-por-turno dentro do pipeline reativo (escolhida).** Nova
função substitui `classificar_resposta()` na chamada de
`respostas_funil.py::_processar_uma_resposta`. Recebe o texto + histórico
do lead (`.funil-interacoes.json`) + KB de serviço. Devolve decisão
estruturada (ver Fluxo). Reusa 100% da infra de leitura/disparo/CRM já
existente.

**B — Daemon de conversa dedicado**, que possui as threads abertas e pode
iniciar follow-up proativo. Mais "representante ativo" na forma mais
literal, mas introduz processo novo pra gerenciar e abre a porta pra
mensagem não-solicitada (mais perto de spam) — rejeitada por aumentar
superfície de risco sem necessidade clara agora.

**C — Skill/subagente do Claude Code**, invocado manualmente por lead.
Rejeitada: contraria decisão já tomada de que o fluxo roda sem sessão de
Claude Code aberta (`whatsapp_direct_sender.py`, comentário de
2026-11-26).

Diego escolheu A; a trava de iniciativa proativa (non-goal) pode virar
approach B no futuro se o resultado de A for bom.

## O que foi decidido (por Diego, na conversa)

- **Trigger:** reativo — o agente só processa quando chega resposta nova
  (via `respostas_funil.py`, mesmo ciclo de hoje). Sem processo contínuo
  novo.
- **Modelo:** `claude-coder` (9router), mesmo combo do classificador atual.
- **Escalonamento:** WhatsApp pessoal do Diego via `wpp.sh send`, com
  contexto do lead + resposta sugerida; Diego aprova/edita/rejeita 1 vez,
  o agente segue a conversa sozinho depois disso.
- **KB de serviço:** arquivo novo dedicado (`scripts/kb_servico.json`),
  fonte única de fatos do produto — os `COPY_TEMPLATE` atuais em
  `email_direct_sender.py`/`ig_direct_sender.py`/`whatsapp_direct_sender.py`
  passam a formatar a partir dele também (elimina duplicação de 3 cópias
  do mesmo texto).
- **Trava de promessa:** dupla — prompt restritivo ("responda só com base
  no CONTEXTO DE SERVIÇO; fora disso, não responda, sinalize
  escalonamento") + checagem determinística pós-LLM no código (regex de
  R$/%/menção a desconto/contrato na resposta gerada → bloqueia envio e
  força escalonamento, independente do que o prompt conseguiu ou não
  conter).
- **Unblock de escalonamento:** reaproveita `leitor_whatsapp_respostas.py`.
  O Diego responde no mesmo WhatsApp que já lê respostas de lead; o
  sistema reconhece pelo número do Diego (não de escola) e trata como
  aprovação/edição da escala pendente daquele lead.
- **Cota:** budget diário separado do `MAX_DAILY_SENDS` de prospecção
  fria — lead já engajado em conversa não compete pela mesma cota que
  contato frio novo.
- **Troca de contato em conversa:** quando o lead indica novo contato
  dentro de uma conversa já conduzida pelo agente, o disparo automático
  de apresentação (`_disparar_para_novo_contato`, hoje automático) passa
  a esperar aprovação do Diego — evita duplicar disparo (agente +
  template antigo ao mesmo tempo).
- **Rollout:** shadow primeiro. Por um período (N dias, a definir pelo
  implementador/Diego), TODA resposta do agente escala pra aprovação
  manual, mesmo sem bater gatilho de risco — valida qualidade de
  conversa antes de confiar nas travas determinísticas sozinhas. Só
  depois desse período o fluxo passa a só escalar pelos gatilhos de
  risco normais.
- **Shadow mode = NOTHING sai pro lead, e o Diego vê antes**
  (decisão do Diego, 2026-12-02, na íntegra: "shadow mode pode ser,
  mas deixa eu ver as respostas primeiro"). Concretizando:
  - No shadow mode, a resposta sugerida pelo agente **não é enviada**
    à escola e **não** dispara a mensagem de apresentação pro novo
    contato indicado. Ela fica registrada como "aguardando aprovação".
  - O Diego **precisa ver** a resposta sugerida (texto integral, lead,
    motivo do escalonamento, estado BANT) antes de aprovar — nada
    acontece por baixo dos panos.
  - A aprovação é explícita e por item: nada de "aprovar tudo em
    lote". Enquanto não houver aprovação, o lead fica pausado.
  - Só depois do período de shadow (e com o Diego satisfeito com a
    qualidade) é que o envio automático pode passar a valer.

## Fluxo

```
resposta chega (WhatsApp/Instagram/E-mail)
        │
        ▼
respostas_funil.py::_processar_uma_resposta
        │
        ▼
agente_bant.py::processar_turno(company_id, texto, canal)
        │
        ├─ ESTÁGIO 0 — detector de gatekeeper automático (determinístico,
        │  sem LLM, roda ANTES de qualquer coisa): heurística de padrões
        │  que indicam bot/triagem, não humano —
        │    · menu numerado ("1 - ...", "2 - ...", "digite o número")
        │    · termos de central/triagem genérica ("central de
        │      atendimento", "central de matrícula", "fale conosco
        │      clicando no link")
        │    · link de WhatsApp genérico (api.whatsapp.com/send?phone=...)
        │      apontando pra número que não é o já cadastrado como
        │      whatsappContato do lead
        │    · resposta idêntica/quase-idêntica a uma already vista do
        │      mesmo lead nas últimas N horas (mesmo texto = provável
        │      autoresponder)
        │  se bater: NÃO chama o LLM/BANT. Registra interação como
        │  "bot_detectado", não avança status, não dispara nada — e
        │  acumula contagem; se for a 2ª+ vez do mesmo lead batendo bot,
        │  escala pro Diego decidir manualmente (tentar outro canal?
        │  aguardar atendimento humano? descartar?).
        │
        ├─ carrega histórico do lead (funil_interacoes.contato_atual +
        │  interações anteriores) — contexto de conversa, não reclassifica
        │  do zero
        │
        ├─ monta prompt: KB de serviço (kb_servico.json) + histórico +
        │  estado BANT atual do lead + texto novo
        │
        ├─ chama 9router (claude-coder) → devolve JSON estruturado:
        │  {
        │    "resposta_sugerida": str | null,
        │    "bant": {"budget": ..., "authority": ..., "need": ...,
        │             "timeline": ...},  # cada campo: valor conhecido ou null
        │    "contato_autoridade": {...} | null,  # se identificou quem decide
        │    "intencao": mesmo enum de hoje (compat com _MAPA_STATUS_POR_INTENCAO),
        │    "escalar": {"motivo": str} | null
        │  }
        │
        ├─ GUARDA DETERMINÍSTICA (código, não prompt):
        │   - regex de R$/%/desconto/contrato/prazo-fora-do-piloto na
        │     resposta_sugerida → força escalar=True mesmo se o LLM não
        │     sinalizou
        │   - sentimento negativo (heurística simples ou reaproveita
        │     classificação de intenção "recusou" com tom agressivo)
        │     → escalar
        │   - N turnos sem avanço de BANT (travado) → escalar
        │   - indicação de novo contato → já é sensível hoje, mantém
        │     fluxo de troca de contato existente + escalar pra confirmar
        │
        ├─ se escalar (ou em shadow, incondicional): manda contexto +
        │  resposta sugerida pro WhatsApp do Diego (wpp.sh send), marca
        │  lead como "aguardando aprovação" no histórico, NÃO envia nada
        │  pro lead/novo contato ainda
        │
        └─ se não escalar: segue fluxo de envio normal (mesmo sender por
           canal que já existe, budget diário PRÓPRIO do agente — não
           compete com MAX_DAILY_SENDS de prospecção fria), registra
           turno em .funil-interacoes.json (reusa registrar_interacao,
           com campo novo "bant" na entrada)


Unblock (resposta do Diego desbloqueia o lead pausado):

leitor_whatsapp_respostas.py já lê mensagens recebidas na instância
devsync. Passa a reconhecer mensagens vindas do número do Diego (não de
escola) como resposta a uma escala pendente — por matching no lead mais
recente marcado "aguardando aprovação", ou por algum identificador curto
na mensagem (a definir pelo implementador). Aprovação libera o envio da
resposta_sugerida (ou da versão editada pelo Diego); se a escala envolvia
um disparo pro novo contato indicado, a aprovação libera esse disparo
também.
```

## O que fica a cargo de quem implementar

- Schema exato do JSON de prompt/resposta do LLM (nomes de campo, exemplos
  few-shot) — seguir o padrão já usado em `classificador_resposta.py`
  (prompt de sistema com exemplos reais, `_extrair_json` tolerante a
  ```json fences).
- Heurística exata de "sentimento negativo" (pode começar simples: lista
  de palavras-gatilho + a intenção "recusou" já existente).
- Quantos turnos sem avanço de BANT definem "travado" (sugestão: 3).
- Quantos dias dura o período de shadow antes de passar a escalar só por
  gatilho de risco.
- Mecanismo exato de matching da resposta do Diego no WhatsApp pra escala
  pendente certa (lead mais recente vs. identificador na mensagem).
- Valor do budget diário separado do agente conversacional (quantas
  respostas/dia por lead, ou teto agregado).
- Formato exato do `kb_servico.json` (campos: o que é grátis, duração do
  piloto, o que o EstudaJunto cobre, lista explícita do que NUNCA
  prometer) e como `_direct_sender.py` passam a consumi-lo em vez do
  `COPY_TEMPLATE` hardcoded.
- Onde registrar estado BANT por lead — extensão do schema de
  `.funil-interacoes.json` (campo `bant` por entrada, ou um resumo
  consolidado por lead) é decisão de implementação.
- Mensagem exata de escalonamento pro WhatsApp do Diego (formato,
  quanto contexto incluir).
- Regex/heurística exata do detector de gatekeeper automático (Estágio
  0) — lista de padrões sugerida no Fluxo é ponto de partida, não
  exaustiva; refinar com mais exemplos reais conforme aparecerem.
- Quantas vezes "bot_detectado" seguido no mesmo lead dispara
  escalonamento (sugestão: 2ª ocorrência).
