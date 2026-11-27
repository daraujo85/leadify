# Leadify

Dashboard de prospecção B2B para escolas, com funil de vendas automatizado
ponta a ponta: mineração de leads, validação, contato multicanal
(e-mail/Instagram/WhatsApp) e leitura automática de respostas com
classificação via LLM.

Feito pela [DevSync](https://garagemdocodigo.com.br) / Garagem do Código
para prospectar escolas parceiras da trilha de Robótica, Front-End e IA.

## O que o sistema faz

1. **Minera** escolas de uma cidade (busca web + Google Maps), extraindo
   nome, Instagram, WhatsApp e e-mail quando disponíveis.
2. **Valida** cada lead (é mesmo uma escola de verdade? é o perfil certo?)
   via uma cascata de heurísticas + modelo local + LLM, abrindo o perfil
   real no Chrome do usuário quando necessário.
3. **Contata** automaticamente por e-mail, Instagram DM e WhatsApp — cada
   canal com teto diário próprio, respeitando horário comercial, nunca
   reenviando pra quem já foi contatado, pulando quem falhar e seguindo
   pro próximo lead sem travar.
4. **Lê as respostas** nos 3 canais, classifica a intenção via LLM
   (indicou outro contato? pediu reunião? recusou? só demonstrou
   interesse?), avança o lead no funil de vendas e — quando a escola
   indica um novo responsável — substitui o contato ativo e dispara uma
   mensagem de apresentação automaticamente para ele.
5. **Dashboard web** (Python puro, sem framework) mostra densidade de
   leads por cidade num mapa, progresso da validação, execução ao vivo dos
   envios e o estágio de cada lead no funil.

## Arquitetura

- **Python stdlib puro** — sem frameworks. Servidor HTTP via
  `http.server`, front-end (HTML/CSS/JS) embutido como strings em
  `scripts/dash.py`.
- **CRM**: [Twenty CRM](https://twenty.com) via API REST
  (`scripts/sync_schools_crm.py`).
- **Browser automation**: Chrome real do usuário via CDP
  ([browser-harness](https://github.com/browser-use/browser-harness)) —
  usado só onde não há API oficial (validação de perfil e DM do
  Instagram).
- **WhatsApp**: gateway próprio ([WPPConnect](https://wppconnect.io)-like)
  para envio e leitura de mensagens.
- **E-mail**: SMTP para envio, IMAP para leitura de respostas.
- **Classificação de intenção**: LLM via gateway local OpenAI-compatible,
  prompt estruturado com saída em JSON.

### Módulos principais

| Arquivo | Responsabilidade |
|---|---|
| `scripts/dash.py` | Servidor + dashboard web |
| `scripts/miner_escolas.py` / `miner_escolas_maps.py` | Mineração de leads |
| `scripts/valida_perfil_ig.py` | Validação de perfil (cascata heurística/IA) |
| `scripts/orquestra_validacao.py` / `buscar_e_validar.py` | Orquestração da validação em lote |
| `scripts/fila_contato.py` | Orquestrador serial dos 3 canais de contato |
| `scripts/email_direct_sender.py` / `ig_direct_sender.py` / `whatsapp_direct_sender.py` | Motores de envio por canal |
| `scripts/leitor_whatsapp_respostas.py` / `leitor_instagram_respostas.py` / `leitor_email_respostas.py` | Leitores de resposta por canal |
| `scripts/classificador_resposta.py` | Classificação de intenção via LLM |
| `scripts/funil_interacoes.py` | Histórico estruturado de interações |
| `scripts/respostas_funil.py` | Orquestrador do funil (lê, classifica, avança, dispara) |
| `scripts/sync_schools_crm.py` | Cliente do Twenty CRM |

## Funil de vendas

```
APROVADO → CONTATO_FEITO → RESPONDEU → EM_CONVERSA → CONTATO_INDICADO
                                              ↓
                                     REUNIAO_SOLICITADA → GANHO
```

Quando uma resposta indica um novo responsável (ex: "encaminhei pro
coordenador, o e-mail dele é..."), o sistema substitui o contato ativo do
lead e dispara automaticamente uma mensagem de apresentação para o novo
contato — preservando o anterior em histórico
(`.funil-interacoes.json`, fora do controle de versão).

## Rodando localmente

Requer Python 3.9+ (stdlib apenas), credenciais em
`~/.claude/secrets/` (não incluídas neste repositório) e variáveis de
ambiente apontando para a infraestrutura real (também não incluídas —
hostnames/IDs internos foram deliberadamente removidos do código):

Arquivos de secrets esperados:
- `~/.claude/secrets/twenty-crm.env` — `TWENTY_URL`, `TWENTY_API_KEY`,
  `TWENTY_PROJECT_ID`, `TWENTY_PROJECT_NAME`
- `~/.claude/secrets/devsync-mail.env` — `SMTP_*` / `IMAP_*`

Variáveis de ambiente esperadas:
- `WPP_BASE_URL`, `WPP_COMPANY_SLUG` — gateway de WhatsApp (WPPConnect-like)
- `SEARX_URL` — instância do SearXNG usada na mineração
- `ANTHROPIC_AUTH_TOKEN` — gateway de LLM (classificador de respostas)

```bash
export WPP_BASE_URL=https://seu-gateway-wpp.exemplo/instancia
export WPP_COMPANY_SLUG=instancia
export SEARX_URL=https://seu-searxng.exemplo/search
python3 scripts/dash.py
```

O dashboard sobe em `http://localhost:8099` (porta configurável).

## Estado e privacidade

Todo o estado em runtime — leads minerados, histórico de contato,
respostas recebidas, progresso de validação — vive em arquivos JSON na
raiz do projeto, listados no `.gitignore` e nunca versionados: contêm
dados pessoais reais (telefones, e-mails, conversas) de terceiros.

## Licença

Uso interno / privado. Código aberto para referência; sem garantias de
suporte.
