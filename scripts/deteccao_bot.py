"""Detector determinístico de bot / triagem automática (Estágio 0).

Roda ANTES de qualquer classificador LLM. Se a resposta recebida vier de um
atendimento automático (menu numerado, central de triagem com link WhatsApp
genérico) ou repetir literalmente uma resposta já vista do mesmo lead, ela
não deve ser tratada como um decisor humano que indica novo contato.

Somente stdlib. Compatível com Python 3.9+. Nunca lança exceção.
"""

import re
import unicodedata


_RE_MENU_NUMERADO = re.compile(r"\b[1-9]\s*[-–)]\s*\S")

_FRASES_MENU = (
    "digite o numero",
    "digite a opcao",
)

_TERMOS_CENTRAL = (
    "central de atendimento",
    "central de matricula",
    "fale conosco clicando",
    "clicando no link",
)

_PADRAO_WHATSAPP_GENERICO = "api.whatsapp.com/send?phone="


def _normalizar(texto):
    """Minúsculas, sem acentos e sem espaços nas pontas."""
    decomposto = unicodedata.normalize("NFKD", texto)
    sem_acento = "".join(c for c in decomposto if not unicodedata.combining(c))
    return sem_acento.strip().lower()


def eh_resposta_de_bot(texto: str, respostas_anteriores: list[str] = None) -> tuple[bool, str]:
    """Retorna (True, motivo) se a resposta parece de bot/triagem; (False, "") caso contrário.

    Heurísticas, em ordem (a primeira que bater decide):
      1. Menu numerado (2+ itens "N - ...") ou frase "digite o número/opção".
      2. Termo de central/triagem E link genérico api.whatsapp.com/send?phone=.
      3. Texto idêntico (normalizado) a alguma resposta anterior do mesmo lead.
    """
    if texto is None:
        texto = ""
    elif not isinstance(texto, str):
        texto = str(texto)

    if not texto.strip():
        return (False, "")

    texto_norm = _normalizar(texto)

    # 1. Menu numerado
    if len(_RE_MENU_NUMERADO.findall(texto)) >= 2 or any(f in texto_norm for f in _FRASES_MENU):
        return (True, "menu numerado de atendimento automático")

    # 2. Central/triagem + link WhatsApp genérico (as duas condições juntas)
    if _PADRAO_WHATSAPP_GENERICO in texto_norm and any(t in texto_norm for t in _TERMOS_CENTRAL):
        return (True, "central de triagem com link WhatsApp genérico")

    # 3. Repetição literal de resposta anterior
    if isinstance(respostas_anteriores, str):
        respostas_anteriores = [respostas_anteriores]
    if respostas_anteriores:
        for anterior in respostas_anteriores:
            if isinstance(anterior, str) and _normalizar(anterior) == texto_norm:
                return (True, "resposta idêntica a uma já recebida deste lead")

    return (False, "")


if __name__ == "__main__":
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

    test_detecta_menu_numerado()
    test_detecta_central_com_link_whatsapp_generico()
    test_nao_marca_resposta_humana_normal_como_bot()
    test_detecta_repeticao_do_mesmo_texto()

    # Contrato: nunca lançar exceção com entradas degeneradas
    assert eh_resposta_de_bot(None) == (False, "")
    assert eh_resposta_de_bot("") == (False, "")
    assert eh_resposta_de_bot("ok", respostas_anteriores=[None, 123]) == (False, "")

    print("OK")
