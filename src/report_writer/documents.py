"""Documents in and out: source files to Markdown (markitdown, at upload), and a report's Markdown to PDF (WeasyPrint).

Both are plain code, not the agent: converting is the same work for every run, and a PDF is a rendering of the report
the agent saved, built on request, so it always matches the latest text.
"""

import base64
import io
from html import escape
from pathlib import PurePath
from typing import cast

from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML
from markitdown import MarkItDown, StreamInfo
from weasyprint import HTML

MAX_BYTES = 20 * 1024 * 1024
EXTENSIONS = {".pdf", ".docx", ".xlsx", ".md", ".txt", ".csv", ".html"}


class DocumentError(ValueError):
    """A file we can't use: wrong type, too large, or nothing readable in it."""


def to_markdown(name: str, data: bytes) -> str:
    extension = PurePath(name).suffix.lower()
    if extension not in EXTENSIONS:
        raise DocumentError(f"{name}: unsupported file type. Use one of {', '.join(sorted(EXTENSIONS))}.")
    if len(data) > MAX_BYTES:
        raise DocumentError(f"{name}: larger than {MAX_BYTES // (1024 * 1024)} MB.")
    try:
        # Charset detection can mistake short ASCII notes for UTF-16.
        plain_ascii = extension in {".txt", ".md"} and data.isascii() and b"\0" not in data
        info = StreamInfo(extension=extension, charset="utf-8" if plain_ascii else None)
        result = MarkItDown().convert_stream(io.BytesIO(data), stream_info=info)
    except Exception as e:
        raise DocumentError(f"{name}: could not be read ({e}).") from e
    text = result.markdown.strip()
    if not text:
        # a scanned PDF has images only: that needs OCR (e.g. Azure Document Intelligence), not in this demo
        raise DocumentError(f"{name}: no text found. Scanned documents are not supported.")
    return text


def source_name(name: str) -> str:
    """The file name in the agent's /sources/ folder: the original name plus .md, safe as a path."""
    stem = "".join(c if c.isalnum() or c in " ._-()" else "_" for c in PurePath(name).name).strip() or "document"
    return f"{stem}.md"


PDF_CSS = """
@page { size: A4; margin: 22mm 20mm; @bottom-center { content: counter(page) " / " counter(pages); font-size: 9pt;
  color: #777; } }
body { font-family: "Inter", "Helvetica Neue", Arial, "DejaVu Sans", sans-serif; font-size: 10.5pt;
  line-height: 1.5; color: #1a1a1a; }
h1 { font-size: 20pt; margin: 0 0 12pt; }
h2 { font-size: 13.5pt; margin: 18pt 0 6pt; padding-bottom: 3pt; border-bottom: 1px solid #ddd; }
h3 { font-size: 11.5pt; margin: 12pt 0 4pt; }
table { border-collapse: collapse; width: 100%; margin: 8pt 0; font-size: 9.5pt; }
th, td { border: 1px solid #ccc; padding: 4pt 6pt; text-align: left; vertical-align: top; }
th { background: #f3f3f3; }
code { font-size: 9pt; }
figure { margin: 10pt 0 12pt; break-inside: avoid; }
figure img { width: 100%; height: auto; }
figcaption { font-size: 9pt; color: #666; margin-top: 4pt; }
"""


def report_pdf(markdown: str, charts: dict[str, str] | None = None) -> bytes:
    """`charts`: name -> SVG, for the ![caption](chart:name) references in the report."""
    md = MarkdownIt("commonmark", {"html": False}).enable("table")
    md.validateLink = lambda url: url.startswith("chart:") or bool(url)  # pyright: ignore[reportAttributeAccessIssue]
    renderer = cast(RendererHTML, md.renderer)
    default_image = renderer.rules["image"]

    def image(tokens, idx, options, env):
        token = tokens[idx]
        src = str(token.attrGet("src") or "")
        if not src.startswith("chart:"):
            return default_image(tokens, idx, options, env)
        svg = (charts or {}).get(src.removeprefix("chart:"))
        caption = escape(token.content)
        if svg is None:
            return f"<em>[chart missing: {caption}]</em>"
        data = base64.b64encode(svg.encode()).decode()
        img = f'<img src="data:image/svg+xml;base64,{data}" alt="{caption}">'
        return f"<figure>{img}<figcaption>{caption}</figcaption></figure>"

    renderer.rules["image"] = image  # pyright: ignore[reportArgumentType]  (typed for bound methods; any callable works)
    html = md.render(markdown)
    document = f"<!doctype html><html><head><meta charset='utf-8'><style>{PDF_CSS}</style></head><body>{html}</body>"
    return HTML(string=document).write_pdf() or b""
