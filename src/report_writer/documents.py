"""Documents in and out: source files to Markdown (markitdown, at upload), and a report's Markdown to PDF (WeasyPrint).

Both are plain code, not the agent: converting is the same work for every run, and a PDF is a rendering of the report
the agent saved, built on request, so it always matches the latest text.
"""

import io
from pathlib import PurePath

from markdown_it import MarkdownIt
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
        result = MarkItDown().convert_stream(io.BytesIO(data), stream_info=StreamInfo(extension=extension))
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
"""


def report_pdf(markdown: str) -> bytes:
    html = MarkdownIt("commonmark", {"html": False}).enable("table").render(markdown)
    document = f"<!doctype html><html><head><meta charset='utf-8'><style>{PDF_CSS}</style></head><body>{html}</body>"
    return HTML(string=document).write_pdf() or b""
