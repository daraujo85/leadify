# Design: WhatsApp — fixos ignorados + conta Instagram configurável

Data: 2026-12-21
Status: aguardando aprovação

## Intenção e por quê

1. **WhatsApp não envia** — sessão WPP `devsync` está saudável (`inChat`, cliente
   inicializado). Os 4 leads pendentes (`APROVADO`) só têm número **fixo BR**
   (12 dígitos, sem 9º): `+552225228089`, `+552422429418`, `+552225228922`,
   `+552126326936`. O sender bloqueia fixo em `_enviar_whatsapp_real` e o painel
   mostra só "canal com erro — nenhum envio confirmado", sem explicar. Os leads
   continuam na fila e são retentados todo dia sem chance de sucesso.
2. **Instagram manda pela conta errada sem avisar** — a conta é hardcoded
   (`devsyncoficial`) em `ig_direct_sender.py:436` e `monitor_replies.py:45`.
   Ninguém verifica qual conta está logada no Chrome; se alguém trocar de conta,
   os DMs saem pelo perfil errado.

## Goals

- Lead com número fixo BR deixa de ser retentado: registrado no estado local do
  WhatsApp como "sem WhatsApp" (não altera `statusProspeccao` no CRM — segue
  elegível para IG/e-mail).
- Painel de Iniciar contato mostra quantos fixos foram ignorados e não marca o
  canal como "erro" quando só havia fixos.
- Conta Instagram esperada é configurável no painel (persistida em
  `.leadify-config.json`, gitignored) e verificada antes de qualquer envio IG.
- Mismatch/deslogado bloqueia envio IG e aparece em voz alta no painel (mesmo
  padrão do aviso de sessão WhatsApp).
- Corrige a divergência de elegibilidade: `ainda_elegivel()` dos 3 senders passa
  a usar `status_elegivel(status, canal)` (hoje rejeita `CONTATO_INDICADO` e
  `DM_INDISPONIVEL`, que a query de pendentes traz como elegíveis).

## Non-goals

- Não busca/enriquece celular real dos 4 leads agora (dados à parte).
- Não mexe no WhatsApp além de fixos/elegibilidade.
- Não cria sistema geral de configurações — só `instagram_conta`.

## Anti-goals

- Nunca marcar fixo como `CONTATO_FEITO` nem DESCARTADO no CRM.
- Nunca enviar DM IG enquanto a conta logada não for a configurada.
- Não quebrar o estado existente `.whatsapp-send-state.json` (campos novos
  com `.get`/default).

## Abordagens

**WhatsApp** — (1) Código + estado *(escolhida)*: fixo detectado vira entrada em
`sem_whatsapp` no estado do sender, sai da fila; painel ganha contador
"fixos ignorados". (2) Corrigir dados no CRM antes de enviar — mais lento,
não resolve a fila. (3) Ambos — descartado por ora (usuário escolheu 1).

**Instagram** — (1) Config + UI no painel *(escolhida)*: `.leadify-config.json`
+ campo no painel + rota `/api/config`; checagem via browser-harness. (2) Env
var em `leadify.env` — sem UI, descartada.

## Design

### WhatsApp

- `whatsapp_direct_sender.py`:
  - `sem_whatsapp` em STATE_FILE: `{cid: {"numero": ..., "em": ...}}`.
  - `get_pending_schools` pula cid em `sem_whatsapp`.
  - No loop: se número é fixo BR (55 + 12 dígitos), registra em `sem_whatsapp`,
    loga "ignorado (fixo BR, sem WhatsApp)", não conta como tentativa/envio.
  - `main()`: se `envios_tentados == 0` e só houve fixos → `EXIT_OK`,
    `fase="concluido"`, `erro=None`; estado exec inclui `fixos_ignorados: N`.
  - `ainda_elegivel()` → usa `status_elegivel(status, "whatsapp")`.
- `ig_direct_sender.py` / `email_direct_sender.py`: `ainda_elegivel()` →
  `status_elegivel(status, canal)`.
- `dash.py` `status_contato()`: expõe `whatsapp_sem_numero` (contagem de
  `sem_whatsapp` do dia/estado + fixos ainda pendentes); painel mostra no box
  WhatsApp e no aviso de canais: "N fixo(s) sem WhatsApp ignorado(s) — 0
  celulares pendentes" em vez de erro genérico.
- `contar_pendentes()` (fila_contato): não conta na pendência WhatsApp os cids
  do `sem_whatsapp` nem fixos BR.

### Instagram — conta configurável

- `scripts/config_leadify.py` (novo, pequeno): `carregar()`, `conta_instagram()`,
  `salvar(**campos)` em `.leadify-config.json` (raiz; adicionar ao `.gitignore`).
  Default: `devsyncoficial`.
- `verificar_conta_instagram()` (browser-harness): abre
  `https://www.instagram.com/<conta>/` em aba nova, fecha; classifica:
  - "Editar perfil"/"Edit profile" → `ok` (conta certa logada)
  - tela de login → `deslogado`
  - senão → `outra_conta`
  (validado no Chrome real: perfil próprio mostra "Editar perfil"; deslogado mostra login.)
- `ig_direct_sender.main()`: antes de enviar, verifica conta; se não ok →
  `EXIT_FALHA`, escreve exec state com motivo (mesmo padrão do WPP), painel
  mostra aviso.
- `respostas_funil.py`: antes do disparo IG, mesma verificação.
- `monitor_replies.py`: `CONTA_PROPRIA` lê de `config_leadify.conta_instagram()`.
  `ig_direct_sender.py:436` usa a config no print.
- `dash.py`:
  - GET `/api/dados` → `contato.instagram_conta`:
    `{esperada, ok, status, dica}` (cache 60s, como `_status_whatsapp`).
  - POST `/api/config` `{instagram_conta}` → valida/salva; auth já exigida.
  - Painel: campo "Conta Instagram esperada" + botão salvar dentro do card
    Iniciar contato; chip de status; aviso vermelho se mismatch/deslogado;
    clique em Iniciar com instagram marcado e conta inválida → alerta e bloqueia
    (igual WPP).

## Testes

`scripts/test_contato.py`:
- fixo BR → registrado em `sem_whatsapp`, não entra mais em pendentes, exit 0.
- `ainda_elegivel` aceita `CONTATO_INDICADO` e `DM_INDISPONIVEL` no WhatsApp.
- `config_leadify`: default, salvar/carregar, campos extra preservados.
- classificação do verificador de conta IG (3 estados) sem browser.
