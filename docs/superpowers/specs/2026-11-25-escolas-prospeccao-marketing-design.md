# Design Doc: Estratégia de Marketing e Prospecção Ativa de Escolas (Garagem do Código & DevSync)

Data: 2026-11-25  
Status: Proposta para Revisão de Builder e Aprovação  
Projeto: Garagem do Código / DevSync — Parcerias Escolares  

---

## 1. Contexto e Motivação (The Why)

A DevSync (empresa de tecnologia e engenharia de software fundada por Diego Araújo, com mais de 25 anos de experiência e atuação internacional) possui uma vertente acadêmica e edtech de alto impacto: a **Garagem do Código** e o **EstudaJunto**.

Na região de Teresópolis e adjacências, o mercado educacional de tecnologia para escolas particulares é dominado ou influenciado por soluções antigas (como TecFormi/Alterdata), que ensinam tecnologias ultrapassadas (ex: Delphi) e sem nenhuma conexão com IA moderna ou mercado de trabalho global.

A **Garagem do Código** propõe às escolas uma parceria estratégica ganha-ganha de custo zero para a instituição:
1. **Diferencial Competitivo Imediato para a Escola**: Oferta cursos técnicos de ponta aos alunos sem a escola precisar montar currículo ou contratar professores especialistas caros.
2. **Currículo Moderno e Adaptado por Faixa Etária**:
   - *Fundamental I / Séries Iniciais*: Lógica tátil e lúdica com robótica/Arduino (ver o LED acender, botões, sensores) + gamificação estilo Duolingo na plataforma com o robô Byte.
   - *Fundamental II / Médio*: Criação visual de aplicações web reais (front-end, lojas virtuais, sites institucionais), Git/GitHub e aplicação prática de Inteligência Artificial (IA no processo e no produto), preparando os estudantes para vagas reais no Brasil e exterior (EUA/Europa).
3. **Modelo de Negócio Sustentável**: Custo zero para a escola. Alunos pagam uma mensalidade acessível na plataforma e ganham acesso completo (*all-access*) a todos os cursos e trilhas. Modalidade online (permitindo escala nacional) com possibilidade de aulas práticas presenciais combinadas com a escola.
4. **Bônus Irresistível de Fechamento**: 1 mês de turma piloto sem custo + **1 mês grátis do EstudaJunto** (plataforma de tutoria e reforço escolar com IA via foto de caderno/lousa) para todos os alunos da instituição.
5. **Call To Action (CTA) sem atrito**: Convidar o coordenador/diretor para assistir ao vídeo explicativo curto e tirar dúvidas direto no WhatsApp oficial: [`wa.me/552120419478`](https://wa.me/552120419478).

---

## 2. Metas, Não-Metas e Anti-Metas

### Metas (Goals)
1. **Material de Alto Impacto**:
   - Atualizar a apresentação institucional (`deck.html` e exportação PDF) com os novos pilares: robótica/Arduino, front-end visual, mercado internacional e bônus EstudaJunto.
   - Criar e renderizar vídeo curto institucional no HyperFrames (9:16 e 16:9) narrado com voz MiniMax, sintetizando a proposta de valor para coordenadores escolares.
2. **Presença e Autoridade no Instagram (@devsync)**:
   - Reestruturar bio e criar destaques temáticos organizados: *Garagem do Código* (com o novo vídeo), *EstudaJunto* (vídeo institucional já existente) e *Fundador* (autoridade de Diego Araújo, 25+ anos de engenharia e docência universitária).
3. **Banco de Escolas Qualificado no Twenty CRM**:
   - Expandir a lista de escolas particulares focando prioritariamente em Teresópolis (filtrando e contornando instituições já dominadas por concorrentes locais), Região Serrana (Petrópolis, Nova Friburgo), Baixada/Grande Rio (Guapimirim, Magé, Niterói, São Gonçalo) e capitais.
   - Registrar no Twenty CRM: nome da escola, cidade, Instagram (@), e-mail da coordenação/diretoria e status do contato.
4. **Disparo Multicanal Seguro e Respeitoso**:
   - Automação via navegador (`browser-harness` no Chrome autenticado da DevSync) para visitar perfis, seguir e enviar Direct personalizado com link do vídeo e link de WhatsApp.
   - Cadência diária estrita (10 a 15 DMs/dia com pausas humanas) para evitar flags de spam do Instagram.
   - Disparo paralelo complementar de e-mail via Harvey/SMTP para os e-mails qualificados.
5. **Rotina de Gestão e Monitoramento de Respostas**:
   - Monitoramento contínuo de novas mensagens (Direct e e-mail). Ao receber resposta, atualizar automaticamente no Twenty CRM para `RESPONDEU` e emitir notificação de alerta.

### Não-Metas (Non-Goals)
- Não fazer disparos em massa descontrolados (centenas por hora) no Instagram.
- Não tentar forçar agendamento em calendário/Meet no primeiro contato frio (o foco é assistir ao vídeo e iniciar conversa no WhatsApp).
- Não vender o curso avulso para famílias no direct — o foco desta campanha B2B é fechar a parceria institucional com a coordenação das escolas.

### Anti-Metas (Anti-Goals)
- Jamais queimar a conta do Instagram da DevSync com bloqueios de ação ou shadowban por excesso de velocidade.
- Nunca mencionar nominalmente concorrentes locais (ex: TecFormi/Alterdata) nas mensagens públicas ou corporativas, apenas contrastar a proposta ("tecnologia moderna e IA vs linguagens do passado").
- Nunca disparar mensagens automáticas de WhatsApp sem antes registrar no CRM e seguir o protocolo de segurança.

---

## 3. Restrições (Constraints)

1. **Sessão do Instagram**:
   - A conta `@devsync` está logada no Chrome do Mac (`~/.garagem-webgen-chrome` / perfil principal). Automações que usam a sessão do Instagram DEVEM rodar nesta máquina via CDP/`browser-harness`, sem exportar tokens ou cookies para ambientes remotos suscetíveis a bloqueio geográfico de IP do Meta.
2. **Twenty CRM**:
   - Instância hospedada em `<TWENTY_URL>`, projeto `Garagem do Código — Escolas (Harvey)` (UUID `<TWENTY_PROJECT_ID>`).
   - Todos os leads minerados e status de contato devem ser gravados nos objetos `company` e `opportunity` atrelados a este `projetoId`.
3. **Geração de Vídeo (HyperFrames)**:
   - Uso de HyperFrames pinado (`0.8.147`) com narração via MiniMax TTS (`speech-2.8-turbo`, conta `lenilson-hawtor`).
4. **Delegação e Eficiência de Recursos**:
   - Tarefas mecânicas pesadas de raspagem/enriquecimento de dados de escolas devem ser descarregadas em workers remotos (SessionFlow / Colab) para poupar contexto e ciclos da máquina principal.

---

## 4. Abordagens Consideradas e Decisão

### Abordagem 1: Pipeline Híbrido Distribuído (ESCOLHIDA)
- **Local (Mac)**: Edição de material, renderização HyperFrames, configuração de perfil e disparos controlados de Direct no Instagram via `browser-harness` (com a sessão já aquecida e confiável).
- **Remoto (SessionFlow / Colab / Hetzner)**: Mineração contínua de escolas por cidade/estado, enriquecimento de contatos e sincronização direta no banco PostgreSQL do Twenty CRM.
- **Resultado**: Risco zero de banimento do Instagram, zero concorrência de recursos no Mac, alta escalabilidade.

### Abordagem 2: Execução 100% Centralizada no Mac Local (Descartada)
- Rodar raspagem, mineração, renderização de vídeo e automação de navegador no mesmo processo/máquina.
- *Por que foi descartada*: Alto consumo de memória e conexões no Mac, com risco de concorrência com o navegador de uso diário e estouro de limites de recursos locais.

---

## 5. Arquitetura dos Componentes

```
┌────────────────────────────────────────────────────────────────────────┐
│                          ORQUESTRADOR (Mac)                            │
│                                                                        │
│  1. Material: deck.html + PDF      2. Vídeo HyperFrames (9:16 e 16:9)  │
│  3. Perfil DevSync: Bio + Destaques (Garagem, EstudaJunto, Fundador)   │
│  4. Disparo Seguro IG Direct: browser-harness (10-15 DMs/dia)          │
│     CTA: [Vídeo] + [wa.me/552120419478]                                │
└──────────────────────┬─────────────────────────┬───────────────────────┘
                       │                         │
                       ▼                         ▼
        ┌──────────────────────────┐    ┌──────────────────────────┐
        │   WORKER SESSIONFLOW     │    │   TWENTY CRM (Hetzner)   │
        │   (Colab / Deepin)       │    │                          │
        │                          │    │  • Empresa (company)     │
        │  • Varredura de Escolas  │───>│  • Contatos (person)     │
        │  • Enriquecimento IG/Mail│    │  • Pipeline (opportunity)│
        │  • Status de Envio/Reply │    │  • Status Prospecção     │
        └──────────────────────────┘    └──────────────────────────┘
```

### Componente A: Deck de Apresentação e PDF
- Arquivo: `deck.html` no diretório atual.
- Ajustes:
  - Slide 1: Reforçar "Tecnologia, Robótica e IA para sua Escola".
  - Slide 3: Detalhar a oferta da Garagem: plataforma web, front-end visual, kits de lógica física/Arduino para iniciantes, simuladores de IA e bônus EstudaJunto.
  - Slide 4: Alinhar trilhas: Infantil/Fund I (Lógica & Arduino/LED), Fund II (Web Visual & IA), Médio (Carreira Internacional & IA no Produto).
  - Slide 7: Inserir a oferta especial do Piloto de 1 mês sem custo + 1 mês de EstudaJunto liberado.
  - Slide 8: Atualizar canal prioritário para WhatsApp oficial `wa.me/552120419478`.

### Componente B: Vídeo Institucional HyperFrames (Garagem do Código para Escolas)
- Projeto: `~/Desktop/gc/hyperframes-teste/garagem-escolas/`
- Formatos: 9:16 (Reels/Direct) e 16:9 (Apresentação/Site).
- Roteiro (5 cenas ágeis ~45-50s):
  1. *Gancho*: Pais perguntando na matrícula o que a escola tem de tecnologia e IA de verdade.
  2. *Problema*: Ensino tradicional ensina linguagens antigas ou pura teoria de slide.
  3. *Solução Garagem*: Robótica lúdica no fundamental, front-end moderno e IA real preparando para vagas globais.
  4. *O Bônus*: Plataforma 100% gamificada + 1 mês grátis do tutor EstudaJunto para toda a escola.
  5. *CTA*: "Implantamos uma turma piloto de 1 mês sem custo na sua escola. Fale com a gente no WhatsApp."

### Componente C: Reestruturação do Perfil @devsync
- **Bio**:
  ```
  DevSync | Engenharia de Software & EdTech
  Criamos tecnologia que roda no Brasil e no mundo.
  💡 Garagem do Código: Robótica e IA para escolas
  📚 EstudaJunto: Reforço escolar inteligente
  👇 Parcerias e Piloto Gratuito:
  wa.me/552120419478
  ```
- **Destaques (Stories Highlights)**:
  - `Garagem`: Vídeo institucional + fotos de projetos/código/robótica + proposta da turma piloto.
  - `EstudaJunto`: Vídeo de 58s existente (`estudajunto-9x16.mp4`) demonstrando o tutor inteligente.
  - `Fundador`: Breve trajetória de Diego Araújo (25+ anos de engenharia, ex-professor universitário, projetos internacionais).

### Componente D: Mineração & Enriquecimento de Escolas (Worker SessionFlow / Colab)
- Script autônomo rodando no worker remoto.
- Escopo geográfico:
  - Fase 1: Teresópolis (filtrar escolas sem parceria antiga), Guapimirim, Petrópolis, Nova Friburgo.
  - Fase 2: São Gonçalo, Niterói, Baixada Fluminense e Rio Capital.
  - Fase 3: Principais cidades e capitais do Sudeste/Sul.
- Campos extraídos: Nome da Escola, Cidade, Bairro, Site, Instagram (@), E-mail da Secretaria/Coordenação, Telefone.
- Ingestão: API REST do Twenty CRM (ou inserção controlada no PostgreSQL do Hetzner).

### Componente E: Automação de Directs (Mac / browser-harness)
- Script Python executado via `browser-harness`:
  - Lê escolas pendentes no Twenty CRM (`statusProspeccao IS NULL` ou `FILTRADO`).
  - Navega até `https://www.instagram.com/<perfil>/`.
  - Verifica se o perfil é válido, clica em Seguir (follow) e abre o chat de Direct.
  - O vídeo explicativo é **publicado nativamente no perfil @devsync** (como Reel e Destaque "Garagem"). Isso elimina links externos bloqueáveis pelo Instagram em contas novas: o bot compartilha o próprio Reel nativo da DevSync ou indica assistir ao primeiro destaque no perfil e chamar no WhatsApp.
  - Digita em ritmo humano a mensagem personalizada de abordagem:
    ```text
    Olá, equipe [Nome da Escola]! Tudo bem?

    Sou o Diego Araújo, diretor da DevSync aqui em Teresópolis e fundador da Garagem do Código.

    Estamos abrindo parceria com escolas selecionadas da região para oferecer nossa trilha de Robótica, Front-End e Inteligência Artificial aos alunos — com custo zero para o colégio e 1 mês de turma piloto gratuita (incluindo acesso liberado ao nosso tutor inteligente EstudaJunto para reforço escolar).

    Publicamos um vídeo rápido de 45 segundos aqui no nosso perfil explicando como funciona a parceria.

    Se fizer sentido para a coordenação pedagógica, me chame direto no WhatsApp para tirar dúvidas e combinarmos o piloto:
    https://wa.me/552120419478
    ```
  - Registra o envio no Twenty CRM (`statusProspeccao = 'CONTATO_FEITO'`) com timestamp.
  - Aguarda intervalo aleatório de 180s a 300s entre disparos, com teto diário de 15 envios por dia.

### Componente F: Monitor de Respostas, Concorrência e Alertas
- **Gestão de Concorrência do Chrome**: O `browser-harness` roda num loop sequencial único (a cada ciclo ele primeiro checa novas mensagens na inbox do Direct; se não houver envio em curso, processa as DMs pendentes), evitando colisão de abas ou aberturas paralelas.
- **Sincronia Multicanal (Direct x E-mail)**: Cadência em cascata (waterfall). As escolas com Instagram recebem primeiro a DM; se não houver resposta após 3 a 5 dias e houver e-mail qualificado da coordenação, o Harvey dispara o e-mail de reforço registrando no histórico.
- **Destino dos Alertas**:
  - Resposta no Direct ou E-mail atualiza o Twenty CRM para `RESPONDEU` / `MEETING`.
  - Dispara alerta imediato para o WhatsApp do Diego (`+55 21 97242-5595` / canal DevSync) via API interna ou notificação push do SessionFlow.

---

## 6. O que Fica a Cargo do Builder

1. Implementar a sincronização dos dados no Twenty CRM garantindo idempotência (sem duplicar escolas).
2. Ajustar seletores DOM do Instagram no `browser-harness` tolerantes a variações da interface web.
3. Configurar fallback seguro de renderização do HyperFrames caso falte algum asset específico.
4. Definir horários de execução ativa (ex: das 09:00 às 17:00 em dias úteis) para evitar atividade suspeita fora de hora.
