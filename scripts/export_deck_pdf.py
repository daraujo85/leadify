#!/usr/bin/env python3
"""
Gera o PDF institucional 'Garagem-do-Codigo-para-Escolas.pdf' a partir de deck.html
usando o motor headless do Chrome.
"""
import os
import subprocess
import sys

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)
HTML_PATH = os.path.join(PROJECT_ROOT, "deck.html")
PDF_PATH = os.path.join(PROJECT_ROOT, "Garagem-do-Codigo-para-Escolas.pdf")

def export_pdf():
    if not os.path.exists(CHROME):
        print(f"Erro: Chrome não encontrado em {CHROME}", file=sys.stderr)
        sys.exit(1)

    print(f"Renderizando {HTML_PATH} -> {PDF_PATH}...")
    cmd = [
        CHROME,
        "--headless=new",
        "--disable-gpu",
        "--no-pdf-header-footer",
        f"--print-to-pdf={PDF_PATH}",
        f"file://{HTML_PATH}"
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if os.path.exists(PDF_PATH):
        size_kb = os.path.getsize(PDF_PATH) / 1024
        print(f"✅ PDF gerado com sucesso ({size_kb:.1f} KB)")
        try:
            import pypdf
            reader = pypdf.PdfReader(PDF_PATH)
            print(f"📄 Total de páginas validadas: {len(reader.pages)}")
        except ImportError:
            pass
    else:
        print("❌ Falha ao gerar PDF:", res.stderr, file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    export_pdf()
