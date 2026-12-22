"""PDF rendering over RenderDoc via HTML and xhtml2pdf (Step 3.2)."""

from __future__ import annotations

from io import BytesIO

from xhtml2pdf import pisa

from mip_assembler.html import render_html
from mip_contracts.render import RenderDoc


def render_pdf(doc: RenderDoc) -> bytes:
    """Render a RenderDoc to PDF bytes using xhtml2pdf.

    Derived from the HTML rendering (single library, no headless browser).
    """
    html_content = render_html(doc)
    out = BytesIO()
    status = pisa.CreatePDF(html_content, encoding="utf-8", dest=out)
    if status.err:
        raise RuntimeError(f"PDF generation failed with errors: {status.err}")
    return out.getvalue()


__all__ = [
    "render_pdf",
]
