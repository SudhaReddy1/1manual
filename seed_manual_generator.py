"""Seed Production Technology practical-manual helpers using the Google Gemini API directly."""
from __future__ import annotations
import os
import re
import time
from pathlib import Path
from typing import Iterable

import requests
from dotenv import load_dotenv

load_dotenv()


def _setting(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"


def _clean_model(name: str) -> str:
    """Accept 'gemini/gemini-2.5-flash' or 'models/gemini-2.5-flash' and return 'gemini-2.5-flash'."""
    name = name.strip()
    for prefix in ("gemini/", "models/"):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name


def _config(name: str, default=""):
    """Read a value from studio_config.py (if present and filled in)."""
    try:
        import studio_config
        return getattr(studio_config, name, default)
    except ImportError:
        return default


def _secret(name: str, default=None):
    """Read a value from Streamlit Secrets (used when the app is deployed online)."""
    try:
        import streamlit as st
        if name in st.secrets:
            return st.secrets[name]
    except Exception:
        pass
    return default


def get_router_settings():
    """Direct Google Gemini API settings. Precedence: Streamlit Secrets, then studio_config.py, then .env."""
    primary = _clean_model(str(_secret("GEMINI_MODEL", "") or "").strip()
                           or str(_config("GEMINI_MODEL", "")).strip() or _setting("GEMINI_MODEL", "gemini-2.5-flash"))
    sec_fb = _secret("GEMINI_MODEL_FALLBACKS", None)
    if sec_fb:
        cfg_fb = sec_fb.split(",") if isinstance(sec_fb, str) else list(sec_fb)
    else:
        cfg_fb = _config("GEMINI_MODEL_FALLBACKS", [])
        if isinstance(cfg_fb, str):
            cfg_fb = cfg_fb.split(",")
    env_fb = _setting("GEMINI_MODEL_FALLBACKS", "").split(",")
    fallbacks = [_clean_model(m) for m in (list(cfg_fb) or env_fb) if str(m).strip()]
    chain = [primary] + [m for m in fallbacks if m != primary]
    key = (str(_secret("GEMINI_API_KEY", "") or "").strip() or str(_config("GEMINI_API_KEY", "")).strip()
           or _setting("GEMINI_API_KEY") or _setting("GOOGLE_API_KEY"))
    return {"base_url": GEMINI_BASE_URL, "api_key": key, "model": primary, "model_chain": chain}


# Remembers which model produced the last successful answer (shown in the UI).
_last_used_model = ""


def get_last_used_model() -> str:
    return _last_used_model


_TRANSIENT = {408, 429, 500, 502, 503, 504}
_MODEL_PROBLEM = {400, 404}      # unknown or unsupported model name -> try next model
_MAX_RETRY_WAIT = 45             # seconds; longer waits move to the next model instead


def _retry_after_seconds(response) -> float:
    """Gemini reports the wait as retryDelay like '24s' (in the error details) or a Retry-After header."""
    m = re.search(r'"retryDelay"\s*:\s*"([\d.]+)s"', response.text or "")
    if m:
        return float(m.group(1))
    try:
        return float(response.headers.get("Retry-After", 5))
    except (TypeError, ValueError):
        return 5.0


def _call_with_fallback(messages, temperature=0.25, status_callback=None):
    """Try each model in the chain. Per model: one short wait-and-retry on transient errors,
    then move to the next model. Raises RuntimeError only if every model fails."""
    global _last_used_model
    cfg = get_router_settings()
    if not cfg["api_key"]:
        raise RuntimeError("Gemini API key is missing. Add GEMINI_API_KEY to the app Secrets (online) or paste it into studio_config.py (on your computer).")
    headers = {"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"}
    notify = status_callback or (lambda msg: None)
    failures = []

    for model in cfg["model_chain"]:
        for attempt in (1, 2):
            payload = {"model": model, "messages": messages, "temperature": temperature}
            try:
                response = requests.post(f"{cfg['base_url']}/chat/completions", headers=headers,
                                         json=payload, timeout=(20, 240))
            except requests.exceptions.ConnectionError:
                raise RuntimeError("Could not reach the Gemini API. Check your internet connection and try again.")
            except requests.exceptions.Timeout:
                failures.append(f"{model}: timed out")
                notify(f"{model} timed out. Trying next model...")
                break

            if response.ok:
                try:
                    text = response.json()["choices"][0]["message"]["content"].strip()
                except (KeyError, IndexError, TypeError, ValueError, AttributeError):
                    failures.append(f"{model}: unexpected response")
                    break
                if text:
                    _last_used_model = model
                    return text
                failures.append(f"{model}: empty response")
                break

            code = response.status_code
            if code in (401, 403):
                raise RuntimeError(f"Gemini rejected the API key (HTTP {code}). Check the key in studio_config.py.")
            if code in _TRANSIENT:
                wait = _retry_after_seconds(response)
                if attempt == 1 and wait <= _MAX_RETRY_WAIT:
                    notify(f"{model} busy (HTTP {code}). Retrying in {int(wait) + 1}s...")
                    time.sleep(wait + 1)
                    continue
                failures.append(f"{model}: HTTP {code}")
                notify(f"{model} unavailable (HTTP {code}). Trying next model...")
                break
            if code in _MODEL_PROBLEM:
                failures.append(f"{model}: HTTP {code} {response.text[:150]}")
                notify(f"{model} not usable (HTTP {code}). Trying next model...")
                break
            raise RuntimeError(f"Gemini API returned HTTP {code}: {response.text[:1500]}")

    raise RuntimeError("All models in the fallback chain failed:\n- " + "\n- ".join(failures))


last_extract_report: dict = {}
_OCR_MIN_CHARS = 150      # pages with less text than this are checked as images
_OCR_MAX_PAGES = 40       # safety cap per PDF (each page is one Gemini call)


def _render_page_jpeg(pdf, index: int):
    """Render one page. Returns (jpeg_bytes, is_blank) or (None, False) if rendering is unavailable."""
    import io
    page = pdf[index]
    img = page.render(scale=1.6).to_pil().convert("L")
    small = img.resize((max(1, img.width // 6), max(1, img.height // 6)))
    dark = sum(1 for px in small.getdata() if px < 200) / max(1, small.width * small.height)
    if dark < 0.003:
        return None, True
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return buf.getvalue(), False


def _read_page_image(jpeg: bytes, status_callback=None) -> str:
    import base64
    b64 = base64.b64encode(jpeg).decode()
    prompt = ("This is one page of a course practical manual. Transcribe ALL text on it exactly. "
              "Write tables as rows with ' | ' between columns. For diagrams or drawings, describe them in words "
              "and copy every label, number, ratio and distance. Do not add anything that is not on the page. "
              "If the page has no real content, reply with exactly: BLANK")
    msg = [{"role": "user", "content": [
        {"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}]}]
    return _call_with_fallback(msg, temperature=0.0, status_callback=status_callback)


def extract_pdf_text(pdf_bytes: bytes, read_images: bool = True, status_callback=None) -> tuple[str, int]:
    """Extract text from a PDF. Pages with little or no text (scans, pictures of tables, diagrams) are
    rendered and read by Gemini, so their content is not silently lost. Blank pages are skipped.
    Details of what happened are left in `last_extract_report`."""
    from pypdf import PdfReader
    import io
    reader = PdfReader(io.BytesIO(pdf_bytes))
    pages, low = {}, []
    for i, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").strip()
        if text:
            pages[i] = text
        if len(text) < _OCR_MIN_CHARS:
            low.append(i)
    report = {"low_text_pages": low, "read_from_image": [], "blank": [], "failed": [], "note": ""}
    if low and read_images and get_router_settings()["api_key"]:
        try:
            import pypdfium2 as pdfium
            pdf = pdfium.PdfDocument(pdf_bytes)
        except Exception as exc:
            pdf = None
            report["note"] = f"Image pages not read (pypdfium2 unavailable: {exc})"
        if pdf is not None:
            done = 0
            for i in low:
                try:
                    jpeg, blank = _render_page_jpeg(pdf, i - 1)
                except Exception:
                    report["failed"].append(i)
                    continue
                if blank:
                    report["blank"].append(i)
                    continue
                if done >= _OCR_MAX_PAGES:
                    report["failed"].append(i)
                    continue
                done += 1
                if status_callback:
                    status_callback(f"Reading page {i} as an image...")
                try:
                    got = _read_page_image(jpeg, status_callback).strip()
                except Exception:
                    report["failed"].append(i)
                    continue
                if got and got.upper() != "BLANK":
                    pages[i] = (pages.get(i, "") + "\n[Read from page image]\n" + got).strip()
                    report["read_from_image"].append(i)
                else:
                    report["blank"].append(i)
    elif low and not report["note"]:
        report["note"] = "Image pages not read (no Gemini key)." if read_images else ""
    if not report["note"] and report["failed"]:
        report["note"] = "Some image pages could not be read: " + ", ".join(map(str, report["failed"]))
    global last_extract_report
    last_extract_report = report
    text = "\n".join(f"\n[PAGE {i}]\n{pages[i]}" for i in sorted(pages))
    return text.strip(), len(reader.pages)


def relevant_source_excerpt(source_text: str, title: str, max_chars: int = 36000) -> str:
    """Select likely relevant source paragraphs without silently rewriting them."""
    if len(source_text) <= max_chars:
        return source_text
    terms = {w.lower() for w in re.findall(r"[A-Za-z]{4,}", title)}
    paras = [p.strip() for p in re.split(r"\n\s*\n", source_text) if p.strip()]
    scored = []
    for idx, para in enumerate(paras):
        words = set(re.findall(r"[a-z]{4,}", para.lower()))
        score = len(terms & words)
        if score:
            scored.append((score, idx, para))
    selected = [p for _, _, p in sorted(scored, key=lambda x: (-x[0], x[1]))]
    if not selected:
        selected = paras[:]
    out, used = [], 0
    for para in selected:
        if used + len(para) > max_chars:
            continue
        out.append(para)
        used += len(para)
    return "\n\n".join(out) or source_text[:max_chars]


def generate_practical(title: str, source_excerpt: str, extra_instructions: str = "",
                       status_callback=None, principle_text: str = "") -> str:
    system = (
        "You are an academic exercise-manual editor for first-year B.Sc. Agriculture students. "
        "Write formal, clear, student-facing English. The students are beginners. "
        "Treat the supplied university manual as the controlling source; other labelled sources "
        "(for example ICAR training manuals or approved websites) are supplementary, and where they "
        "disagree with the university manual you follow the manual and note the difference. "
        "Preserve terminology, technical details, sequence, and stated standards from the source. "
        "Do not invent official values, isolation distances, seed rates, certification limits, "
        "chemicals, or procedures. If a needed detail is absent or unclear, write "
        "[TEACHER TO VERIFY] rather than guessing. Safety-sensitive work must require teacher "
        "supervision. Do not claim that a proposed activity is an approved university practical."
    )
    user = f"""Prepare one student exercise sheet for: {title}

OUTPUT RULES (follow strictly)
- The document exporter already prints: Date (top right), EXERCISE - N, and the full title.
  Therefore do NOT print any of these again: "Date:", "EXERCISE -", "PRACTICAL -",
  "Exercise:", "Practical Worksheet:", course code, or a second copy of the title.
- Start the body directly with: 1. The Seed Production Puzzle
- Do NOT include: Hook label, Mistake-check/troubleshooting, Optional challenge / Mystery Specimen,
  Teacher verification notes, Facilitator's Guide, or Interpretation and Result.
- Do NOT use markdown bold with asterisks (**text**). Write plain text.
- Do NOT write long runs of underscores. For student writing room use only:
  [WRITING SPACE: 6 lines]
  Never paste hundreds of underscore characters.

CONTENT FROM THE SOURCE (most important)
- Principle / Essential Background must carry across essentially ALL substantive content from the
  source extracts for this topic: introduction, definitions, parts of the flower (calyx, corolla,
  androecium, gynoecium, etc.), pollination types and crop examples, anthesis, dehiscence,
  isolation, bagging, and any other technical points present in the source.
- Prefer the source manual's own sentence form and order for definitions and explanations.
  Do not rewrite definitions into a different style. If two sentences repeat the same point, keep
  only one.
- Do NOT generalise or shrink the Principle into a short bullet list of keywords. Students need the
  full idea as in the old practical.
- Questions During Activity: include ALL questions that already appear in the source practical for
  this topic (clarity edits only; do not drop any). Add a drawing/labelling question if the source
  asks for a neat labelled diagram.
- Preparation before class: only concrete student actions; no missing handouts/tables.
- Materials: standard lab items only. Prefer Stereomicroscope. Do NOT write "if available".
- Observation tables: real markdown table with header and 3–5 empty data rows.
- Sketching: use [FIGURE SPACE: short caption] and "Labels required: ...".
- Post-Practical Reflection: 2–3 short prompts only, then [WRITING SPACE: 6 lines].
- Keep common Indian crops from the source.
- A complete student sheet of about 4–6 printed pages is acceptable when the source is rich.

REQUIRED STRUCTURE (use these numbered headings in this order; no extra title above them)
1. The Seed Production Puzzle
2. Session Outcomes
3. Preparation Before Class
4. Principle / Essential Background
5. Materials and Equipment
6. Safety Precautions
7. Procedure
8. Observation Table
9. Sketching and Labeling
10. Questions During Activity
11. Application in Seed Production
    (include a short "Remember in the field" list)
12. Post-Practical Reflection

SOURCE EXTRACTS (each block is labelled with the document it came from — use these fully for section 4):
{source_excerpt}

Additional instructor instructions:
{extra_instructions or 'None supplied.'}

If the source extract does not contain enough information for a technical procedure, identify the
gap instead of filling it with an unsupported procedure."""
    if principle_text.strip():
        user += "\n\n" + _principle_instructions(principle_text)
    content = _call_with_fallback(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        temperature=0.25, status_callback=status_callback)
    if principle_text.strip():
        content = apply_principle(content, principle_text)
    return content


PRINCIPLE_MARK = "[[PRINCIPLE_TEXT]]"


def _principle_instructions(principle_text: str) -> str:
    return (
        "USER-SUPPLIED PRINCIPLE TEXT (this OVERRIDES the earlier rules for section 4)\n"
        "The instructor has written the Principle / Essential Background section. The system will insert it into\n"
        "the sheet exactly as written. Therefore:\n"
        f"- Under the heading \"4. Principle / Essential Background\" write ONLY this single line: {PRINCIPLE_MARK}\n"
        "  Do not write, summarise, rephrase or add any other background text in section 4.\n"
        "- Write all other sections so that they agree with the supplied text and do not repeat it.\n"
        "- Then check the supplied text against the source extracts. Report ONLY SERIOUS discrepancies: factual errors,\n"
        "  statements that contradict the source manual, wrong numbers or standards, or safety problems.\n"
        "  Ignore wording, style, order, and minor differences or omissions.\n"
        "- Put the result at the very end of your answer, after section 12, in exactly this form:\n"
        "[[DISCREPANCY_CHECK]]\n"
        "- one short bullet per serious problem, saying what the supplied text says and what the source says\n"
        "(or the single word NONE if there is no serious problem)\n"
        "[[/DISCREPANCY_CHECK]]\n\n"
        "THE SUPPLIED PRINCIPLE TEXT (for your checking only; do not copy it into the sheet):\n"
        '\"\"\"\n' + principle_text.strip() + '\n\"\"\"')


def apply_principle(content: str, principle_text: str) -> str:
    """Put the instructor's text into section 4 exactly as written; turn any serious discrepancy the model
    found into [TEACHER TO VERIFY: ...] lines placed after it. The text itself is never altered."""
    check = ""
    m = re.search(r"\[\[DISCREPANCY_CHECK\]\](.*?)\[\[/DISCREPANCY_CHECK\]\]", content, flags=re.S)
    if m:
        check = m.group(1)
        content = content.replace(m.group(0), "")
    content = re.sub(r"\[\[DISCREPANCY_CHECK\]\].*", "", content, flags=re.S).rstrip()   # unclosed block
    items = []
    for ln in check.splitlines():
        ln = re.sub(r"^[\s\-\*\u2022\d.)]+", "", ln).strip()
        if ln and ln.upper().strip(" .") != "NONE":
            items.append(ln)
    block = principle_text.strip()
    if items:
        block += "\n\n" + "\n".join(f"[TEACHER TO VERIFY: {i}]" for i in items)
    if PRINCIPLE_MARK in content:
        before, after = content.split(PRINCIPLE_MARK, 1)
        return before + block + after
    # The model ignored the placeholder: replace whatever it wrote in section 4 (or add the section).
    h4 = re.search(r"(?im)^[ \t]*(?:#+[ \t]*)?4\.[ \t]*Principle[^\n]*\n", content)
    if h4:
        h5 = re.search(r"(?im)^[ \t]*(?:#+[ \t]*)?5\.[ \t]*Materials", content[h4.end():])
        end = h4.end() + h5.start() if h5 else h4.end()
        return content[: h4.end()] + block + "\n\n" + content[end:]
    return content + "\n\n4. Principle / Essential Background\n" + block


def export_manual_docx(practicals: Iterable[tuple[str, str]], course_code: str = "26AGSE003") -> bytes:
    """Export exercises in a formal lab-manual layout (bordered page, Times New Roman,
    centred EXERCISE heading, date on the right) similar to traditional practical sheets."""
    from docx import Document
    from docx.shared import Inches, Pt, Twips
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
    from docx.oxml.ns import qn, nsmap
    from docx.oxml import OxmlElement
    import io

    def _set_run_font(run, size_pt=12, bold=False, underline=False):
        run.bold = bold
        run.underline = underline
        run.font.name = "Times New Roman"
        run.font.size = Pt(size_pt)
        r = run._element
        rPr = r.get_or_add_rPr()
        rFonts = rPr.find(qn("w:rFonts"))
        if rFonts is None:
            rFonts = OxmlElement("w:rFonts")
            rPr.insert(0, rFonts)
        rFonts.set(qn("w:ascii"), "Times New Roman")
        rFonts.set(qn("w:hAnsi"), "Times New Roman")
        rFonts.set(qn("w:cs"), "Times New Roman")

    def _add_page_border(section):
        """Single black page border, matching traditional practical sheets."""
        sectPr = section._sectPr
        pgBorders = OxmlElement("w:pgBorders")
        pgBorders.set(qn("w:offsetFrom"), "page")
        for edge in ("top", "left", "bottom", "right"):
            el = OxmlElement(f"w:{edge}")
            el.set(qn("w:val"), "single")
            el.set(qn("w:sz"), "12")       # 1/8 pt units → ~0.75 pt line
            el.set(qn("w:space"), "24")    # distance from page edge
            el.set(qn("w:color"), "000000")
            pgBorders.append(el)
        sectPr.append(pgBorders)

    def _add_figure_space(doc, caption: str):
        """Bordered blank box for pasting a figure or student sketch later."""
        table = doc.add_table(rows=1, cols=1)
        table.autofit = False
        cell = table.cell(0, 0)
        cell.width = Inches(5.8)
        tc = cell._tc
        tcPr = tc.get_or_add_tcPr()
        tcBorders = OxmlElement("w:tcBorders")
        for edge in ("top", "left", "bottom", "right"):
            el = OxmlElement(f"w:{edge}")
            el.set(qn("w:val"), "single")
            el.set(qn("w:sz"), "12")
            el.set(qn("w:color"), "000000")
            tcBorders.append(el)
        tcPr.append(tcBorders)
        p = cell.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = p.add_run(caption or "Figure space (paste image or student sketch here)")
        _set_run_font(run, size_pt=10, bold=False)
        run.italic = True
        for _ in range(8):
            cell.add_paragraph("")
        doc.add_paragraph("")

    def _centred_para(doc, text, size_pt=14, bold=True, underline=True, space_after=6):
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_after = Pt(space_after)
        p.paragraph_format.space_before = Pt(0)
        run = p.add_run(text)
        _set_run_font(run, size_pt=size_pt, bold=bold, underline=underline)
        return p

    def _body_para(doc, text, bold=False, first_line_indent=False):
        # Collapse runaway underscores from older model outputs
        if re.fullmatch(r"_+", text) or text.count("_") > 40:
            return _add_writing_space(doc, lines=6)
        text = re.sub(r"_{10,}", "", text).strip()
        if not text:
            return None
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        p.paragraph_format.space_after = Pt(6)
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.line_spacing_rule = WD_LINE_SPACING.SINGLE
        if first_line_indent:
            p.paragraph_format.first_line_indent = Inches(0.25)
        # Strip residual **bold** markers; keep the words
        parts = re.split(r"(\*\*[^*]+\*\*)", text)
        for part in parts:
            if part.startswith("**") and part.endswith("**"):
                run = p.add_run(part[2:-2])
                _set_run_font(run, size_pt=12, bold=True)
            else:
                clean = part.replace("`", "").replace("**", "")
                if clean:
                    run = p.add_run(clean)
                    _set_run_font(run, size_pt=12, bold=bold)
        return p

    def _add_writing_space(doc, lines: int = 6):
        """Ruled blank area for student answers (never hundreds of underscores)."""
        lines = max(3, min(int(lines), 18))  # half page ≈ 14–18 lines
        table = doc.add_table(rows=1, cols=1)
        table.autofit = False
        cell = table.cell(0, 0)
        cell.width = Inches(6.2)
        tc = cell._tc
        tcPr = tc.get_or_add_tcPr()
        tcBorders = OxmlElement("w:tcBorders")
        for edge in ("top", "left", "bottom", "right"):
            el = OxmlElement(f"w:{edge}")
            el.set(qn("w:val"), "single")
            el.set(qn("w:sz"), "8")
            el.set(qn("w:color"), "808080")
            tcBorders.append(el)
        tcPr.append(tcBorders)
        # First paragraph is empty; add ruled-feel blank lines
        for _ in range(lines):
            cell.add_paragraph("")
        doc.add_paragraph("")
        return table

    def _add_markdown_table(doc, rows: list[list[str]]):
        """Turn a list of cell-rows into a real Word table."""
        if not rows:
            return
        ncols = max(len(r) for r in rows)
        table = doc.add_table(rows=len(rows), cols=ncols)
        table.style = "Table Grid"
        for ri, row in enumerate(rows):
            for ci in range(ncols):
                cell = table.cell(ri, ci)
                text = (row[ci] if ci < len(row) else "").strip()
                cell.text = ""
                p = cell.paragraphs[0]
                run = p.add_run(text)
                _set_run_font(run, size_pt=11, bold=(ri == 0))
        doc.add_paragraph("")

    def _parse_md_table_block(lines, start_idx):
        """Collect consecutive markdown table lines starting at start_idx. Returns (rows, next_idx)."""
        rows = []
        i = start_idx
        while i < len(lines):
            ln = lines[i].strip()
            if not ln.startswith("|"):
                break
            # Skip separator rows like | :--- | :--- |
            if re.match(r"^\|[\s:\-|]+\|$", ln):
                i += 1
                continue
            cells = [c.strip() for c in ln.strip("|").split("|")]
            rows.append(cells)
            i += 1
        return rows, i

    doc = Document()
    sec = doc.sections[0]
    sec.page_width = Inches(8.27)
    sec.page_height = Inches(11.69)
    sec.top_margin = Inches(0.7)
    sec.bottom_margin = Inches(0.7)
    sec.left_margin = Inches(0.75)
    sec.right_margin = Inches(0.75)
    _add_page_border(sec)

    normal = doc.styles["Normal"]
    normal.font.name = "Times New Roman"
    normal.font.size = Pt(12)
    for style_name in ("Title", "Heading 1", "Heading 2", "Heading 3"):
        try:
            doc.styles[style_name].font.name = "Times New Roman"
        except KeyError:
            pass
    doc.styles["Heading 1"].font.size = Pt(13)
    doc.styles["Heading 2"].font.size = Pt(12)

    # Cover page
    for _ in range(4):
        doc.add_paragraph("")
    _centred_para(doc, "PRACTICAL MANUAL", size_pt=18, bold=True, underline=False, space_after=8)
    _centred_para(doc, "SEED PRODUCTION TECHNOLOGY", size_pt=16, bold=True, underline=False, space_after=16)
    _centred_para(doc, f"Course Code: {course_code}", size_pt=12, bold=False, underline=False, space_after=4)
    _centred_para(doc, "B.Sc. Agriculture – First Year", size_pt=12, bold=False, underline=False, space_after=4)

    for i, (title, content) in enumerate(practicals, start=1):
        doc.add_page_break()

        date_p = doc.add_paragraph()
        date_p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        date_p.paragraph_format.space_after = Pt(10)
        run = date_p.add_run("Date: ______________")
        _set_run_font(run, size_pt=12, bold=False)

        _centred_para(doc, f"EXERCISE - {i}", size_pt=14, bold=True, underline=True, space_after=6)
        _centred_para(doc, title.upper(), size_pt=13, bold=True, underline=True, space_after=14)

        lines = content.splitlines()
        idx = 0
        while idx < len(lines):
            raw = lines[idx]
            line = raw.strip()
            if not line:
                idx += 1
                continue

            # Skip duplicate headers the model sometimes re-prints
            if re.match(r"^Date:\s*", line, flags=re.I):
                idx += 1
                continue
            if re.match(r"^(EXERCISE|PRACTICAL)(\s+WORKSHEET)?\s*[-:]?\s*\d*", line, flags=re.I):
                idx += 1
                continue
            if re.match(r"^Exercise\s*:\s*", line, flags=re.I):
                idx += 1
                continue
            if line.upper() == title.upper():
                idx += 1
                continue
            # Drop "if available" microscope lines the user does not want
            if re.search(r"dissecting\s+microscope.*if available", line, flags=re.I):
                idx += 1
                continue

            # Writing-space markers
            ws = re.match(r"^\[WRITING SPACE:\s*(.+?)\]\s*$", line, flags=re.I)
            if ws:
                spec = ws.group(1).strip().lower()
                nlines = 14 if "half" in spec else 6
                mnum = re.search(r"(\d+)", spec)
                if mnum and "half" not in spec:
                    nlines = int(mnum.group(1))
                _add_writing_space(doc, lines=nlines)
                idx += 1
                continue

            fig = re.match(r"^\[FIGURE SPACE:\s*(.+?)\]\s*$", line, flags=re.I)
            if fig:
                _add_figure_space(doc, fig.group(1).strip())
                idx += 1
                continue

            # Markdown table block
            if line.startswith("|"):
                rows, next_idx = _parse_md_table_block(lines, idx)
                if rows:
                    _add_markdown_table(doc, rows)
                idx = next_idx
                continue

            # Headings
            if line.startswith("### "):
                p = doc.add_paragraph()
                p.paragraph_format.space_before = Pt(10)
                p.paragraph_format.space_after = Pt(4)
                run = p.add_run(line[4:].replace("**", "").upper())
                _set_run_font(run, size_pt=12, bold=True)
                idx += 1
                continue
            if line.startswith("## "):
                p = doc.add_paragraph()
                p.paragraph_format.space_before = Pt(10)
                p.paragraph_format.space_after = Pt(4)
                run = p.add_run(line[3:].replace("**", "").upper())
                _set_run_font(run, size_pt=12, bold=True)
                idx += 1
                continue
            if line.startswith("# "):
                p = doc.add_paragraph()
                p.paragraph_format.space_before = Pt(10)
                p.paragraph_format.space_after = Pt(4)
                run = p.add_run(line[2:].replace("**", "").upper())
                _set_run_font(run, size_pt=12, bold=True)
                idx += 1
                continue

            m_sec = re.match(
                r"^(\d{1,2})\.\s+(The Seed Production Puzzle|Session Outcomes|"
                r"Preparation Before Class|Principle.*|Materials.*|Safety.*|"
                r"Procedure|Observation Table|Sketching.*|Questions.*|"
                r"Interpretation.*|Application.*|Post-Practical Reflection)\s*$",
                line, flags=re.I)
            if m_sec:
                p = doc.add_paragraph()
                p.paragraph_format.space_before = Pt(10)
                p.paragraph_format.space_after = Pt(4)
                run = p.add_run(line.replace("**", "").upper())
                _set_run_font(run, size_pt=12, bold=True)
                idx += 1
                continue

            if re.match(r"^[-*•]\s+", line):
                text = re.sub(r"^[-*•]\s+", "", line).replace("**", "").replace("`", "")
                p = doc.add_paragraph(style="List Bullet")
                p.paragraph_format.space_after = Pt(3)
                run = p.add_run(text)
                _set_run_font(run, size_pt=12)
                idx += 1
                continue

            if re.match(r"^\d+[.)]\s+", line):
                text = re.sub(r"^\d+[.)]\s+", "", line).replace("**", "").replace("`", "")
                p = doc.add_paragraph(style="List Number")
                p.paragraph_format.space_after = Pt(4)
                m = re.match(r"^([^:]{1,60}):\s*(.*)$", text)
                if m:
                    run1 = p.add_run(m.group(1) + ": ")
                    _set_run_font(run1, size_pt=12, bold=True)
                    run2 = p.add_run(m.group(2))
                    _set_run_font(run2, size_pt=12, bold=False)
                else:
                    run = p.add_run(text)
                    _set_run_font(run, size_pt=12)
                idx += 1
                continue

            # Long underscore-only line → writing space
            if re.fullmatch(r"[_\s]{10,}", line) or line.count("_") > 40:
                _add_writing_space(doc, lines=6)
                idx += 1
                continue

            _body_para(doc, line)
            idx += 1

    output = io.BytesIO()
    doc.save(output)
    return output.getvalue()


# ---------------------------------------------------------------------------
# Batch generation: one instruction set applied to many practicals.
# ---------------------------------------------------------------------------
def generate_batch(titles: list[str], source_text: str, instructions: str = "",
                   per_practical_notes: dict[str, str] | None = None,
                   skip_titles: Iterable[str] = (), status_callback=None,
                   progress_callback=None, result_callback=None, pause_seconds: float = 2.0,
                   excerpt_builder=None, directives: dict[str, str] | None = None,
                   principle_texts: dict[str, str] | None = None) -> dict:
    """Generate several practicals with shared instructions.
    - per_practical_notes: optional extra note per title, added after the shared instructions.
    - skip_titles: titles already done (so a resumed batch does not repeat them).
    - result_callback(title, content): called after each success; use it to save immediately.
    - progress_callback(done, total, title): for a progress bar.
    A failed practical is recorded and the batch continues. Returns {"done": {...}, "failed": {...}}."""
    skip = set(skip_titles)
    todo = [t for t in titles if t not in skip]
    notes = per_practical_notes or {}
    done, failed = {}, {}
    for i, title in enumerate(todo, start=1):
        if progress_callback:
            progress_callback(i - 1, len(todo), title)
        extra = instructions.strip()
        if (directives or {}).get(title, "").strip():
            extra += f"\n\n{directives[title].strip()}"
        if notes.get(title, "").strip():
            extra += f"\n\nExtra note for this practical only:\n{notes[title].strip()}"
        try:
            excerpt = excerpt_builder(title) if excerpt_builder else relevant_source_excerpt(source_text, title)
            content = generate_practical(title, excerpt, extra, status_callback=status_callback,
                                        principle_text=(principle_texts or {}).get(title, ""))
            done[title] = content
            if result_callback:
                result_callback(title, content)
        except RuntimeError as exc:
            failed[title] = str(exc)
            if "Could not reach" in str(exc) or "API key" in str(exc):
                break                      # no point continuing; every call will fail the same way
        if i < len(todo):
            time.sleep(pause_seconds)
    if progress_callback:
        progress_callback(len(todo), len(todo), "")
    return {"done": done, "failed": failed}


# ---------------------------------------------------------------------------
# Source library: several documents/websites, coverage check, and combined excerpts.
# A "source" is a dict: {"name", "kind": "pdf"|"url", "url", "text", "pages", "primary": bool}
# ---------------------------------------------------------------------------
import math
from html.parser import HTMLParser
from urllib.parse import urlparse, urljoin

_STOP = set("""study studies of in and the for from into with to on by its their or a an at as vs
including include use using used type types method methods practice practices handling preparation operation
plant plants crop crops exp visit""".split())
STRONG, MEDIUM = 0.60, 0.40          # share of a title's distinctive terms found in one text chunk


def _stem(w: str) -> str:
    for suf in ("ation", "ing", "ed", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            w = w[: -len(suf)]
            break
    if len(w) > 4 and w.endswith("e"):
        w = w[:-1]
    return re.sub(r"(.)\1", r"\1", w)          # roguing/rogueing, detasseling/detasselling match


def _terms(text: str) -> list[str]:
    return [_stem(w) for w in re.findall(r"[a-z]{3,}", text.lower()) if w not in _STOP]


def chunk_source(text: str, size: int = 1800) -> list[tuple[str, str]]:
    """Split a source into (label, text) chunks: one per PDF page, or ~size-character blocks."""
    parts = re.split(r"\n\[PAGE (\d+)\]\n", text)
    if len(parts) > 2:
        return [(f"p.{parts[i]}", parts[i + 1]) for i in range(1, len(parts) - 1, 2) if parts[i + 1].strip()]
    chunks, buf, n = [], "", 1
    for para in re.split(r"\n\s*\n", text):
        if buf and len(buf) + len(para) > size:
            chunks.append((f"part {n}", buf)); n += 1; buf = ""
        buf += para + "\n\n"
    if buf.strip():
        chunks.append((f"part {n}", buf))
    return chunks


def _index(sources):
    """Chunk every source and compute how common each term is (so common words like 'seed' count little)."""
    chunks, df = [], {}
    for si, src in enumerate(sources):
        for label, text in chunk_source(src["text"]):
            ts = set(_terms(text))
            chunks.append((si, label, text, ts))
            for t in ts:
                df[t] = df.get(t, 0) + 1
    n = max(len(chunks), 1)
    idf = lambda t: math.log((n + 1) / (df.get(t, 0) + 1)) + 1
    return chunks, df, idf


def analyze_coverage(sources: list[dict], titles: list[str]) -> list[dict]:
    """Keyword-based guide to which practicals the source library covers. Not a substitute for reading."""
    chunks, df, idf = _index(sources)
    report = []
    for title in titles:
        shown = {}
        for w in re.findall(r"[A-Za-z]{3,}", title):
            if w.lower() not in _STOP:
                shown.setdefault(_stem(w.lower()), w.lower())
        weights = {t: idf(t) for t in shown}
        total = sum(weights.values()) or 1.0
        scored = []
        for si, label, _text, ts in chunks:
            frac = sum(w for t, w in weights.items() if t in ts) / total
            if frac >= 0.25:
                scored.append((frac, si, label))
        scored.sort(reverse=True)
        strong = sum(1 for f, *_ in scored if f >= STRONG)
        medium = sum(1 for f, *_ in scored if f >= MEDIUM)
        top = scored[0][0] if scored else 0.0
        status = "covered" if strong >= 2 else "partial" if (strong == 1 or medium >= 2 or top >= 0.5) else "not covered"
        per_source = {}
        for f, si, label in scored[:8]:
            per_source.setdefault(sources[si]["name"], []).append(label)
        best = max(per_source, key=lambda k: len(per_source[k])) if per_source else ""
        report.append({"title": title, "status": status, "score": round(scored[0][0], 2) if scored else 0.0,
                       "best_source": best,
                       "where": "; ".join(f"{n}: {', '.join(l[:4])}" for n, l in per_source.items()),
                       "missing_terms": [shown[t] for t in shown if df.get(t, 0) == 0]})
    return report


def gap_list_text(report: list[dict]) -> str:
    lines = []
    for status, heading in (("not covered", "NOT COVERED by the uploaded material"),
                            ("partial", "PARTLY COVERED (check before generating)")):
        rows = [(i, r) for i, r in enumerate(report, 1) if r["status"] == status]
        if rows:
            lines.append(f"{heading}: {len(rows)}")
            for i, r in rows:
                miss = f"  [terms not found anywhere: {', '.join(r['missing_terms'])}]" if r["missing_terms"] else ""
                lines.append(f"  {i}. {r['title']}{miss}")
            lines.append("")
    return "\n".join(lines).strip() or "All practicals appear to be covered."


def build_multi_excerpt(sources: list[dict], title: str, max_chars: int = 36000) -> str:
    """Best-matching chunks for one practical, drawn from every chosen source and labelled by origin.
    The controlling (university) source gets about 60 % of the space."""
    if not sources:
        return ""
    chunks, df, idf = _index(sources)
    weights = {_stem(w.lower()): 1 for w in re.findall(r"[A-Za-z]{3,}", title) if w.lower() not in _STOP}
    weights = {t: idf(t) for t in weights}
    total = sum(weights.values()) or 1.0
    best = {si: [] for si in range(len(sources))}
    for order, (si, label, text, ts) in enumerate(chunks):
        frac = sum(w for t, w in weights.items() if t in ts) / total
        if frac >= 0.25:
            best[si].append((frac, order, label, text))
    active = [si for si in best if best[si]]
    primary = [si for si in active if sources[si].get("primary")]
    others = [si for si in active if si not in primary]
    out = []
    for si in active:
        if primary and others:
            share = 0.6 / len(primary) if si in primary else 0.4 / len(others)
        else:
            share = 1 / len(active)
        budget, used, picked = int(max_chars * share), 0, []
        for frac, order, label, text in sorted(best[si], reverse=True):
            if used + len(text) > budget:
                continue
            picked.append((order, label, text)); used += len(text)
        for order, label, text in sorted(picked):
            out.append(f"[SOURCE: {sources[si]['name']} - {label}]\n{text.strip()}")
    return "\n\n".join(out)


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "nav", "header", "footer", "noscript", "svg", "form"}

    def __init__(self):
        super().__init__()
        self.parts, self._skip, self.title = [], 0, ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        if tag == "title":
            self._in_title = True
        if tag in ("p", "br", "li", "tr", "h1", "h2", "h3", "h4", "div"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data.strip()
        elif not self._skip and data.strip():
            self.parts.append(data)


def _allowed_domains() -> list[str]:
    cfg = _config("ALLOWED_SOURCE_DOMAINS", [])
    return [d.lower().lstrip(".") for d in (cfg or [
        "icar.org.in", "icar.gov.in", "seedtest.org", "seednet.gov.in", "agricoop.nic.in",
        "agricoop.gov.in", "dac.gov.in"])]


def fetch_url_source(url: str, max_bytes: int = 25_000_000) -> dict:
    """Download a page or PDF, but only from the approved domains (checked again on every redirect)."""
    allowed = _allowed_domains()
    current = url.strip()
    for _ in range(4):
        u = urlparse(current)
        host = (u.hostname or "").lower()
        if u.scheme not in ("http", "https") or not host:
            raise ValueError("Please enter a full web address starting with http:// or https://")
        if not any(host == d or host.endswith("." + d) for d in allowed):
            raise ValueError(f"{host} is not on the approved list. Approved: {', '.join(allowed)}. "
                             "Add the domain to ALLOWED_SOURCE_DOMAINS in studio_config.py if you trust it.")
        r = requests.get(current, timeout=(10, 60), allow_redirects=False,
                         headers={"User-Agent": "Mozilla/5.0 (SeedManualStudio)"})
        if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
            current = urljoin(current, r.headers.get("Location", ""))
            continue
        break
    else:
        raise ValueError("Too many redirects.")
    if not r.ok:
        raise ValueError(f"The website returned HTTP {r.status_code}.")
    data = r.content
    if len(data) > max_bytes:
        raise ValueError("That file is too large (over 25 MB).")
    ctype = r.headers.get("Content-Type", "").lower()
    if "pdf" in ctype or data[:4] == b"%PDF" or current.lower().endswith(".pdf"):
        text, pages = extract_pdf_text(data)
        name = Path(urlparse(current).path).name or host
    else:
        ex = _TextExtractor()
        ex.feed(r.text)
        text = re.sub(r"\n\s*\n+", "\n\n", "".join(ex.parts)).strip()
        pages, name = 0, ex.title or host
    if not text:
        raise ValueError("No readable text found at that address (it may be a scanned PDF or need a login).")
    return {"name": f"{name[:70]} ({host})", "kind": "url", "url": current, "text": text,
            "pages": pages, "primary": False}


# ---------------------------------------------------------------------------
# Old-manual map: find each old practical inside the old manual, then build a new
# practical from the old practical number(s) you name (single or merged).
# ---------------------------------------------------------------------------
import bisect

_HEAD = re.compile(r"(?im)^[ \t]*(?:exercise|practical|experiment|exp|ex)\b\.?[ \t]*(?:no\.?)?[ \t]*[-\u2013\u2014:.]?[ \t]*(\d{1,2})\b[^\n]{0,110}$")
_HEAD_PREFIX = re.compile(r"^[ \t]*(?:exercise|practical|experiment|exp|ex)\b\.?[ \t]*(?:no\.?)?[ \t]*[-\u2013\u2014:.]?[ \t]*\d{1,2}\b[ \t]*[-\u2013\u2014:.)]*[ \t]*", re.I)
_HEAD_NONUM = re.compile(r"(?im)^[ \t]*(?:exercise|practical|experiment)\b\.?[ \t]*(?:no\.?)?[ \t]*[-\u2013\u2014:.]?[ \t]*(?:date\b[^\n]*)?$")
MAX_OLD_SECTION = 40000


def detect_titles(text: str) -> list[str]:
    """Numbered titles from a contents list, e.g. '2 Study of modes of reproduction...'."""
    found = []
    for line in text.splitlines()[:900]:
        m = re.match(r"^\s*(?:practical\s*)?\d{1,2}\s*[.)\-:]\s*([A-Z][^\n]{12,140}?)\s*(?:\.{2,}\s*)?\d*\s*$", line, flags=re.I)
        if m:
            t = re.sub(r"\s{2,}", " ", m.group(1)).strip(" .")
            if t not in found:
                found.append(t)
    return found


def _drop_clusters(cands, gap=300, min_run=4):
    """Drop contents-page listings. A contents list is a run of headings that follow each other closely and
    keep counting up (1, 2, 3, ...). The numbering restarting (or a long gap) ends the run, so the real
    heading right after a contents page is kept."""
    cands = sorted(cands)
    keep, run = [], []
    for item in cands + [None]:
        if item is not None and run and item[0] - run[-1][0] <= gap and item[1] > run[-1][1]:
            run.append(item)
            continue
        if len(run) < min_run:
            keep.extend(run)
        run = [item] if item is not None else []
    return keep


def _page_lookup(text: str):
    marks = [(m.start(), int(m.group(1))) for m in re.finditer(r"\n\[PAGE (\d+)\]\n", text)]
    starts = [p for p, _ in marks]

    def page_of(pos):
        if not marks:
            return None
        i = bisect.bisect_right(starts, pos) - 1
        return marks[max(i, 0)][1]

    def pos_of_page(n, end=False):
        for i, (p, num) in enumerate(marks):
            if num == n:
                return (marks[i + 1][0] if i + 1 < len(marks) else len(text)) if end else p
        return None
    return page_of, pos_of_page


def _title_after_heading(text, pos):
    line_end = text.find("\n", pos)
    line = text[pos: line_end if line_end != -1 else len(text)]
    rest = _HEAD_PREFIX.sub("", line).strip(" -:.\t")
    if re.fullmatch(r"(?i)(?:exercise|practical|experiment)\b[\s.no:\-]*(?:date\b.*)?", rest):
        rest = ""      # unnumbered heading: the title is on the next line
    if len(rest) >= 8:
        return rest[:150]
    for nxt in text[line_end + 1: line_end + 400].splitlines():
        if nxt.strip() and not nxt.strip().startswith("[PAGE"):
            return nxt.strip()[:150]
    return line.strip()[:150]


def split_old_manual(text: str, manual_ranges: str = "", toc_titles: list[str] | None = None) -> dict:
    """Locate each old practical in the old manual.
    Method A: headings such as 'Exercise 5' / 'Practical No. 5'.  Method B: the contents-list titles.
    manual_ranges: optional lines like '5: 20-24' (old practical 5 = pages 20 to 24) that override detection.
    Returns {"method", "sections": {no: {no, title, start_page, end_page, chars, text, how}}}"""
    page_of, pos_of_page = _page_lookup(text)
    # Method A
    cands = [(m.start(), int(m.group(1))) for m in _HEAD.finditer(text)]
    cands = _drop_clusters(cands)
    # headings whose number was left out ("Experiment No.   Date:") get a placeholder of 0
    cands = sorted(cands + [(m.start(), 0) for m in _HEAD_NONUM.finditer(text)])
    found_a, last = [], 0
    for k, (pos, num) in enumerate(cands):
        if num == 0 or num <= last:
            # unnumbered or repeated number (typo in the manual): it is the next one in the series,
            # unless the next numbered heading shows this number was a genuine duplicate/stray line
            nxt = next((n for _, n in cands[k + 1:] if n), None)
            if last and nxt is not None and nxt <= last:
                continue
            if nxt is not None and nxt - last > 3:
                continue
            num = last + 1
        if num > last and num - last <= 3:
            found_a.append((pos, num))
            last = num
    # Method B
    found_b = []
    if toc_titles:
        hits = []
        for idx, t in enumerate(toc_titles, 1):
            words = [re.escape(w) for w in t.split()]
            if len(words) < 2:
                continue
            for m in re.finditer(r"\s+".join(words), text, flags=re.I):
                hits.append((m.start(), idx))
        hits = _drop_clusters(sorted(hits))
        last_pos = -1
        seen = set()
        for pos, idx in hits:
            if idx not in seen and pos > last_pos and (not found_b or idx > found_b[-1][1]):
                found_b.append((pos, idx)); seen.add(idx); last_pos = pos
    if max(len(found_a), len(found_b)) < 3:
        chosen, method = [], "none"
    elif len(found_a) >= len(found_b):
        chosen, method = found_a, "headings"
    else:
        chosen, method = found_b, "contents titles"

    sections = {}
    for i, (pos, num) in enumerate(chosen):
        end = chosen[i + 1][0] if i + 1 < len(chosen) else len(text)
        body = text[pos: min(end, pos + MAX_OLD_SECTION)]
        title = _title_after_heading(text, pos) if method == "headings" else toc_titles[num - 1]
        sections[num] = {"no": num, "title": title, "start_page": page_of(pos), "end_page": page_of(max(pos, end - 1)),
                         "chars": len(body), "text": body, "how": "auto"}
    # manual page-range overrides
    for line in (manual_ranges or "").splitlines():
        m = re.match(r"^\s*(?:old\s*)?(\d{1,2})\s*[:=\-]\s*(\d+)\s*(?:[-\u2013]|to)?\s*(\d+)?\s*$", line, flags=re.I)
        if not m:
            continue
        num, a, b = int(m.group(1)), int(m.group(2)), int(m.group(3) or m.group(2))
        pa, pb = pos_of_page(a), pos_of_page(b, end=True)
        if pa is None or pb is None or pb <= pa:
            continue
        body = text[pa: min(pb, pa + MAX_OLD_SECTION)]
        first = next((ln.strip() for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("[PAGE")), "")
        sections[num] = {"no": num, "title": sections.get(num, {}).get("title") or first[:150], "start_page": a,
                         "end_page": b, "chars": len(body), "text": body, "how": "manual pages"}
    return {"method": method, "sections": dict(sorted(sections.items()))}


def parse_old_numbers(s: str) -> list[int]:
    out = []
    for n in re.findall(r"\d+", s or ""):
        if int(n) not in out:
            out.append(int(n))
    return out


def parse_mapping_table(text: str) -> list[dict]:
    """Parse lines like '1<TAB>Title<TAB>Old 1 + 4' or '7<TAB>Title<TAB>U 1'."""
    rows = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split("\t") if p.strip()]
        if len(parts) >= 3 and parts[0].isdigit():
            no, title, src = int(parts[0]), parts[1], parts[2]
        else:
            m = re.match(r"^\s*(\d{1,2})\s+(.+?)\s+((?:Old|U)\b.*)$", line, flags=re.I)
            if not m:
                continue
            no, title, src = int(m.group(1)), m.group(2).strip(), m.group(3).strip()
        is_new = bool(re.match(r"^\s*U\b", src, re.I)) and not re.search(r"\bold\b", src, re.I)
        old = [] if is_new else parse_old_numbers(src)
        notes = [re.sub(r"[+\d]", "", g).strip(" ,;") for g in re.findall(r"\(([^)]*)\)", src)]
        notes = [n for n in notes if re.search(r"[A-Za-z]{3,}", n)]
        rows.append({"no": no, "title": title, "old": old, "is_new": is_new,
                     "note": ("Restriction from the syllabus mapping: " + "; ".join(notes)) if notes else "",
                     "source": src})
    return rows


def old_excerpt(sections: dict, numbers: list[int], budget: int = 45000) -> tuple[str, list[int]]:
    """The full text of the named old practicals (shared evenly if the budget is tight). Returns (text, missing)."""
    present = [n for n in numbers if n in sections]
    missing = [n for n in numbers if n not in sections]
    if not present:
        return "", missing
    per = budget // len(present)
    blocks = []
    for n in present:
        sec = sections[n]
        body = sec["text"].strip()
        if len(body) > per:
            cut = body.rfind("\n", 0, per)
            body = body[: cut if cut > per * 0.6 else per] + "\n[... remainder of this old practical omitted for length ...]"
        pages = f" - pages {sec['start_page']}-{sec['end_page']}" if sec.get("start_page") else ""
        blocks.append(f"[OLD PRACTICAL {n}: {sec['title']}{pages}]\n{body}")
    return "\n\n".join(blocks), missing


def build_old_based_excerpt(sources: list[dict], title: str, sections: dict, numbers: list[int],
                            max_old: int = 45000, max_extra: int = 12000) -> str:
    """Old practical text first (complete), then a small amount of supplementary text from the other sources."""
    old_text, _missing = old_excerpt(sections, numbers, max_old)
    if not old_text:
        return build_multi_excerpt(sources, title)          # nothing found: fall back to keyword matching
    extras = [s_ for s_ in sources if not s_.get("primary")]
    sup = build_multi_excerpt(extras, title, max_extra) if extras else ""
    return old_text + (("\n\n" + sup) if sup else "")


def old_source_directive(numbers: list[int], note: str = "") -> str:
    nums = ", ".join(str(n) for n in numbers)
    text = (f"OLD-MANUAL SOURCE FOR THIS EXERCISE: build it from OLD PRACTICAL(S) {nums}, given in full in the source "
            "extracts (blocks labelled [OLD PRACTICAL N ...]). Carry across essentially all of their content: "
            "background, definitions, procedure, tables, sketching tasks and every question. "
            "Other labelled sources are supplementary only; use them to fill gaps, never to replace the old text.")
    if len(numbers) > 1:
        text += (" Several old practicals are being COMBINED into one exercise: keep every distinct point, step and "
                 "question from each one, put them in a logical order, and remove only true repeats.")
    if note:
        text += " " + note
    return text


def apply_old_map_to_report(report: list[dict], old_map: dict, sections: dict) -> list[dict]:
    """Practicals built from old practicals are 'covered' when those old practicals were found in the old manual."""
    for r in report:
        nums = parse_old_numbers((old_map.get(r["title"]) or {}).get("old", ""))
        if not nums:
            continue
        have = [n for n in nums if n in sections]
        r["where"] = "Old " + " + ".join(str(n) for n in nums) + (
            "" if len(have) == len(nums) else f" (not found in the old manual: {', '.join(str(n) for n in nums if n not in sections)})")
        r["status"] = "covered" if len(have) == len(nums) else ("partial" if have else "not covered")
        r["missing_terms"] = []
    return report
