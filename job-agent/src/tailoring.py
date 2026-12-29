import asyncio
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.colors import HexColor
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable,
)

import contacts
import digest
import llm_client
import outreach
from resume_profile import MASTER_RESUME_PATH, load_master_resume, flat_role_bullets  # noqa: F401
from state import DB_PATH, ROOT

load_dotenv(ROOT / "config" / ".env", override=True)

OUTPUT_DIR = ROOT / "resume" / "tailored"

# The usable bullet width (content area minus the bullet marker, at the
# resume's actual font/size) comfortably fits ~140-145 characters before
# wrapping — measured directly via reportlab's stringWidth, not guessed.
# A real complaint caught this: the prompt previously told the model to
# compress bullets to "110-120 chars", which left most lines 70-170pt short
# of the right margin even though the master resume's own bullets commonly
# run 115-180 chars. BULLET_CHAR_LIMIT is only the STARTING budget for the
# post-tailoring retighten pass (enforce_bullet_length) — that pass measures
# actual wrap via _bullet_line_count() and keeps shrinking the budget until
# the bullet genuinely renders on one line, rather than trusting a fixed
# char count to be the right cutoff (it isn't — word lengths vary too much).
BULLET_CHAR_LIMIT = 145

# master_resume.pdf (the real uploaded resume) is set in Proxima Nova, a
# commercial font we can't legally embed or download. Avenir Next — a
# geometric humanist sans shipped with macOS — is the closest visual match
# available locally (similar x-height and letterforms; confirmed by
# rendering both and comparing), so it's the primary choice here. Falls
# back to macOS's system Helvetica.ttc (covers ₹ and other non-Latin-1
# glyphs Avenir Next lacks — Arial Unicode.ttf, despite the name, predates
# the 2010 ₹ Unicode addition and does not), then Base14 Helvetica.
# Registering regular/bold as separate faces (plus registerFontFamily) is
# required for Paragraph's <b> tag to actually switch faces — registering
# one face under both names silently renders "bold" as unstyled regular
# text. Missing glyphs render as a fallback box, not a crash.
_AVENIR_FONT_PATH = "/System/Library/Fonts/Avenir Next.ttc"
_UNICODE_FONT_PATH = "/System/Library/Fonts/Helvetica.ttc"
if Path(_AVENIR_FONT_PATH).exists():
    pdfmetrics.registerFont(TTFont("ResumeFont", _AVENIR_FONT_PATH, subfontIndex=7))   # Avenir Next Regular
    pdfmetrics.registerFont(TTFont("ResumeFont-Bold", _AVENIR_FONT_PATH, subfontIndex=0))  # Avenir Next Bold
    pdfmetrics.registerFontFamily(
        "ResumeFont", normal="ResumeFont", bold="ResumeFont-Bold",
        italic="ResumeFont", boldItalic="ResumeFont-Bold",
    )
    _BASE_FONT, _BOLD_FONT = "ResumeFont", "ResumeFont-Bold"
elif Path(_UNICODE_FONT_PATH).exists():
    pdfmetrics.registerFont(TTFont("ResumeFont", _UNICODE_FONT_PATH, subfontIndex=0))
    pdfmetrics.registerFont(TTFont("ResumeFont-Bold", _UNICODE_FONT_PATH, subfontIndex=1))
    pdfmetrics.registerFontFamily(
        "ResumeFont", normal="ResumeFont", bold="ResumeFont-Bold",
        italic="ResumeFont", boldItalic="ResumeFont-Bold",
    )
    _BASE_FONT, _BOLD_FONT = "ResumeFont", "ResumeFont-Bold"
else:
    _BASE_FONT, _BOLD_FONT = "Helvetica", "Helvetica-Bold"

# Avenir Next's cmap doesn't cover ₹ (confirmed directly — renders as a blank
# space, not even a tofu box) even though it's the primary font above. Rather
# than drop the glyph or reword every rupee-metric bullet to "Rs."/"INR",
# register Helvetica.ttc separately under its own family and wrap just the ₹
# character in an inline <font> tag so that one glyph borrows a face that
# actually has it, while everything else keeps using the primary font.
_RUPEE_FALLBACK_FONT = None
if _BASE_FONT != "Helvetica" and Path(_UNICODE_FONT_PATH).exists():
    pdfmetrics.registerFont(TTFont("RupeeFallback", _UNICODE_FONT_PATH, subfontIndex=0))
    pdfmetrics.registerFont(TTFont("RupeeFallback-Bold", _UNICODE_FONT_PATH, subfontIndex=1))
    pdfmetrics.registerFontFamily(
        "RupeeFallback", normal="RupeeFallback", bold="RupeeFallback-Bold",
        italic="RupeeFallback", boldItalic="RupeeFallback-Bold",
    )
    _RUPEE_FALLBACK_FONT = "RupeeFallback"


def _apply_rupee_fallback(text):
    if _RUPEE_FALLBACK_FONT and "₹" in text:
        return text.replace("₹", f'<font name="{_RUPEE_FALLBACK_FONT}">₹</font>')
    return text

TAILOR_PROMPT = """You are tailoring a resume to a specific job description. Your job is to make a
reader who has this JD open conclude "this candidate's experience maps directly onto what we need" —
not to produce a cosmetically different copy of the same resume. Bolding keywords and reordering
bullets without rewriting their framing is NOT tailoring and will be treated as a failure.

Hard constraints (never violate these):
- NEVER invent new facts, metrics, or experience not present in the source bullets.
- NEVER change a number, metric, or the core factual claim of a bullet.
- You may NOT add a bullet that doesn't already exist in the master resume in some form.

What real tailoring means here:
1. REFRAME, don't just reorder. For each bullet you keep, rewrite its opening/framing so it
   speaks to THIS job's actual priorities and domain — e.g. if the JD is about a specific industry,
   user base, or problem (marketplace ops, fintech risk, D2C logistics, whatever it is), lead with
   the angle of the candidate's work that's most transferable to that, not the angle that was most
   natural for the original (travel/CX) context. The underlying fact stays true; the framing changes.
2. CUT aggressively. For roles beyond the most recent/relevant one, you may drop bullets entirely
   (not just reorder them) if they don't support this specific JD — a resume where every bullet
   survives every tailoring pass unchanged is a sign nothing was actually tailored. Keep the
   strongest 3-5 bullets per role for less-relevant roles rather than all of them.
3. Bold emphasis is a finishing touch, applied AFTER real rewriting — wrap the 1-3 most impactful
   phrases per bullet in **double asterisks**, prioritizing metrics/numbers and this JD's specific
   keywords. Do not bold more than ~30% of a bullet's text, and do not treat bolding as a substitute
   for #1 and #2 above.

Each bullet should read as a full single line — this resume's layout comfortably fits bullets up to
roughly 135-145 characters (including any **bold** markup) before wrapping, so do NOT compress a
bullet that's already a reasonable length just to make it shorter. Only tighten wording or drop
redundant qualifiers when a bullet is actually longer than that (~145+ chars); never cut a metric,
number, or the core claim to do so. A reframed bullet that's roughly the same length as its
original is normal and expected, not a sign you under-edited it — reframing is about the words and
emphasis, not about making every bullet shorter. A role's intro_lines (italic, non-bulleted —
an award/recognition line, sometimes followed by one charter/scope-setting line; not every role
has any) are the one exception and may run longer / wrap to two lines.

Each role's bullets are organized into groups — some have a sub-heading label (e.g. "Marketplace
Operations & Strategy"), some don't (label is null, meaning those bullets sit directly under the
role header with no sub-heading). Preserve this grouping structure: you may reorder bullets WITHIN
a group, reorder or cut entire groups, or cut individual bullets, but do not invent new group
labels or move a bullet into a different group than it started in.

For every career_summary bullet, intro_line, and experience bullet in the master resume, and every
passion_projects bullet, report in the diff what you did to it and why. The reason must say WHY this
specific JD justifies the choice — "reframed to lead with marketplace ops since the JD is about
a logistics platform, not CX" is a real reason; "reworded for clarity" is not. If a bullet's
new_text is substantively identical to original_text, that is only acceptable when the bullet is
already a near-perfect match for this JD as written — it should be the exception, not the norm.

The career_summary (3 short bullets right under the headline) follows the exact same reframe/cut/bold
rules as everything else — it's the reader's first impression, so it should speak to this JD's domain
immediately, not read as a generic intro.

Job description:
{jd_text}

Master resume (JSON, bullets tagged by skill/domain/impact_area):
{resume_json}

Return ONLY a JSON object with this shape:
{{
  "career_summary": [<reframed career_summary bullet texts with **bold** spans — keep all 3 unless one
    is genuinely irrelevant to this JD, in which case cutting to 2 is acceptable>],
  "experience": [
    {{"company": "...", "title": "...", "subtitle": "<copied unchanged from the master resume, e.g. '(Post MBA)'>",
      "start_date": "...", "end_date": "...",
      "intro_lines": [<reframed intro-line texts with **bold** spans, same order as the master resume —
        these are the role's non-bulleted italic lines (an award/recognition line, sometimes followed
        by one charter/scope-setting line); may be an empty list if this role has none, or cut>],
      "groups": [
        {{"label": <the group's original label, unchanged, or null>,
          "bullets": [<reframed bullet texts with **bold** spans, reordered within this group by
            relevance — cut weaker bullets rather than keeping every one, especially in
            less-relevant roles>]}}
      ]}}
  ],
  "skills": {{
    "functional": [<most relevant skills from master resume's skills.functional, ordered by relevance, keep all that are relevant>],
    "interpersonal": [<most relevant skills from master resume's skills.interpersonal>],
    "technical": [<most relevant skills from master resume's skills.technical>]
  }},
  "passion_projects": [<selected/reordered passion_projects bullet texts with **bold** spans, keep all but reorder by relevance>],
  "diff": [
    {{"original_text": "<exact original career_summary/intro-line/bullet text from the master resume, WITHOUT any **bold** markup>",
      "new_text": "<the text exactly as it appears in career_summary/experience/passion_projects above, WITH its
        **bold** markup intact if it has any — null only if this bullet was cut entirely>",
      "section": "career_summary|intro_line|experience|passion_projects",
      "reason": "<one sentence tied to THIS job's actual domain/priorities — why reframed this way,
        why cut, or — rarely — why kept verbatim>"}}
  ]
}}
"""


def strip_code_fence(text):
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    return text.strip()


def tailor_resume(jd_text, master_resume, max_retries=2):
    """Includes the per-bullet diff in the same response as the tailored
    content, so the output is larger than a plain tailoring call. Retries
    once more on an empty/unparseable response as a fallback."""
    prompt = TAILOR_PROMPT.format(jd_text=jd_text[:4000], resume_json=json.dumps(master_resume))
    last_error = None
    for attempt in range(max_retries + 1):
        try:
            text_block = llm_client.complete(prompt)
        except RuntimeError as e:
            last_error = str(e)
            continue
        if not text_block:
            last_error = "empty response"
            continue
        try:
            return json.loads(strip_code_fence(text_block.strip()))
        except json.JSONDecodeError as e:
            last_error = f"unparseable response: {e}"
            continue
    raise RuntimeError(f"tailor_resume failed after {max_retries + 1} attempts: {last_error}")


_TIGHTEN_PROMPT = """Tighten this resume bullet to at most {limit} characters (including any
**bold** markup), while keeping every metric/number and the core claim intact. Do not invent
new facts. Return ONLY the tightened bullet text, nothing else — no quotes, no explanation.

Bullet: {bullet}
"""


def _tighten_bullet(bullet_text, limit):
    prompt = _TIGHTEN_PROMPT.format(limit=limit, bullet=bullet_text)
    try:
        text_block = llm_client.complete(prompt)
    except RuntimeError:
        return bullet_text  # give up gracefully — an over-length bullet beats losing content
    if not text_block:
        return bullet_text
    return text_block.strip().strip('"')


# A char-count check isn't precise enough — "fits under N characters" can
# still wrap, leaving a tiny fragment alone on a second line (an abrupt-
# looking line break a real complaint called out, e.g. "NPS +3" stranded
# on its own). This simulates the actual greedy word-wrap reportlab will
# do, measuring real glyph widths (bold runs included) at the real render
# font/size, so "does this fit on one line" is measured, not guessed.
_BULLET_MARKER = "•  "
_SIDE_MARGIN = 0.17 * inch
_AVAILABLE_BULLET_WIDTH = (
    (letter[0] - 2 * _SIDE_MARGIN)  # content_width
    - 6  # BulletStyle's leftIndent
    - pdfmetrics.stringWidth(_BULLET_MARKER, _BASE_FONT, 10)  # marker reserves its own space
)


def _bold_word_spans(text):
    """[(word, is_bold), ...] — splits **bold** markup into words so each
    word can be measured in the font it will actually render with."""
    words = []
    last = 0
    for m in _BOLD_MARKDOWN_RE.finditer(text):
        if m.start() > last:
            words.extend((w, False) for w in text[last:m.start()].split())
        words.extend((w, True) for w in m.group(1).split())
        last = m.end()
    if last < len(text):
        words.extend((w, False) for w in text[last:].split())
    return words


def _bullet_line_count(text, max_width=_AVAILABLE_BULLET_WIDTH, font_size=10):
    space_w = pdfmetrics.stringWidth(" ", _BASE_FONT, font_size)
    lines, cur_width = 1, 0.0
    for word, is_bold in _bold_word_spans(text):
        w = pdfmetrics.stringWidth(word, _BOLD_FONT if is_bold else _BASE_FONT, font_size)
        add = w if cur_width == 0 else space_w + w
        if cur_width + add > max_width:
            lines += 1
            cur_width = w
        else:
            cur_width += add
    return lines


def enforce_bullet_length(tailored, diff_entries):
    """Re-prompts Claude for a shorter version of any experience/passion-
    project bullet that would actually wrap past one line at render time
    (measured, not estimated by character count) — the prompt's length
    guidance alone isn't reliably followed. A role's intro_lines are exempt
    (they're allowed to wrap to two lines). Retries with a progressively
    tighter character budget up to 3 times; if a bullet still wouldn't
    fit after that (very rare), the last attempt is kept rather than
    retrying forever.

    Also updates the matching diff entry's new_text so the review email
    reflects the bullet that will actually render, not the pre-tighten
    draft the model originally proposed."""
    def tighten_and_sync(bullet_text):
        if _bullet_line_count(bullet_text) <= 1:
            return bullet_text
        current = bullet_text
        limit = min(BULLET_CHAR_LIMIT, len(bullet_text) - 1)
        for _ in range(3):
            tightened = _tighten_bullet(current, limit)
            if tightened == current:
                break  # model made no progress — stop rather than loop
            current = tightened
            if _bullet_line_count(current) <= 1:
                break
            limit = max(40, len(current) - 15)  # force a shorter retry
        old_plain = markdown_bold_to_plain(bullet_text).strip()
        for entry in diff_entries:
            if entry.get("new_text") and markdown_bold_to_plain(entry["new_text"]).strip() == old_plain:
                entry["new_text"] = current
                entry["reason"] = entry.get("reason", "") + " (auto-tightened to fit one line)"
        return current

    for role in tailored.get("experience", []):
        for group in role.get("groups", []):
            group["bullets"] = [tighten_and_sync(b) for b in group["bullets"]]
    tailored["passion_projects"] = [
        tighten_and_sync(b) for b in tailored.get("passion_projects", [])
    ]
    return tailored


# Matched directly against master_resume.pdf's own fill colors (measured via
# pdfminer on its section-header and role-row rectangles: RGB 0.651 and
# 0.851 respectively).
_HEADER_GRAY = HexColor("#A6A6A6")
_ROLE_ROW_GRAY = HexColor("#D9D9D9")

_STYLES = getSampleStyleSheet()
for _s in _STYLES.byName.values():
    _s.fontName = _BASE_FONT
_NAME_STYLE = ParagraphStyle(
    "NameStyle", parent=_STYLES["Title"], fontName=_BOLD_FONT, fontSize=17, leading=20,
    alignment=TA_CENTER, spaceAfter=2,
)
_LINK_COLOR = HexColor("#0000EE")
_HEADLINE_STYLE = ParagraphStyle(
    "HeadlineStyle", parent=_STYLES["Normal"], fontName=_BOLD_FONT, fontSize=10,
    alignment=TA_CENTER, spaceAfter=8, linkUnderline=True, textColor=HexColor("#000000"),
)
_CONTACT_STYLE = ParagraphStyle(
    "ContactStyle", parent=_STYLES["Normal"], fontSize=9.5, alignment=TA_CENTER, spaceAfter=4,
    linkUnderline=True,
)
_SECTION_HEADING_STYLE = ParagraphStyle(
    "SectionHeading", parent=_STYLES["Normal"], fontName=_BOLD_FONT, fontSize=11.5,
    textColor=HexColor("#000000"), leftIndent=4,
)
_ROLE_TITLE_STYLE = ParagraphStyle(
    "RoleTitleStyle", parent=_STYLES["Normal"], fontName=_BOLD_FONT, fontSize=10.5,
)
_ROLE_DATE_STYLE = ParagraphStyle(
    "RoleDateStyle", parent=_STYLES["Normal"], fontName=_BOLD_FONT, fontSize=10.5, alignment=2,  # right
)
_BODY_STYLE = ParagraphStyle("BodyStyle", parent=_STYLES["Normal"], fontSize=10, leading=13)
_ACHIEVEMENT_STYLE = ParagraphStyle(
    "AchievementStyle", parent=_STYLES["Normal"], fontName=_BASE_FONT, fontSize=10, leading=13, spaceAfter=1,
)
_GROUP_LABEL_STYLE = ParagraphStyle(
    "GroupLabelStyle", parent=_STYLES["Normal"], fontName=_BOLD_FONT, fontSize=10, leading=13, spaceBefore=2,
)

_BOLD_MARKDOWN_RE = re.compile(r"\*\*(.+?)\*\*")

_MONTH_NAMES = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


def format_resume_date(value):
    """Master resume stores dates as 'YYYY-MM' or the literal 'present';
    the rendered PDF must show 'Month YYYY' / 'Present' to match
    master_resume.pdf's own formatting."""
    if not value or value.strip().lower() == "present":
        return "Present"
    m = re.match(r"^(\d{4})-(\d{2})$", value.strip())
    if not m:
        return value
    year, month = m.group(1), int(m.group(2))
    return f"{_MONTH_NAMES[month - 1]} {year}"


def markdown_bold_to_reportlab(text):
    """Convert **bold** spans from the tailoring prompt's output into
    reportlab's inline <b> tag, and escape any literal & so Paragraph's
    XML-like parser doesn't choke on ampersands in job/company text."""
    text = (text or "").replace("&", "&amp;")
    text = _apply_rupee_fallback(text)
    return _BOLD_MARKDOWN_RE.sub(r"<b>\1</b>", text)


def markdown_bold_to_plain(text):
    """Strip **bold** markup for plain-text contexts (the diff review
    email), where the XML-style <b> tag reportlab uses would just show up
    as literal text."""
    return _BOLD_MARKDOWN_RE.sub(r"\1", text or "")




def _build_styles(scale):
    """Font/leading/spacing styles at a given shrink scale (1.0 = defaults).
    Used to re-render smaller when the first pass overflows one page."""
    body_size = 10 * scale
    bullet_style = ParagraphStyle(
        "BulletStyle", parent=_STYLES["Normal"], fontName=_BASE_FONT,
        fontSize=body_size, leading=body_size * 1.3, leftIndent=6,
    )
    body_style = ParagraphStyle(
        "BodyStyle2", parent=_STYLES["Normal"], fontName=_BASE_FONT,
        fontSize=body_size, leading=body_size * 1.3,
    )
    section_style = ParagraphStyle(
        "SectionHeading2", parent=_SECTION_HEADING_STYLE, fontSize=11.5 * scale,
    )
    role_title_style = ParagraphStyle("RoleTitleStyle2", parent=_ROLE_TITLE_STYLE, fontSize=10.5 * scale)
    role_date_style = ParagraphStyle("RoleDateStyle2", parent=_ROLE_DATE_STYLE, fontSize=10.5 * scale)
    achievement_style = ParagraphStyle(
        "AchievementStyle2", parent=_ACHIEVEMENT_STYLE, fontSize=body_size, leading=body_size * 1.3,
    )
    group_label_style = ParagraphStyle(
        "GroupLabelStyle2", parent=_GROUP_LABEL_STYLE, fontSize=body_size, leading=body_size * 1.3,
    )
    return bullet_style, body_style, section_style, role_title_style, role_date_style, achievement_style, group_label_style


def _section_heading(text, section_style, content_width):
    table = Table([[Paragraph(text, section_style)]], colWidths=[content_width])
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), _HEADER_GRAY),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
    ]))
    return table


def _role_header_row(role, role_title_style, role_date_style, col_widths):
    date_range = f"({format_resume_date(role['start_date'])} - {format_resume_date(role['end_date'])})"
    title_line = f"{role['title']}, {role['company']}"
    if role.get("subtitle"):
        title_line += f" {role['subtitle']}"
    table = Table(
        [[
            Paragraph(markdown_bold_to_reportlab(title_line), role_title_style),
            Paragraph(date_range, role_date_style),
        ]],
        colWidths=col_widths,
    )
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), _ROLE_ROW_GRAY),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    return table


def _build_story(master_resume, tailored, scale, spacer_scale, content_width):
    (bullet_style, body_style, section_style, role_title_style, role_date_style,
     achievement_style, group_label_style) = _build_styles(scale)
    contact = master_resume["contact"]
    # 2in was too narrow for the longest real date range ("(March 2022 -
    # December 2022)" measures ~150pt at 10.5pt bold — wider than the ~134pt
    # a 2in column leaves after cell padding) and wrapped onto a second line.
    # 2.35in comfortably fits every date string in master_resume.json.
    date_col_width = 2.35 * inch
    role_col_widths = [content_width - date_col_width, date_col_width]

    def sp(base_pt):
        return Spacer(1, max(2, base_pt * spacer_scale))

    def bullet_para(text):
        return Paragraph("•&nbsp;&nbsp;" + markdown_bold_to_reportlab(text), bullet_style)

    headline_parts = [master_resume["headline"]]
    if contact.get("portfolio_url"):
        headline_parts.append(f'<link href="{contact["portfolio_url"]}">Portfolio</link>')
    if contact.get("github_url"):
        headline_parts.append(f'<link href="{contact["github_url"]}">GitHub</link>')
    headline_line = " || ".join(headline_parts)

    footer_parts = [contact["email"]]
    if contact.get("linkedin_url"):
        footer_parts.append(f'<link href="{contact["linkedin_url"]}">Linked In</link>')
    footer_parts.append(f"Ph:{contact['phone']}")
    footer_parts.append(contact["location"])
    footer_line = " || ".join(footer_parts)

    story = [
        Paragraph(master_resume["name"], _NAME_STYLE),
        Paragraph(headline_line, _HEADLINE_STYLE),
        sp(4),
    ]
    if tailored.get("career_summary"):
        story.append(_section_heading("Career Summary", section_style, content_width))
        story.append(sp(4))
        story.extend(bullet_para(b) for b in tailored["career_summary"])
        story.append(sp(8))
    story.append(_section_heading("Professional Experience", section_style, content_width))

    for role in tailored["experience"]:
        story.append(sp(6))
        story.append(_role_header_row(role, role_title_style, role_date_style, role_col_widths))
        story.append(sp(3))
        for line in role.get("intro_lines", []):
            story.append(Paragraph(f"<i>{markdown_bold_to_reportlab(line)}</i>", achievement_style))
        for group in role.get("groups", []):
            if group.get("label"):
                story.append(Paragraph(f"<u>{group['label']}</u>", group_label_style))
            story.extend(bullet_para(b) for b in group["bullets"])

    story.append(sp(8))
    story.append(_section_heading("Education", section_style, content_width))
    story.append(sp(4))
    for edu in master_resume["education"]:
        story.append(Paragraph(
            f"{edu['degree']}, {edu['institution']} ({edu['years']}) — {edu['detail']}", body_style,
        ))

    story.append(sp(8))
    story.append(_section_heading("Skills", section_style, content_width))
    story.append(sp(4))
    skills = tailored["skills"]
    for label, key in (("Functional", "functional"), ("Interpersonal", "interpersonal"), ("Technical", "technical")):
        if skills.get(key):
            story.append(Paragraph(f"<b>{label}</b>: {', '.join(skills[key])}", body_style))

    if tailored.get("passion_projects"):
        story.append(sp(8))
        story.append(_section_heading("Passion Projects - AI Systems", section_style, content_width))
        story.append(sp(4))
        story.extend(bullet_para(b) for b in tailored["passion_projects"])

    story.append(sp(10))
    story.append(HRFlowable(width="100%", thickness=0.5, color=HexColor("#999999")))
    story.append(sp(4))
    story.append(Paragraph(footer_line, _CONTACT_STYLE))
    return story


def _shrink_tailored_content(tailored):
    """Drop the lowest-priority content when even the smallest font/margin
    pass still overflows one page: passion_projects first (most dispensable
    section — experience and skills are the substance a recruiter needs),
    then the oldest/least-relevant experience entry entirely."""
    shrunk = json.loads(json.dumps(tailored))  # deep copy
    if shrunk.get("passion_projects"):
        shrunk["passion_projects"] = []
    elif len(shrunk.get("experience", [])) > 1:
        shrunk["experience"] = shrunk["experience"][:-1]
    return shrunk


def render_pdf(master_resume, tailored, output_path):
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Side margins match master_resume.pdf's own layout (~0.17in each side,
    # measured from its text bounding boxes) rather than reportlab's wider
    # defaults, which left noticeably more whitespace than the master resume.
    side_margin = _SIDE_MARGIN

    # Progressively shrink font/spacing, then trim content, until the resume
    # fits strictly on one page — the candidate's master resume is a one-pager
    # and every tailored version must match that constraint.
    attempts = [
        (1.0, 1.0, 0.5 * inch, 0.5 * inch),
        (0.93, 0.85, 0.4 * inch, 0.4 * inch),
        (0.87, 0.7, 0.35 * inch, 0.35 * inch),
    ]
    content = tailored
    for content_pass in range(3):  # original content, then up to 2 content-trim passes
        for scale, spacer_scale, top_margin, bottom_margin in attempts:
            doc = SimpleDocTemplate(
                str(output_path), pagesize=letter,
                topMargin=top_margin, bottomMargin=bottom_margin,
                leftMargin=side_margin, rightMargin=side_margin,
            )
            content_width = letter[0] - 2 * side_margin
            story = _build_story(master_resume, content, scale, spacer_scale, content_width)
            doc.build(story)
            if doc.page <= 1:
                return
        content = _shrink_tailored_content(content)

    # Exhausted every shrink/trim step — leave the smallest-font, most-trimmed
    # render in place rather than raise; a slightly-over-budget PDF still
    # ships, and this should be rare given the trims above.


def _classify_diff_entry(entry):
    """Determine the real change type by comparing plain-text (markup
    stripped) original vs new — more reliable than trusting the LLM's own
    self-reported classification, which was observed calling bold-only or
    reorder-only changes "edited" even when the wording was identical."""
    new_text = entry.get("new_text")
    if new_text is None:
        return "removed"
    original_plain = entry["original_text"].strip()
    new_plain = markdown_bold_to_plain(new_text).strip()
    if original_plain == new_plain:
        return "reordered_or_emphasized"
    return "reworded"


POINTERS_PROMPT = """Based on this job description, the company, and the candidate's full real profile
below, suggest 4-6 short "positioning pointers" — things worth saying out loud in an outreach message,
cover note, or interview conversation, connecting the candidate's REAL experience/background to this
specific role and company.

Hard requirements:
- Ground every pointer ONLY in things already true and present in the candidate's profile below
  (any role's bullets, skills, passion projects, education, achievements) — do not invent anything.
- Each pointer must be genuinely specific to THIS job description and company, not generic career
  advice that could apply to any PM role.
- Do NOT just restate a bullet already selected for the tailored resume below — surface a connection
  or angle the bullet-level edit didn't have room for (e.g. a passion project, a skill combination,
  an achievement from a role whose bullets got cut, a question worth asking the interviewer).
- A pointer may honestly flag a real gap against the JD (e.g. "the JD wants 5+ years in fintech; be
  ready to address this directly rather than imply more fintech depth than you have") if that's
  useful — don't fabricate a way to paper over a gap, just flag it.

Job description:
{jd_text}

Company: {company}

Candidate's full profile (same source as the resume — nothing here is fabricated):
{profile_json}

Bullets already selected for this job's tailored resume (don't just repeat these):
{tailored_bullets_json}

Return ONLY a JSON array of objects: [{{"pointer": "...", "reason": "..."}}, ...]
"""


def generate_positioning_pointers(job, master_resume, tailored):
    """Advisory-only content for the review email — never touches the
    resume/PDF itself. Lets the candidate's real, full profile (including
    bullets the tailoring pass cut, skills, passion projects) surface
    talking points the bullet-level diff has no room for, without
    violating the no-fabrication rule the resume content itself follows."""
    tailored_bullets = []
    for role in tailored.get("experience", []):
        tailored_bullets.extend(role.get("intro_lines", []))
        for group in role.get("groups", []):
            tailored_bullets.extend(group["bullets"])

    prompt = POINTERS_PROMPT.format(
        jd_text=(job.get("jd_text") or "")[:4000],
        company=job["company"],
        profile_json=json.dumps(master_resume),
        tailored_bullets_json=json.dumps(tailored_bullets),
    )
    try:
        text_block = llm_client.complete(prompt)
        pointers = json.loads(strip_code_fence(text_block.strip()))
        if isinstance(pointers, list):
            return pointers
    except (RuntimeError, json.JSONDecodeError):
        pass
    return []  # advisory content — fail soft rather than blocking the review email


RESUME_ADDITION_PROMPT = """These resume bullets were cut while tailoring this candidate's resume for the job
below. Every one of them is 100% true, real content already in the candidate's own resume — tailoring chose
not to include them for this specific job, it did not doubt or invent them.

Re-examine whether any of them (at most 3) would actually meaningfully strengthen THIS specific application if
added back — not every cut bullet should return, only ones genuinely relevant to this JD/company that the
earlier cut may have undervalued.

Hard requirements:
- Only choose from the bullets listed below — do not invent new facts, metrics, or combine two bullets into a
  new claim that didn't exist before.
- You may lightly reframe/tighten the wording to connect it to this JD (same as any other resume bullet), but
  never change a metric, number, or the core factual claim.
- Keep each suggested bullet to one single line — roughly 135-145 characters including any **bold** markup.
- If none of the cut bullets are worth adding back, return an empty array. Don't force a weak addition.

Job description:
{jd_text}

Company: {company}

Cut bullets, each from a specific role (all literally true, verbatim from the candidate's own resume):
{removed_json}

Return ONLY a JSON array: [{{"role_company": "<the company field from the matching bullet below>",
  "original_text": "<copied exactly from the matching bullet below>",
  "bullet_text": "<the ready-to-insert bullet, reframed for this JD if helpful>",
  "reason": "<why THIS job specifically justifies adding it back>"}}, ...]
"""


def _find_owning_role(master_resume, original_text):
    for role in master_resume.get("experience", []):
        if any(line["text"] == original_text for line in role.get("intro_lines", [])):
            return role
        for group in role.get("groups", []):
            for b in group["bullets"]:
                if b["text"] == original_text:
                    return role
    return None


def generate_resume_addition_suggestions(job, master_resume, diff_entries):
    """Distinct from generate_positioning_pointers() — these are NOT
    interview/outreach talking points, they're candidate bullets to
    literally add back into the tailored resume, sourced only from bullets
    this exact tailoring pass itself cut (so every suggestion is already
    verbatim-true, no separate fact-checking needed). Requires explicit
    approval (named in chat, same as every other write action in this
    project) before apply_resume_addition() actually inserts one."""
    removed = [
        {"role_company": role["company"], "original_text": e["original_text"]}
        for e in diff_entries
        if _classify_diff_entry(e) == "removed"
        for role in [_find_owning_role(master_resume, e["original_text"])]
        if role is not None
    ]
    if not removed:
        return []

    prompt = RESUME_ADDITION_PROMPT.format(
        jd_text=(job.get("jd_text") or "")[:4000],
        company=job["company"],
        removed_json=json.dumps(removed),
    )
    try:
        text_block = llm_client.complete(prompt)
        suggestions = json.loads(strip_code_fence(text_block.strip()))
        if not isinstance(suggestions, list):
            return []
    except (RuntimeError, json.JSONDecodeError):
        return []

    # Tighten each suggestion to the same one-line pixel-width constraint
    # every other bullet in the resume follows, same backstop mechanism as
    # enforce_bullet_length.
    for s in suggestions:
        if _bullet_line_count(s.get("bullet_text", "")) > 1:
            s["bullet_text"] = _tighten_bullet(s["bullet_text"], BULLET_CHAR_LIMIT)
    return suggestions


def apply_resume_addition(job_id, addition_index):
    """Inserts one previously-suggested, user-approved bullet into the
    tailored resume stored for job_id, appending it to the matching role's
    first bullet group. Re-renders the PDF immediately if the job was
    already approved (status 'tailored'); otherwise the next --approve
    call picks up the addition automatically."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        conn.close()
        raise ValueError(f"Job {job_id} not found")
    job = dict(row)
    stored = json.loads(job["tailoring_diff"])
    suggestions = stored.get("resume_additions", [])
    if not (0 <= addition_index < len(suggestions)):
        conn.close()
        raise ValueError(f"No resume_addition at index {addition_index} for job {job_id}")

    suggestion = suggestions[addition_index]
    tailored = stored["tailored"]
    role = next((r for r in tailored["experience"] if r["company"] == suggestion["role_company"]), None)
    if role is None:
        conn.close()
        raise ValueError(f"Could not find role at company {suggestion['role_company']!r} in tailored resume")
    if not role.get("groups"):
        role["groups"] = [{"label": None, "bullets": []}]
    role["groups"][0]["bullets"].append(suggestion["bullet_text"])

    stored["diff"].append({
        "original_text": suggestion["original_text"],
        "new_text": suggestion["bullet_text"],
        "section": "experience",
        "reason": f"User-approved addition (was cut during tailoring): {suggestion.get('reason', '')}",
    })
    suggestion["applied"] = True

    conn.execute("UPDATE jobs SET tailoring_diff = ? WHERE id = ?", (json.dumps(stored), job_id))
    conn.commit()

    rendered_path = None
    if job["status"] == "tailored":
        master_resume = load_master_resume()
        output_path = OUTPUT_DIR / f"{job_id}_{job['company']}.pdf".replace("/", "_")
        render_pdf(master_resume, tailored, output_path)
        rendered_path = str(output_path)
    conn.close()
    return rendered_path


_SOURCE_LABELS = {
    "linkedin": "LinkedIn job search",
    "linkedin_post": "LinkedIn hiring post",
    "naukri": "Naukri",
}


def format_diff_summary(job, diff_entries, pointers=None, resume_additions=None):
    """Human-readable per-bullet diff for email review — grouped by change
    type so reworded/reordered/removed/kept are each easy to scan, with the
    reason always visible next to the bullet it applies to.

    Also surfaces the discovery/scoring context (which source found this
    job, and why it passed the relevance gate) at this earlier review gate
    — previously that only showed up later, in the final consolidated
    digest, by which point the resume had already been approved."""
    lines = [f"{job['title']} @ {job['company']}", f"  {job['job_url']}", ""]
    lines.append(f"Discovered via: {_SOURCE_LABELS.get(job.get('source'), job.get('source') or 'n/a')}")
    lines.append(f"Location: {job.get('location') or 'n/a'}  |  Posted: {job.get('posted_at') or 'n/a'}")
    score = job.get("relevance_score")
    lines.append(f"Relevance score: {score:.2f}" if score is not None else "Relevance score: n/a")
    lines.append(f"Why this score: {job.get('relevance_reason') or 'n/a'}")
    lines.append("")
    groups = {"reworded": [], "reordered_or_emphasized": [], "removed": []}
    for entry in diff_entries:
        groups[_classify_diff_entry(entry)].append(entry)

    if groups["reworded"]:
        lines.append("REWORDED:")
        for e in groups["reworded"]:
            lines.append(f"  Original: {e['original_text']}")
            lines.append(f"  Edited to: {markdown_bold_to_plain(e['new_text'])}")
            lines.append(f"  Reason: {e.get('reason', '')}")
            lines.append("")
        lines.append("")
    if groups["removed"]:
        lines.append("REMOVED:")
        for e in groups["removed"]:
            lines.append(f"  - {e['original_text']}")
            lines.append(f"    Reason: {e.get('reason', '')}")
        lines.append("")
    if groups["reordered_or_emphasized"]:
        lines.append("REORDERED / RE-EMPHASIZED (same wording, kept as-is otherwise):")
        for e in groups["reordered_or_emphasized"]:
            lines.append(f"  - {e['original_text']}")
            lines.append(f"    Reason: {e.get('reason', '')}")
        lines.append("")
    if resume_additions:
        lines.append("SUGGESTED RESUME ADDITIONS (real, cut bullets worth adding back — approve by name in chat):")
        for i, s in enumerate(resume_additions):
            lines.append(f"  [{i}] {s.get('bullet_text', '')}  (role: {s.get('role_company', '')})")
            lines.append(f"      Why: {s.get('reason', '')}")
        lines.append("")
    if pointers:
        lines.append("POSITIONING POINTERS (for outreach/interview use — not in the resume itself):")
        for p in pointers:
            lines.append(f"  - {p.get('pointer', '')}")
            if p.get("reason"):
                lines.append(f"    Why: {p['reason']}")
        lines.append("")

    return "\n".join(lines)


_STATUS_BADGE_COLORS = {
    "scored": "#1565c0", "tailor_pending_review": "#1565c0",
    "tailored": "#2e7d32", "digested": "#2e7d32",
    "rejected": "#888888", "scoring_failed": "#b00020",
}


def discovery_summary_rows(conn, hours=24):
    """Every job scoring touched in the last N hours, regardless of outcome
    (scored, rejected, failed) — this is the 'what did discovery+scoring do'
    overview the review email shows up front, before the per-job resume
    diff. Scoped by scored_at (when scoring actually ran on it), not
    first_seen_at (when it was discovered) — a job can sit discovered for a
    while before scoring gets to it."""
    cutoff = (datetime.now() - timedelta(hours=hours)).isoformat()
    rows = conn.execute(
        "SELECT * FROM jobs WHERE scored_at IS NOT NULL AND scored_at >= ? ORDER BY scored_at DESC",
        (cutoff,),
    ).fetchall()
    return [dict(r) for r in rows]


def _discovery_summary_html(jobs):
    if not jobs:
        return ""
    rows_html = []
    for j in jobs:
        score = j.get("relevance_score")
        score_txt = f"{score:.2f}" if score is not None else "n/a"
        color = _STATUS_BADGE_COLORS.get(j.get("status"), "#888888")
        source_label = _SOURCE_LABELS.get(j.get("source"), j.get("source") or "n/a")
        rows_html.append(
            f'<div style="padding:9px 0;border-bottom:1px solid #eee;font-size:13px;">'
            f'<strong>{digest.esc(j["title"])}</strong> @ {digest.esc(j["company"])} '
            f'<span style="color:#888;">({digest.esc(source_label)})</span> '
            f'<span style="background:{color};color:#fff;border-radius:999px;padding:1px 9px;'
            f'font-size:11px;font-weight:700;margin-left:4px;">{score_txt}</span>'
            f'<div style="color:#666;margin-top:3px;">{digest.esc(j.get("relevance_reason") or "")}</div>'
            f'</div>'
        )
    inner = f'<div style="{digest.CARD_STYLE}">' + "".join(rows_html) + "</div>"
    return digest.html_section(
        "Discovery & Scoring Summary (last 24h)", digest.SECTION_COLORS["review"], len(jobs), inner,
    )


def _diff_job_card_html(job, diff_entries, pointers=None, resume_additions=None):
    """One job's reviewable card: discovery context, grouped diff, and
    positioning pointers — the HTML counterpart to format_diff_summary()."""
    groups = {"reworded": [], "reordered_or_emphasized": [], "removed": []}
    for entry in diff_entries:
        groups[_classify_diff_entry(entry)].append(entry)

    score = job.get("relevance_score")
    score_txt = f"{score:.2f}" if score is not None else "n/a"
    source_label = _SOURCE_LABELS.get(job.get("source"), job.get("source") or "n/a")

    body = [
        f'<div style="display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:6px;">'
        f'<strong style="font-size:15px;">{digest.esc(job["title"])}</strong>'
        f'<span style="background:#eef4fc;color:#1565c0;font-size:12px;font-weight:700;'
        f'border-radius:999px;padding:2px 10px;white-space:nowrap;">Relevance {score_txt}</span>'
        f'</div>',
        f'<div style="color:#555;font-size:13px;">{digest.esc(job["company"])} &middot; {digest.esc(job.get("location") or "")} '
        f'&middot; via {digest.esc(source_label)}</div>',
        f'<div style="margin-top:4px;"><a href="{digest.esc(job["job_url"])}" style="font-size:13px;">View job posting &rarr;</a></div>',
        f'<div style="color:#666;font-size:13px;margin-top:6px;font-style:italic;">{digest.esc(job.get("relevance_reason") or "")}</div>',
    ]

    def entry_block(label, entries, color, show_new=False):
        if not entries:
            return ""
        rows = []
        for e in entries:
            rows.append(f'<div style="margin-top:8px;">'
                        f'<div style="color:#888;font-size:12px;">Original:</div>'
                        f'<div style="font-size:13px;">{digest.esc(e["original_text"])}</div>'
                        + (f'<div style="color:#888;font-size:12px;margin-top:3px;">Edited to:</div>'
                           f'<div style="font-size:13px;">{digest.esc(markdown_bold_to_plain(e["new_text"]))}</div>'
                           if show_new and e.get("new_text") else "")
                        + f'<div style="color:#888;font-size:12px;margin-top:3px;">Why: {digest.esc(e.get("reason") or "")}</div>'
                        f'</div>')
        return (f'<div style="margin-top:12px;padding-top:10px;border-top:1px solid #eee;">'
                f'{digest.step_label(label, color)}{"".join(rows)}</div>')

    body.append(entry_block("Reworded", groups["reworded"], "#1565c0", show_new=True))
    body.append(entry_block("Removed", groups["removed"], "#b00020"))
    body.append(entry_block("Reordered / re-emphasized", groups["reordered_or_emphasized"], "#777777"))

    if resume_additions:
        a_rows = "".join(
            f'<div style="margin-top:8px;"><strong style="font-size:13px;">[{i}] {digest.esc(s.get("bullet_text", ""))}</strong>'
            f'<div style="color:#888;font-size:12px;margin-top:2px;">Role: {digest.esc(s.get("role_company", ""))}</div>'
            f'<div style="color:#666;font-size:12px;margin-top:2px;">Why: {digest.esc(s.get("reason", ""))}</div></div>'
            for i, s in enumerate(resume_additions)
        )
        body.append(
            f'<div style="margin-top:12px;padding-top:10px;border-top:1px solid #eee;">'
            f'{digest.step_label("Suggested resume additions — reply to approve", "#2e7d32")}'
            f'<div style="color:#888;font-size:12px;margin:4px 0 2px;">Real, cut bullets worth adding back — '
            f'nothing changes until you name one in chat.</div>{a_rows}</div>'
        )

    if pointers:
        p_rows = "".join(
            f'<div style="margin-top:8px;"><strong style="font-size:13px;">{digest.esc(p.get("pointer", ""))}</strong>'
            f'<div style="color:#666;font-size:12px;margin-top:2px;">Why: {digest.esc(p.get("reason", ""))}</div></div>'
            for p in pointers
        )
        body.append(
            f'<div style="margin-top:12px;padding-top:10px;border-top:1px solid #eee;">'
            f'{digest.step_label("Positioning pointers (not in the resume)", "#6a1b9a")}{p_rows}</div>'
        )

    return f'<div style="{digest.CARD_STYLE}">' + "".join(body) + "</div>"


def generate_diffs():
    """Phase 1: for every 'scored' job, call Claude to produce a tailored
    draft + per-bullet diff, but do NOT render a PDF yet. Moves the job to
    'tailor_pending_review' so a human can review the diff (emailed
    separately) before any PDF is built — approval happens via
    approve_and_render(), not automatically."""
    master_resume = load_master_resume()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM jobs WHERE status = 'scored'").fetchall()

    pending = []
    for row in rows:
        job = dict(row)
        tailored = tailor_resume(job["jd_text"] or "", master_resume)
        diff_entries = tailored.pop("diff", [])
        tailored = enforce_bullet_length(tailored, diff_entries)
        pointers = generate_positioning_pointers(job, master_resume, tailored)
        resume_additions = generate_resume_addition_suggestions(job, master_resume, diff_entries)
        conn.execute(
            "UPDATE jobs SET status = 'tailor_pending_review', tailoring_diff = ? WHERE id = ?",
            (json.dumps({
                "tailored": tailored, "diff": diff_entries,
                "pointers": pointers, "resume_additions": resume_additions,
            }), job["id"]),
        )
        conn.commit()
        pending.append((job, diff_entries, pointers, resume_additions))

    discovery_summary = discovery_summary_rows(conn)
    conn.close()
    return pending, discovery_summary


def approve_and_render(job_id):
    """Phase 2: render the PDF for a single job whose diff has already been
    reviewed (status 'tailor_pending_review'), using the tailored content
    generated and stored during generate_diffs(). Moves the job to
    'tailored' so contacts/outreach/digest can proceed for it."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM jobs WHERE id = ? AND status = 'tailor_pending_review'", (job_id,)
    ).fetchone()
    if row is None:
        conn.close()
        raise ValueError(f"Job {job_id} not found or not in 'tailor_pending_review' status")

    job = dict(row)
    stored = json.loads(job["tailoring_diff"])
    master_resume = load_master_resume()

    output_path = OUTPUT_DIR / f"{job['id']}_{job['company']}.pdf".replace("/", "_")
    render_pdf(master_resume, stored["tailored"], output_path)
    conn.execute("UPDATE jobs SET status = 'tailored' WHERE id = ?", (job["id"],))
    conn.commit()
    conn.close()
    return str(output_path)


def approve_and_render_all():
    conn = sqlite3.connect(DB_PATH)
    ids = [r[0] for r in conn.execute(
        "SELECT id FROM jobs WHERE status = 'tailor_pending_review'"
    ).fetchall()]
    conn.close()
    return [(job_id, approve_and_render(job_id)) for job_id in ids]


async def _run_followup_for_approval():
    """After a resume is approved, immediately find contacts and draft
    outreach for it — and send the consolidated digest — rather than
    waiting for a full orchestrator run's separate contacts/outreach_digest/
    consolidated_digest stages, which could be a day away. Runs the exact
    same logic those stages run, just triggered synchronously by approval
    instead of on the next scheduled pipeline run. Naturally also sweeps up
    any other already-tailored job or Way 1 draft that was still waiting,
    not just the one(s) just approved — contacts.run_contact_discovery()
    and outreach.run_outreach_drafting() are already scoped that way."""
    contact_results, err = await contacts.run_contact_discovery()
    if err:
        return f"contacts discovery errored: {err} — PDF rendered, but outreach/digest not run"
    n_drafted = outreach.run_outreach_drafting()
    digest_result = digest.send_consolidated_digest()
    return (f"{len(contact_results)} job(s) processed for contacts, {n_drafted} message(s) drafted, "
            f"digest: {digest_result}")


def approve_job(job_id):
    """The real entry point for approving a single job: render the PDF,
    then immediately do the contacts/outreach/digest work too, in one
    action — per explicit user request that this not wait on a separate
    future orchestrator run."""
    path = approve_and_render(job_id)
    followup = asyncio.run(_run_followup_for_approval())
    return path, followup


def approve_all_jobs():
    results = approve_and_render_all()
    followup = asyncio.run(_run_followup_for_approval())
    return results, followup


def run_tailoring():
    """Runs the diff-generation phase and emails the diffs for review.
    Does NOT render any PDFs — approval is a separate manual step via
    `python3 tailoring.py --approve <job_id>` or `--approve-all`."""
    pending, discovery_summary = generate_diffs()
    if pending:
        send_diff_review_email(pending, discovery_summary)
    return pending


def send_diff_review_email(pending, discovery_summary=None):
    from state import load_config

    gmail_address = os.environ.get("GMAIL_ADDRESS")
    gmail_app_password = os.environ.get("GMAIL_APP_PASSWORD")
    if not gmail_address or not gmail_app_password:
        print("  GMAIL not configured — diffs generated but review email not sent")
        return

    config = load_config()
    discovery_summary = discovery_summary or []
    body = "\n---\n\n".join(
        format_diff_summary(job, diff, pointers, resume_additions) for job, diff, pointers, resume_additions in pending
    )
    body = (
        f"{len(pending)} resume(s) tailored and awaiting your review before PDFs are built.\n"
        f"Approve with: python3 tailoring.py --approve <job_id>  (or --approve-all)\n\n---\n\n"
    ) + body

    summary_html = digest.stat_bar(
        digest.stat_pill(len(discovery_summary), "jobs scored (24h)")
        + digest.stat_pill(len(pending), "awaiting approval"),
        footer_note="Nothing is rendered or sent until you approve each job.",
    )
    sections_html = (
        _discovery_summary_html(discovery_summary)
        + digest.html_section(
            "Resume Diff + Pointers Review", digest.SECTION_COLORS["way2"], len(pending),
            "".join(_diff_job_card_html(job, diff, pointers, resume_additions)
                    for job, diff, pointers, resume_additions in pending),
        )
    )
    html_body = digest.email_shell("Job Agent — Resume Review", summary_html + sections_html)

    subject = f"[Resume Review] {len(pending)} tailored resume(s) awaiting approval"
    digest.send_digest_email(subject, body, None, gmail_address, gmail_app_password,
                              config["digest_email_to"], html_body=html_body)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--approve", metavar="JOB_ID", default=None,
                         help="Approve and render one job's PDF by job_id")
    parser.add_argument("--approve-all", action="store_true",
                         help="Approve and render all jobs currently pending review")
    args = parser.parse_args()

    if args.approve_all:
        results, followup = approve_all_jobs()
        print(f"Approved and rendered {len(results)} resumes.")
        print(followup)
    elif args.approve:
        path, followup = approve_job(args.approve)
        print(f"Approved and rendered: {path}")
        print(followup)
    else:
        pending = run_tailoring()
        print(f"Generated {len(pending)} diff(s) for review — check your email, then approve with --approve <job_id> or --approve-all.")
