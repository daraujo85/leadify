# Plano de Implementação: Marketing e Prospecção Ativa de Escolas (Garagem do Código & DevSync)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implementar o ecossistema completo de marketing e prospecção de escolas para a Garagem do Código e DevSync, integrando apresentação comercial atualizada, vídeo HyperFrames institucional, perfil do Instagram reestruturado, worker de mineração no Twenty CRM e automação segura de Directs com CTA para WhatsApp.

**Architecture:** O pipeline opera no modelo híbrido seguro: o Mac local com o Chrome principal autenticado executa tarefas de presença, vídeo e disparos controlados de Direct no Instagram via `browser-harness`; workers remotos (SessionFlow / Colab) mineram e enriquecem contatos de escolas alimentando o Twenty CRM no Hetzner via API/PostgreSQL; rotina de monitoramento detecta respostas no Direct e notifica o WhatsApp do fundador.

**Tech Stack:** HTML/CSS/Puppeteer (Deck), HyperFrames 0.8.147 + GSAP + MiniMax TTS (Vídeo), Python + browser-harness (CDP Instagram), PostgreSQL / REST API (Twenty CRM), SessionFlow MCP (Workers).

**Spec:** `docs/superpowers/specs/2026-11-25-escolas-prospeccao-marketing-design.md`

## Global Constraints

- **Perfil Chrome Principal**: O envio de Directs e navegação no Instagram DEVE usar a sessão existente do Chrome do usuário no Mac (porta CDP ou perfil oficial), garantindo que a conta `@devsync` não sofra reautenticações forçadas ou bloqueios de IP.
- **Cadência de Directs**: Limite máximo de 15 DMs por dia com intervalo aleatório entre 180 e 300 segundos por envio.
- **CTA Oficial**: O link de fechamento e dúvidas é estritamente [`https://wa.me/552120419478`](https://wa.me/552120419478).
- **Twenty CRM**: Todos os leads e oportunidades devem pertencer ao `projetoId = '<TWENTY_PROJECT_ID>'` (`Garagem do Código — Escolas (Harvey)`).
- **Sem Links Externos em Cold DMs**: A primeira mensagem no Instagram indica assistir ao vídeo nativo publicado no perfil da `@devsync` para não acionar filtros de spam do Instagram.

## Review Focus

1. **Tentativa de envio para perfil de escola inexistente ou privado fechado para DMs**: script deve detectar ausência de botão de mensagem e registrar no CRM como `DM_INDISPONIVEL` sem quebrar o loop.
2. **Instagram exibindo popups ou telas de consentimento durante o fluxo**: automação deve tratar e fechar modais residuais antes de buscar o campo de digitação de mensagem.
3. **Limite diário de envio atingido no CRM**: bloqueio automático do lote para evitar disparos extras no mesmo dia civil.
4. **Respostas recebidas no Direct**: detecção sem falsos positivos de mensagens enviadas pelo próprio bot (filtrar autor diferente de devsync).
5. **Renderização de vídeo sem travamentos de fonte/GSAP**: uso exclusivo de assets locais no HyperFrames para evitar falhas de rede no render headless.

---

### Task 1: Atualização do Deck de Apresentação e Geração do PDF

**Files:**
- Modify: `<repo>/deck.html`
- Create: `<repo>/scripts/export_deck_pdf.py`
- Test: `<repo>/Garagem-do-Codigo-para-Escolas.pdf`

**Interfaces:**
- Consumes: Arquivo existente `deck.html` e imagens de thumb no diretório atual.
- Produces: PDF institucional atualizado pronto para envio por e-mail ou WhatsApp.

- [ ] **Step 1: Atualizar o conteúdo do `deck.html`**
  - Slide 1: Subtítulo enfatizando "Tecnologia, Robótica e IA para sua Escola".
  - Slide 3: Adicionar na coluna da Garagem: "Robótica tátil com Arduino para séries iniciais, criação visual de aplicações web e IA aplicada ao produto".
  - Slide 4:
    - Fundamental I: Robótica física (Arduino, LEDs, sensores) e lógica gamificada com o robô Byte (estilo Duolingo).
    - Fundamental II: Front-end visual, criação de páginas e primeiras aplicações web reais.
    - Ensino Médio: IA no código, Git e preparação prática para o mercado de trabalho global (Brasil e exterior).
  - Slide 7: Inserir a condição especial: "1 mês de turma piloto sem custo + 1 mês do tutor inteligente EstudaJunto liberado para toda a instituição".
  - Slide 8: Inserir o WhatsApp oficial de contato com link: `https://wa.me/552120419478`.

- [ ] **Step 2: Criar script de exportação para PDF via Chromium headless**
  Escrever `scripts/export_deck_pdf.py` usando Playwright ou Puppeteer apontando para `deck.html` com dimensões exatas de slide (`1280x720` paisagem) e `printBackground=True`.

- [ ] **Step 3: Executar a geração do PDF**
  Run: `python3 scripts/export_deck_pdf.py`
  Expected: Arquivo `Garagem-do-Codigo-para-Escolas.pdf` gerado com 8 páginas formatadas sem overflow.

- [ ] **Step 4: Verificar integridade do PDF gerado**
  Run: `python3 -c "import pypdf; r=pypdf.PdfReader('Garagem-do-Codigo-para-Escolas.pdf'); print('Paginas:', len(r.pages))"`
  Expected: `Paginas: 8`

- [ ] **Step 5: Commit das alterações**
  Run: `git add deck.html scripts/export_deck_pdf.py Garagem-do-Codigo-para-Escolas.pdf && git commit -m "feat(deck): atualiza proposta institucional e gera PDF com robótica e EstudaJunto"`

---

### Task 2: Roteiro e Geração do Vídeo HyperFrames para Escolas

**Files:**
- Create: `~/Desktop/gc/hyperframes-teste/garagem-escolas/assets/falas.txt`
- Create: `~/Desktop/gc/hyperframes-teste/garagem-escolas/src/template.html`
- Create: `~/Desktop/gc/hyperframes-teste/garagem-escolas/gen.py`
- Test: `~/Desktop/gc/hyperframes-teste/garagem-escolas/out/garagem-escolas-9x16.mp4`

**Interfaces:**
- Consumes: TTS MiniMax (`speech-2.8-turbo`, conta `lenilson-hawtor` do 9router), CLI `hyperframes@0.8.147`.
- Produces: Vídeo MP4 vertical 9:16 (1080x1920) e horizontal 16:9 (1920x1080) narrado com motion graphics.

- [ ] **Step 1: Inicializar projeto HyperFrames**
  ```bash
  cd ~/Desktop/gc/hyperframes-teste && \
  HYPERFRAMES_SKIP_SKILLS=1 npx -y hyperframes@0.8.147 init garagem-escolas --example=blank --non-interactive && \
  cp ~/.claude/skills/hyperframes-video/templates/{gen.py,package.json} garagem-escolas/ && \
  mkdir -p garagem-escolas/src garagem-escolas/assets garagem-escolas/out && \
  cp ~/.claude/skills/hyperframes-video/templates/src/template.html garagem-escolas/src/
  ```

- [ ] **Step 2: Criar o roteiro conciso em `assets/falas.txt` (5 cenas, ~45s totais)**
  Linha 1: "Hoje a família já pergunta na matrícula o que a escola tem de tecnologia e inteligência artificial de verdade."
  Linha 2: "Só que ensinar programação do jeito antigo ou com teoria de slide não prepara o aluno pro futuro."
  Linha 3: "A Garagem do Código entra como extensão da sua grade com robótica física, criação web e inteligência artificial aplicada."
  Linha 4: "Custo zero pra escola, formato gamificado e todos os seus alunos ganham um mês do tutor inteligente EstudaJunto."
  Linha 5: "Implantamos uma turma piloto de um mês sem custo na sua escola. Toque no link e fale comigo no WhatsApp."

- [ ] **Step 3: Sintetizar as falas com a voz clonada do Diego (MiniMax)**
  Executar sintetização das falas gerando `assets/fala1.mp3` até `assets/fala5.mp3`.
  Run: `cd ~/Desktop/gc/hyperframes-teste/garagem-escolas/assets && python3 ~/.claude/skills/minimax-tts/mmtts.py ...`
  Expected: 5 arquivos mp3 gerados com sucesso.

- [ ] **Step 4: Customizar visual das cenas no template GSAP e rodar `gen.py`**
  Configurar elementos visuais com paleta Garagem (fundo escuro, verde `#7dd13f`, robô Byte, badges de Arduino, Web e IA).
  Run: `cd ~/Desktop/gc/hyperframes-teste/garagem-escolas && python3 gen.py`
  Expected: `vertical.html` e `index.html` gerados com timestamps calibrados.

- [ ] **Step 5: Renderizar composições MP4**
  Run: `cd ~/Desktop/gc/hyperframes-teste/garagem-escolas && npx --yes hyperframes@0.8.147 render -q high -f 30 -c vertical.html -o out/garagem-escolas-9x16.mp4`
  Expected: `garagem-escolas-9x16.mp4` renderizado com sucesso.

- [ ] **Step 6: Validar o MP4 gerado com ffmpeg**
  Run: `ffprobe -v error -select_streams v:0 -show_entries stream=width,height,duration -of csv=p=0 out/garagem-escolas-9x16.mp4`
  Expected: `1080,1920,<duracao_em_segundos>`

---

### Task 3: Organização da Presença no Instagram (@devsync)

**Files:**
- Create: `<repo>/scripts/instagram_profile_assets.md`
- Create: `<repo>/scripts/setup_instagram_profile.py`

**Interfaces:**
- Consumes: Vídeo `garagem-escolas-9x16.mp4` (Task 2), vídeo `estudajunto-9x16.mp4` existente.
- Produces: Roteiro e estrutura dos 3 destaques fixos do perfil + bio pronta para conversão.

- [ ] **Step 1: Elaborar o guia de bio e capas de destaques**
  Definir textos, copies e capas vetoriais (Garagem: ícone código/robô, EstudaJunto: ícone livro/coruja, Fundador: foto profissional).

- [ ] **Step 2: Script assistido para upload do Reel e criação de destaques no Chrome**
  Criar script que navega no Instagram web via Chrome autenticado, abre a tela de perfil `@devsync` e confere a integridade da bio e links.

- [ ] **Step 3: Testar inspeção do perfil via CDP**
  Run: `python3 scripts/setup_instagram_profile.py --check-only`
  Expected: Retorna handle confirmado `@devsync`, bio atual e lista de destaques ativos.

---

### Task 4: Script de Mineração e Enriquecimento de Escolas (Twenty CRM)

**Files:**
- Create: `<repo>/scripts/miner_escolas.py`
- Test: `<repo>/tests/test_miner_escolas.py`

**Interfaces:**
- Consumes: Credenciais em `~/.claude/secrets/twenty-crm.env`, lista base de escolas ou busca web via SearXNG.
- Produces: Registros novos inseridos na tabela `company` do Twenty CRM no projeto Garagem.

- [ ] **Step 1: Escrever teste de unidade para sanitização e deduplicação de escolas**
  Testar função que recebe nome bruto de escola (ex: "Colégio Cenecista Alberto Torres - Teresópolis"), remove sufixos e localiza o handle do Instagram.

- [ ] **Step 2: Implementar módulo `miner_escolas.py`**
  - Integração com a API REST do Twenty CRM (`/rest/companies`).
  - Priorização de busca: Teresópolis, Petrópolis, Nova Friburgo, Guapimirim, Magé, Niterói, São Gonçalo.
  - Ignorar escolas previamente mapeadas como parceiras da concorrência (ex: Ceso, Bom Pastor).
  - Campos salvos: `name`, `cidade`, `instagramContato`, `emailContato`, `projetoId='<TWENTY_PROJECT_ID>'`.

- [ ] **Step 3: Executar teste local com mock**
  Run: `python3 -m unittest tests/test_miner_escolas.py`
  Expected: PASS

- [ ] **Step 4: Executar carga piloto de teste de 10 escolas no Twenty CRM**
  Run: `python3 scripts/miner_escolas.py --cidade Teresopolis --limit 10 --dry-run`
  Expected: Lista de 10 escolas com @ de Instagram identificados e deduplicados.

---

### Task 5: Motor de Disparo Controlado de Directs no Instagram

**Files:**
- Create: `<repo>/scripts/ig_direct_sender.py`
- Test: `<repo>/tests/test_ig_direct_sender.py`

**Interfaces:**
- Consumes: `browser-harness` conectado ao Chrome principal (porta 9222), Twenty CRM PostgreSQL.
- Produces: Directs enviados com cadência humana, status atualizado para `CONTATO_FEITO` no CRM.

- [ ] **Step 1: Criar testes unitários para o gerador de cópia personalizada de DM**
  Testar interpolação de saudação respeitosa, menção ao nome da escola, chamada para ver o vídeo no perfil e link do WhatsApp.

- [ ] **Step 2: Implementar `ig_direct_sender.py`**
  - Conectar ao Chrome via CDP do `browser-harness`.
  - Consultar até N escolas com `instagramContato` preenchido e `statusProspeccao IS NULL`.
  - Navegar para `https://www.instagram.com/<instagramContato>/`.
  - Clicar em "Seguir" se não estiver seguindo.
  - Clicar no botão "Mensagem" (Direct).
  - Se abrir o modal/conversa de chat, digitar texto da abordagem em velocidade natural (pausas entre caracteres).
  - Pressionar Enter para submeter.
  - Atualizar no Twenty CRM `statusProspeccao = 'CONTATO_FEITO'` e `lastContactAt = NOW()`.
  - Pausa de segurança aleatória (180 a 300 segundos).
  - Parar se atingir limite diário (máx 15 por dia).

- [ ] **Step 3: Executar teste em modo simulação (`--dry-run`)**
  Run: `python3 scripts/ig_direct_sender.py --dry-run --limit 1`
  Expected: Localiza perfil, valida abertura da página sem submeter o envio, exibe log detalhado.

- [ ] **Step 4: Validar proteção contra perfil fechado / sem botão de mensagem**
  Garantir que perfis sem botão de mensagem sejam marcados como `DM_BLOQUEADO` no CRM e não interrompam a esteira.

---

### Task 6: Monitor de Respostas e Notificação Automática

**Files:**
- Create: `<repo>/scripts/monitor_replies.py`

**Interfaces:**
- Consumes: Caixa de Directs no Instagram web via Chrome e caixa de e-mail via Harvey.
- Produces: Atualização no Twenty CRM (`statusProspeccao = 'RESPONDEU'`, oportunidade em `MEETING`) e notificação imediata.

- [ ] **Step 1: Implementar o verificador de inbox do Instagram**
  Script navega até `https://www.instagram.com/direct/inbox/`, inspeciona threads de conversas com escolas abordadas e verifica se há mensagem não lida ou resposta recente da escola.

- [ ] **Step 2: Atualização de status no Twenty CRM**
  Ao achar mensagem do interlocutor, altera `statusProspeccao = 'RESPONDEU'` e move o estágio da oportunidade para `MEETING`.

- [ ] **Step 3: Emissão de notificação de alerta**
  Dispara notificação no terminal e envio de alerta para intervenção humana rápida.

- [ ] **Step 4: Teste de verificação manual**
  Run: `python3 scripts/monitor_replies.py --dry-run`
  Expected: Varre caixa de entrada, imprime lista de conversas recentes e status associado.

---

## Self-Review & Validações Finais
- Todos os requisitos solicitados (deck atualizado, vídeo explicativo, perfil Instagram reestruturado, Twenty CRM alimentado, automação segura de Directs e monitor de respostas) estão mapeados em tarefas específicas.
- Nenhuma automação viola as políticas estritas do Chrome principal do usuário.
- O plano prevê entrega de valor incremental e testável em cada passo.
