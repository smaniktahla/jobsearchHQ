"""Resume text -> blocks -> docx: project-style resumes (Project N / Client: / Role: ...) and the built-in sample."""
import json
from collections import Counter
from pathlib import Path

import resume_template as rt

FIX = Path(__file__).parent / "fixtures"


def kinds(text):
    return Counter(b[0] for b in rt.parse_blocks(text))


def test_sample_resume_parse_unchanged():
    blocks = [list(b) for b in rt.parse_blocks(rt.SAMPLE_RESUME)]
    golden = json.loads((FIX / "sample_resume_blocks.json").read_text())
    trim = lambda b: b[:-1] if b and b[0] == "job" and len(b) == 5 and b[4] == "" else b
    assert [trim(b) for b in blocks] == [trim(b) for b in golden]


def test_project_style_resume_blocks():
    text = (FIX / "resume_project_style.txt").read_text()
    blocks = rt.parse_blocks(text)
    k = Counter(b[0] for b in blocks)
    assert k["project"] == 4 and k["section"] == 4 and k["job"] == 2
    assert k["field"] == 20                                   # Client/Role/Duration/Description/Outcome/Key Accomplishments
    assert ("label", "Some of Jordan's notable engagements include:") in blocks
    assert ("section", "Relevant Consulting and Advisory Engagements") in blocks
    assert ("field", "Key Accomplishments", "") in blocks
    jobs = [b for b in blocks if b[0] == "job"]
    assert jobs[0][4] == "Washington, DC"                     # location line is part of the header, not a bullet
    assert not any(b[0] == "bullet" and b[1] == "Washington, DC" for b in blocks)


def test_colon_lead_in_is_not_a_bullet():
    assert rt.parse_blocks("Name\n\nSome intro:\nplain text here")[1][0] == "label"
    assert rt.parse_blocks("Name\n\nSKILLS\nPython: expert")[2] == ("skill", "Python", "expert")


def test_docx_has_spacing_between_projects_and_bold_labels(tmp_path, monkeypatch):
    import storage
    monkeypatch.setenv("JSHQ_DATA_DIR", str(tmp_path))
    rt.install_default_template("t1")
    out = rt.render((FIX / "resume_project_style.txt").read_text(), "t1", tmp_path / "r.docx")
    from docx import Document
    doc = Document(out)
    texts = [p.text for p in doc.paragraphs]
    i = texts.index("Project 2: Control Framework Assessments")
    assert texts[i - 1] == ""                                 # blank spacer before every project but the first
    first = next(p for p in doc.paragraphs if p.text.startswith("Client: International"))
    assert first.runs[0].bold and first.runs[0].text == "Client: "
    assert not first._p.pPr.numPr if first._p.pPr is not None else True   # not a bullet


def test_field_lines_stay_fields_even_when_the_next_line_mentions_a_month():
    text = "Name\n\nPROJECTS\n\nProject 1: X\nClient: Acme\nDescription: Did the work.\nOutcome: Shipped in December and March.\n"
    assert [b[0] for b in rt.parse_blocks(text)] == ["name", "section", "project", "field", "field", "field"]


def _build_literal_bullet_docx(path):
    """A template with no native Word list formatting anywhere - bullets are
    typed as plain '▪ ' text, as produced by some Google Docs exports."""
    from docx import Document
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement

    def add_bottom_border(p):
        pPr = p._p.get_or_add_pPr()
        pBdr = OxmlElement("w:pBdr")
        bottom = OxmlElement("w:bottom")
        bottom.set(qn("w:val"), "single")
        pBdr.append(bottom)
        pPr.append(pBdr)

    def add_right_tab(p):
        p.paragraph_format.tab_stops.add_tab_stop(Twips(9000), WD_TAB_ALIGNMENT.RIGHT)

    from docx.enum.text import WD_TAB_ALIGNMENT
    from docx.shared import Twips

    doc = Document()
    doc.add_paragraph("Jordan Example")
    doc.add_paragraph("jordan@example.com | (555) 555-0199")
    sec = doc.add_paragraph("EDUCATION")
    add_bottom_border(sec)
    org = doc.add_paragraph()
    r = org.add_run("Some University")
    r.bold = True
    add_right_tab(org)
    org.add_run("\tGPA: 3.9/4.0")
    edu_title = doc.add_paragraph()
    add_right_tab(edu_title)
    edu_title.add_run("▪ ")
    edu_title.add_run("B.S. in Example Studies")
    edu_title.add_run("\tMay 2024")
    sec2 = doc.add_paragraph("WORK EXPERIENCE")
    add_bottom_border(sec2)
    job_org = doc.add_paragraph()
    jr = job_org.add_run("Example Corp")
    jr.bold = True
    bullet1 = doc.add_paragraph()
    bullet1.add_run("▪")
    bullet1.add_run(" Did a thing that mattered a lot for the business.")
    bullet2 = doc.add_paragraph("▪ Did another thing worth bragging about.")
    doc.save(str(path))


def test_analyze_detects_literal_bullet_characters(tmp_path):
    """Resumes that type bullets as plain text (e.g. '▪ ') instead of using
    Word's native list formatting must still be usable as templates."""
    path = tmp_path / "literal_bullet_template.docx"
    _build_literal_bullet_docx(path)
    protos = rt.analyze(path)
    assert "bullet" in protos
    assert getattr(protos["bullet"], "_literal_bullet", None) == "▪ "
    # The tabbed education line also starts with "▪" - it must be claimed by
    # "title" only, not double-claimed as the bullet prototype too.
    assert getattr(protos["title"], "_literal_bullet", None) is None
    assert protos["title"].text != protos["bullet"].text


def test_render_with_literal_bullet_template_shows_the_marker(tmp_path, monkeypatch):
    monkeypatch.setenv("JSHQ_DATA_DIR", str(tmp_path))
    src = tmp_path / "src.docx"
    _build_literal_bullet_docx(src)
    rt.save_template("bulletuser", src.read_bytes(), "literal_bullet_template.docx")
    out = rt.render_sample("bulletuser", tmp_path / "out.docx")
    from docx import Document
    texts = [p.text for p in Document(out).paragraphs if p.text.strip()]
    bullets = [t for t in texts if t.startswith("▪ ")]
    assert bullets, f"expected at least one rendered bullet line, got: {texts}"
    # A job title line (e.g. "Director of Analytics") must render clean,
    # without inheriting the bullet marker from a same-shaped template line.
    assert not any(t.startswith("▪ ") and "Director" in t for t in texts)
