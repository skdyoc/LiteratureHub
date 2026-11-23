"""ABCM (abcm.org.br) - conference proceedings PDFs.

Live-verified 2026-11-08: the event page says "exclusivo para membros ABCM",
but the PDF button points at an openly fetchable endpoint:

    <a class="botao"
       href="http://www.sistema.abcm.org.br/articleFiles/download/<id>">
      DOWNLOAD PDF
    </a>

http_direct fetches it successfully (1 MB complete on #233). If that ever
fails, click_flow falls back to the browser session.
"""
from ._base import click_flow

NAME = "abcm"
DOMAINS = ("abcm.org.br",)
VERIFIED = "verified-live-2026-11-08"

SELECTORS = ['a[href*="/articleFiles/download/"]', 'a.botao']


def run(dl, ws, ctx) -> dict:
    return click_flow(dl, ws, ctx, SELECTORS, render_wait=15,
                      http_direct=True)
