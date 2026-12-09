#!/usr/bin/env python3
"""
Motor de envio controlado de e-mails de prospecção, via SMTP (devsync-mail.env).
Mesmo padrão de segurança do ig_direct_sender.py: teto diário, nunca reenvia
pra quem já foi contatado, atualiza o Twenty CRM.

Diferente do Instagram, e-mail não arrisca ban de conta pessoal — só
reputação do domínio de envio — por isso o teto diário é mais alto (30/dia).

Uso:
  python3 scripts/email_direct_sender.py --limit 5
  python3 scripts/email_direct_sender.py --limit 1 --dry-run
"""
import argparse
import json
import smtplib
import ssl
import sys
import time
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.sync_schools_crm import PROJECT_ID, api, eh_cidade_hispana, listar_companies, listar_companys_elegiveis, status_elegivel

MAX_DAILY_SENDS = 100

# Campo do CRM que este sender usa (query estreita contra o rate limit)
CANAL_CRM = "emailContato"

# Código de saída do sender — contrato com a fila (fila_contato.py).
# Sem isso a fila não distinguiria "enviou" de "não mandou nada" e
# marcava o canal como concluído mesmo com 0 envios (bug de 08/12/2026).
EXIT_OK = 0          # rodou: mandou >=1, ou não havia nada pendente
EXIT_BLOQUEADO = 3   # condição externa: teto diário / fora do horário
EXIT_FALHA = 4       # falha operacional: nada foi confirmado


# Horário comercial: evita enviar de madrugada (parece menos automatizado).
HORA_INICIO, HORA_FIM = 8, 20

STATE_FILE = Path(__file__).resolve().parent.parent / ".email-send-state.json"
SECRETS = Path.home() / ".claude/secrets/devsync-mail.env"

# Estado de execução AO VIVO consumido pelo painel "Iniciar contato" do
# dashboard (separado de .validacao-estado.json, que é só da varredura, pra
# não misturar os dois painéis nem arriscar condição de corrida). Mostra
# qual escola está sendo processada agora, quantas faltam e o resultado de
# cada tentativa — pedido do Diego 2026-11-27: "preciso de mais detalhe na
# tela sobre o que acontece na execução dos envios".
ESTADO_EXEC = Path(__file__).resolve().parent.parent / ".fila-contato-execucao.json"


def escrever_estado_exec(**campos):
    atual = {}
    try:
        if ESTADO_EXEC.exists():
            atual = json.loads(ESTADO_EXEC.read_text())
    except Exception:
        atual = {}
    atual.update(campos)
    atual["canal"] = "email"
    atual["atualizado_em"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    tmp = ESTADO_EXEC.with_suffix(".tmp")
    tmp.write_text(json.dumps(atual, ensure_ascii=False, indent=2))
    tmp.replace(ESTADO_EXEC)

ASSUNTO = "Parceria gratuita de Robótica, IA e Front-End para {nome_escola}"
ASSUNTO_ES = "Alianza gratuita de Robótica, IA y Front-End para {nome_escola}"

COPY_TEMPLATE = """Olá, equipe {nome_escola}!

Sou o Diego Araujo, diretor da DevSync aqui em Teresópolis e fundador da Garagem do Código.

Estamos abrindo parceria com escolas selecionadas da região para oferecer nossa trilha de Robótica, Front-End e Inteligência Artificial aos alunos — com custo zero para o colégio e 1 mês de turma piloto gratuita (incluindo acesso liberado ao nosso tutor inteligente EstudaJunto para reforço escolar).

Se fizer sentido para a coordenação pedagógica, me chame no WhatsApp para tirar dúvidas e combinarmos o piloto:
https://wa.me/552120419478

Ou conheça mais em garagemdocodigo.com.br

Abraço,
Diego Araujo
Garagem do Código / DevSync
"""

# Mesma copy, em espanhol — usada quando a escola é de uma cidade
# hispanofalante (ver sync_schools_crm.eh_cidade_hispana).
COPY_TEMPLATE_ES = """¡Hola, equipo {nome_escola}!

Soy Diego Araujo, director de DevSync en Teresópolis (Brasil) y fundador de Garagem do Código.

Estamos abriendo una alianza con escuelas seleccionadas de la región para ofrecer nuestra trilla de Robótica, Front-End e Inteligencia Artificial a los alumnos — sin costo para el colegio y 1 mes de curso piloto gratuito (incluyendo acceso liberado a nuestro tutor inteligente EstudaJunto para refuerzo escolar).

Si tiene sentido para la coordinación pedagógica, escríbame por WhatsApp para resolver dudas y coordinar el piloto:
https://wa.me/552120419478

O conozca más en garagemdocodigo.com.br

Saludos,
Diego Araujo
Garagem do Código / DevSync
"""


def _hoje():
    return time.strftime("%Y-%m-%d")


def carregar_estado():
    if not STATE_FILE.exists():
        return {"dia": _hoje(), "enviados": [], "historico": {}}
    try:
        st = json.loads(STATE_FILE.read_text())
    except Exception:
        return {"dia": _hoje(), "enviados": [], "historico": {}}
    if st.get("dia") != _hoje():
        st["dia"] = _hoje()
        st["enviados"] = []
    st.setdefault("enviados", [])
    st.setdefault("historico", {})
    return st


def salvar_estado(st):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2))
    tmp.replace(STATE_FILE)


def enviados_hoje(st):
    return len(st.get("enviados", []))


def pode_enviar(st, limite):
    usados = enviados_hoje(st)
    if usados >= MAX_DAILY_SENDS:
        return False, f"teto diário atingido ({usados}/{MAX_DAILY_SENDS})"
    if usados >= limite:
        return False, f"limite desta rodada atingido ({limite})"
    hora = time.localtime().tm_hour
    if not (HORA_INICIO <= hora < HORA_FIM):
        return False, f"fora do horário comercial ({HORA_INICIO}h–{HORA_FIM}h; hora atual {hora}h)"
    return True, ""


def registrar_envio(st, cid, nome, email):
    st["enviados"].append({"id": cid, "nome": nome, "email": email,
                           "em": time.strftime("%Y-%m-%dT%H:%M:%S")})
    st["historico"][cid] = time.strftime("%Y-%m-%dT%H:%M:%S")
    salvar_estado(st)


def _env_smtp():
    if not SECRETS.exists():
        raise FileNotFoundError(f"Arquivo {SECRETS} não encontrado.")
    out = {}
    for linha in SECRETS.read_text().splitlines():
        if "=" in linha and not linha.startswith("#"):
            k, v = linha.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def format_copy(nome_escola, cidade=None):
    nome_limpo = nome_escola
    for prefix in ("Colégio e Curso ", "Colégio ", "Escola ", "Centro Educacional Infantil ",
                  "Centro Educacional ", "Colegio ", "Escuela ", "Centro Educativo "):
        if nome_limpo.startswith(prefix):
            nome_limpo = nome_limpo[len(prefix):]
            break
    template = COPY_TEMPLATE_ES if eh_cidade_hispana(cidade) else COPY_TEMPLATE
    return template.format(nome_escola=nome_limpo.strip())


def format_assunto(nome_escola, cidade=None):
    template = ASSUNTO_ES if eh_cidade_hispana(cidade) else ASSUNTO
    return template.format(nome_escola=nome_escola)


def enviar_email(destino, assunto, corpo, dry_run=False):
    """Envia via SMTP. Retorna dict {success, status}."""
    if dry_run:
        return {"success": True, "status": "DRY_RUN_OK"}
    env = _env_smtp()
    try:
        msg = MIMEText(corpo, "plain", "utf-8")
        msg["Subject"] = assunto
        msg["From"] = formataddr(("Diego Araujo — Garagem do Código", env["SMTP_USERNAME"]))
        msg["To"] = destino

        ctx = ssl.create_default_context()
        porta = int(env.get("SMTP_PORT", "587"))
        with smtplib.SMTP(env["SMTP_HOST"], porta, timeout=30) as s:
            s.starttls(context=ctx)
            s.login(env["SMTP_USERNAME"], env["SMTP_PASSWORD"])
            s.sendmail(env["SMTP_USERNAME"], [destino], msg.as_string())
        return {"success": True, "status": "ENVIADO"}
    except Exception as e:
        return {"success": False, "status": f"ERRO: {str(e)[:150]}"}


def get_pending_schools(limit=5, st=None):
    # lista PAGINADA: limit=300 na API do Twenty devolve so os 200
    # primeiros (limit maior e ignorado) — sem paginar a fila via so os
    # primeiros 200 ids e deixa o resto do funil invisivel (bug de
    # 08/12/2026).
    # Query ESTREITA + ELEGIBILIDADE POR CANAL: o orcamento do CRM e ~100
    # registros/min e o custo de cada request e o `limit` pedido -- varrer as
    # 843 empresas custa ~8,5 min de budget e matava a rodada com 429 (bug de
    # 09/12/2026). Aqui so vem o que interessa: lead elegivel COM o canal
    # deste sender. O status e' COMPARTILHADO entre os canais, entao o filtro
    # do CRM nao sabe o que e' bloqueio de qual canal -- por isso a
    # elegibilidade e' resolvida aqui (status_elegivel).
    companies = listar_companys_elegiveis(CANAL_CRM, PROJECT_ID)
    ja_enviados = set((st or {}).get("historico", {}).keys())
    pending = []
    for c in companies:
        email = c.get("emailContato")
        status = c.get("statusProspeccao")
        if c.get("id") in ja_enviados:
            continue
        # elegibilidade POR CANAL: o statusProspeccao e' compartilhado
        # entre os canais — um status de bloqueio de OUTRO canal nao
        # pode impedir este (bug de 09/12/2026: 3 leads com WhatsApp de
        # celular nunca foram tentados porque o Instagram tinha marcado
        # DM_INDISPONIVEL). CONTATO_INDICADO e lead quente: entra.
        if email and status_elegivel(status, "email"):
            pending.append(c)
    return pending[:limit]


_STATUS_ELEGIVEL = (None, "", "PENDENTE", "NOVO", "APROVADO")


def ainda_elegivel(cid):
    """Reconsulta o CRM antes de cada envio — ver ig_direct_sender.py para
    o bug real que isso corrige (lead marcado FORA no meio de uma rodada
    longa continuava recebendo contato porque a lista só era lida 1x)."""
    try:
        atual = api("GET", f"/companies/{cid}")
        dados = next(iter(atual.get("data", {}).values()), {}) or {}
        return dados.get("statusProspeccao") in _STATUS_ELEGIVEL
    except Exception:
        return True


def main():
    parser = argparse.ArgumentParser(description="Envio controlado de e-mails de prospecção")
    parser.add_argument("--limit", type=int, default=1)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--fora-de-hora", action="store_true")
    args = parser.parse_args()

    print("=== Disparador de E-mail de Prospecção ===")
    print(f"Modo: {'DRY-RUN (Simulação)' if args.dry_run else 'PRODUÇÃO (Envio Real)'}")

    st = carregar_estado()
    if not args.dry_run:
        ok, motivo = pode_enviar(st, args.limit)
        if not ok and not args.fora_de_hora:
            print(f"🛑 Bloqueado: {motivo}")
            print(f"   Enviados hoje: {enviados_hoje(st)}/{MAX_DAILY_SENDS}")
            escrever_estado_exec(rodando=False, fase="bloqueado", erro=motivo,
                                 etapa=None, lead=None, indice=0, total=0)
            return EXIT_BLOQUEADO

    print(f"Enviados hoje: {enviados_hoje(st)}/{MAX_DAILY_SENDS}")

    schools = get_pending_schools(limit=args.limit, st=st)
    if not schools:
        print("Nenhuma escola pendente com e-mail encontrada no CRM.")
        escrever_estado_exec(rodando=False, fase="concluido", etapa=None, lead=None,
                             indice=0, total=0, ultimo=None)
        return EXIT_OK

    print(f"Encontradas {len(schools)} escolas para contato.")
    escrever_estado_exec(rodando=True, fase="processando", indice=0, total=len(schools),
                         lead=None, etapa="preparando envios", ultimo=None)

    ultimo_resultado = None
    enviados_confirmados = 0
    envios_tentados = 0
    for idx, school in enumerate(schools):
        if not args.dry_run:
            ok, motivo = pode_enviar(st, args.limit)
            if not ok and not (args.fora_de_hora and motivo.startswith("fora do horário")):
                print(f"\n🛑 Parando: {motivo}")
                escrever_estado_exec(rodando=False, fase="interrompido", erro=motivo,
                                     indice=idx, total=len(schools))
                break

        nome = school["name"]
        email = school["emailContato"]
        cid = school["id"]
        cidade = school.get("cidade")

        if not args.dry_run and not ainda_elegivel(cid):
            print(f"\n[{idx+1}/{len(schools)}] Pulando: {nome} ({email}) — status mudou no CRM durante a rodada (ex: marcado FORA).")
            ultimo_resultado = {"nome": nome, "ig": email, "veredito": "PULADO_STATUS_MUDOU", "via": "email"}
            continue

        print(f"\n[{idx+1}/{len(schools)}] Processando: {nome} ({email})...")
        escrever_estado_exec(rodando=True, fase="processando", indice=idx + 1, total=len(schools),
                             lead={"nome": nome, "ig": email}, etapa="enviando e-mail",
                             ultimo=ultimo_resultado)
        assunto = format_assunto(nome, cidade)
        corpo = format_copy(nome, cidade)

        res = enviar_email(email, assunto, corpo, dry_run=args.dry_run)
        print(f"  Resultado: {res.get('status')}")

        agora = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        envios_tentados += 1
        if res.get("success"):
            enviados_confirmados += 1
            new_status = "CONTATO_FEITO" if not args.dry_run else "DRY_RUN_OK"
            if not args.dry_run:
                registrar_envio(st, cid, nome, email)
                try:
                    api("PATCH", f"/companies/{cid}", {
                        "statusProspeccao": new_status,
                        "lastContactAt": agora,
                        "observacoes": f"E-mail enviado ({email}) em {time.strftime('%d/%m/%Y %H:%M')}",
                    })
                    print(f"  ✅ Twenty CRM atualizado: status={new_status}")
                except Exception as e:
                    # O ENVIO JÁ ACONTECEU — falhar só no registro do CRM
                    # não pode derrubar a rodada (bug de 09/12/2026).
                    print(f"  ⚠️ Envio feito, mas o CRM não atualizou: {str(e)[:120]}")
                    print(f"     (o envio está registrado no histórico local — o lead não será recontatado)")
                print(f"  📊 Enviados hoje: {enviados_hoje(st)}/{MAX_DAILY_SENDS}")
            else:
                print("  [DRY-RUN] Manteria status PENDENTE no CRM.")
            ultimo_resultado = {"nome": nome, "ig": email, "veredito": "ENVIADO", "via": "email"}
        else:
            print(f"  ⚠️ Falhou: {res.get('status')}")
            ultimo_resultado = {"nome": nome, "ig": email, "veredito": "FALHOU", "via": "email"}

        if idx < len(schools) - 1 and not args.dry_run:
            time.sleep(5)  # pequena pausa entre e-mails, educada mas não precisa de 180-300s

    print(f"\nProcessamento concluído. Enviados hoje: {enviados_hoje(st)}/{MAX_DAILY_SENDS}")
    if enviados_hoje(st) >= MAX_DAILY_SENDS:
        print("🛑 Teto diário atingido — novas execuções hoje serão bloqueadas.")
    # Sai com 4 quando tentou enviar e NENHUM envio foi confirmado: a fila
    # precisa saber que o canal rodou mas não contatou ninguém (antes ela
    # marcava "concluído" em qualquer caso).
    fase = "concluido" if (enviados_confirmados > 0 or envios_tentados == 0) else "erro"
    erro = None if fase == "concluido" else "nenhum envio confirmado nesta rodada"
    escrever_estado_exec(rodando=False, fase=fase, etapa=None, lead=None,
                         ultimo=ultimo_resultado, erro=erro,
                         duracao_min=None)
    return EXIT_OK if fase == "concluido" else EXIT_FALHA


if __name__ == "__main__":
    sys.exit(main())
