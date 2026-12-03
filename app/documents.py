"""Document generation: Word, PowerPoint, Excel, PDF and Markdown.

Each writer is imported lazily so the agent still runs when the optional
libraries are absent; the tool then explains what to install instead of dying.
"""

import csv
import io
import os
import re


def _missing(package: str, tool: str) -> str:
    return (f"ERROR: {tool} needs the '{package}' package. "
            f"Install it with `pip install {package}` and try again.")


def _blocks(markdown: str) -> list[tuple[str, str]]:
    """Split markdown-lite into (kind, text): h1, h2, bullet, para."""
    out = []
    for raw in (markdown or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            out.append(("blank", ""))
        elif line.startswith("### "):
            out.append(("h3", line[4:].strip()))
        elif line.startswith("## "):
            out.append(("h2", line[3:].strip()))
        elif line.startswith("# "):
            out.append(("h1", line[2:].strip()))
        elif re.match(r"^\s*[-*]\s+", line):
            out.append(("bullet", re.sub(r"^\s*[-*]\s+", "", line).strip()))
        elif re.match(r"^\s*\d+[.)]\s+", line):
            out.append(("bullet", re.sub(r"^\s*\d+[.)]\s+", "", line).strip()))
        else:
            out.append(("para", line.strip()))
    return out


def _inline(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"\1", re.sub(r"`(.+?)`", r"\1", text))


# --------------------------------------------------------------------- docx

def docx(path: str, title: str, markdown: str) -> str:
    try:
        from docx import Document
        from docx.shared import Pt
    except ImportError:
        return _missing("python-docx", "docx")
    document = Document()
    if title:
        document.add_heading(title, level=0)
    for kind, text in _blocks(markdown):
        if kind == "h1":
            document.add_heading(_inline(text), level=1)
        elif kind == "h2":
            document.add_heading(_inline(text), level=2)
        elif kind == "h3":
            document.add_heading(_inline(text), level=3)
        elif kind == "bullet":
            document.add_paragraph(_inline(text), style="List Bullet")
        elif kind == "para":
            paragraph = document.add_paragraph(_inline(text))
            paragraph.paragraph_format.space_after = Pt(6)
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    document.save(path)
    return f"saved docx to {path}"


# --------------------------------------------------------------------- pptx

def pptx(path: str, title: str, markdown: str) -> str:
    try:
        from pptx import Presentation
        from pptx.util import Inches
    except ImportError:
        return _missing("python-pptx", "pptx")
    deck = Presentation()
    deck.slide_width = Inches(13.333)
    deck.slide_height = Inches(7.5)
    layout = deck.slide_layouts[1]

    def new_slide(heading: str, bullets: list[str]) -> None:
        slide = deck.slides.add_slide(layout)
        slide.shapes.title.text = heading
        body = slide.placeholders[1].text_frame
        body.word_wrap = True
        first = True
        for bullet in bullets:
            if first:
                body.text = bullet
                first = False
            else:
                para = body.add_paragraph()
                para.text = bullet

    if title:
        cover = deck.slides.add_slide(deck.slide_layouts[0])
        cover.shapes.title.text = title
        if len(cover.placeholders) > 1:
            cover.placeholders[1].text = ""

    heading = "Overview"
    bullets: list[str] = []
    for kind, text in _blocks(markdown):
        if kind == "h1":
            if bullets or heading != "Overview":
                new_slide(heading, bullets)
            heading, bullets = _inline(text), []
        elif kind == "h2":
            if bullets:
                new_slide(heading, bullets)
            heading, bullets = _inline(text), []
        elif kind in ("bullet", "para", "h3") and text:
            bullets.append(_inline(text))
    if bullets or heading != "Overview":
        new_slide(heading, bullets)

    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    deck.save(path)
    return f"saved pptx to {path} ({len(deck.slides.__iter__.__self__._sldIdLst)} slides)"


# --------------------------------------------------------------------- xlsx

def xlsx(path: str, title: str, data) -> str:
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
    except ImportError:
        return _missing("openpyxl", "xlsx")

    rows: list[dict] = []
    if isinstance(data, str):
        reader = csv.DictReader(io.StringIO(data.strip()))
        rows = [dict(row) for row in reader]
    elif isinstance(data, list):
        rows = [row if isinstance(row, dict) else {"value": row} for row in data]

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = (title or "Sheet1")[:31] or "Sheet1"
    if rows:
        headers = list({key: None for row in rows for key in row}.keys())
        sheet.append(headers)
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for row in rows:
            sheet.append([row.get(header, "") for header in headers])
        for column in sheet.columns:
            width = max((len(str(cell.value or "")) for cell in column), default=10)
            sheet.column_dimensions[column[0].column_letter].width = min(max(width + 2, 10), 60)
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    workbook.save(path)
    return f"saved xlsx to {path} ({len(rows)} rows)"


# ---------------------------------------------------------------------- pdf

def pdf(path: str, title: str, markdown: str) -> str:
    try:
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    except ImportError:
        return _missing("reportlab", "pdf")

    styles = getSampleStyleSheet()
    story = []
    if title:
        story.append(Paragraph(_escape(title), styles["Title"]))
        story.append(Spacer(1, 12))
    for kind, text in _blocks(markdown):
        if not text:
            story.append(Spacer(1, 6))
        elif kind == "h1":
            story.append(Paragraph(_escape(text), styles["Heading1"]))
        elif kind == "h2":
            story.append(Paragraph(_escape(text), styles["Heading2"]))
        elif kind == "h3":
            story.append(Paragraph(_escape(text), styles["Heading3"]))
        elif kind == "bullet":
            story.append(Paragraph("&bull; " + _escape(text), styles["BodyText"]))
        else:
            story.append(Paragraph(_escape(text), styles["BodyText"]))
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    SimpleDocTemplate(path, pagesize=letter, title=title or "document").build(story)
    return f"saved pdf to {path}"


def _escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


# --------------------------------------------------------------------- html

def html(path: str, title: str, markdown: str) -> str:
    parts = []
    for kind, text in _blocks(markdown):
        if not text:
            continue
        if kind == "h1":
            parts.append(f"<h1>{_escape(_inline(text))}</h1>")
        elif kind == "h2":
            parts.append(f"<h2>{_escape(_inline(text))}</h2>")
        elif kind == "h3":
            parts.append(f"<h3>{_escape(_inline(text))}</h3>")
        elif kind == "bullet":
            parts.append(f"<li>{_escape(_inline(text))}</li>")
        else:
            parts.append(f"<p>{_escape(_inline(text))}</p>")
    body = re.sub(r"</li>\s*<li>", "</li><li>", "\n".join(parts))
    body = re.sub(r"(<li>.*?</li>)", r"<ul>\1</ul>", body, flags=re.S)
    page = (f"<!doctype html><html><head><meta charset='utf-8'><title>{_escape(title)}</title>"
            "<style>body{font:16px/1.6 system-ui,sans-serif;max-width:760px;margin:48px auto;"
            "padding:0 20px;color:#111}h1,h2,h3{line-height:1.25}ul{padding-left:22px}"
            "</style></head><body>"
            f"<h1>{_escape(title)}</h1>{body}</body></html>")
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w") as handle:
        handle.write(page)
    return f"saved html to {path}"


def create(path: str, title: str, markdown: str = "", data=None) -> str:
    extension = os.path.splitext(path)[1].lower()
    if extension == ".docx":
        return docx(path, title, markdown)
    if extension == ".pptx":
        return pptx(path, title, markdown)
    if extension == ".xlsx":
        return xlsx(path, title, data if data is not None else markdown)
    if extension == ".pdf":
        return pdf(path, title, markdown)
    if extension in (".html", ".htm"):
        return html(path, title, markdown)
    if extension in (".md", ".markdown", ".txt", ""):
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        with open(path, "w") as handle:
            handle.write((f"# {title}\n\n" if title else "") + (markdown or ""))
        return f"saved markdown to {path}"
    return f"ERROR: unsupported document type '{extension}'. Use .docx, .pptx, .xlsx, .pdf, .html or .md"
