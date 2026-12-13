import io
import logging
import math
from pathlib import Path
import textwrap
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    Image as RLImage,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

import config

logger = logging.getLogger("QuizBotMediaGenerator")

# =============================================================================
# FONT INITIALIZATION (PILLOW & REPORTLAB WITH NOTOSANSDEVANAGARI + DEJAVUSANS)
# =============================================================================

_RL_FONTS_REGISTERED = False
_RL_FONT_REGULAR = "Helvetica"
_RL_FONT_BOLD = "Helvetica-Bold"


def _ensure_reportlab_fonts() -> Tuple[str, str]:
    global _RL_FONTS_REGISTERED, _RL_FONT_REGULAR, _RL_FONT_BOLD
    if _RL_FONTS_REGISTERED:
        return _RL_FONT_REGULAR, _RL_FONT_BOLD

    config.ensure_fonts()
    reg_path = config.FONT_REGULAR_PATH
    bold_path = config.FONT_BOLD_PATH

    try:
        if reg_path.exists() and reg_path.stat().st_size > 10_000:
            pdfmetrics.registerFont(TTFont("NotoDevanagari", str(reg_path)))
            _RL_FONT_REGULAR = "NotoDevanagari"
        if bold_path.exists() and bold_path.stat().st_size > 10_000:
            pdfmetrics.registerFont(TTFont("NotoDevanagari-Bold", str(bold_path)))
            _RL_FONT_BOLD = "NotoDevanagari-Bold"
        elif _RL_FONT_REGULAR == "NotoDevanagari":
            _RL_FONT_BOLD = "NotoDevanagari"

        if _RL_FONT_REGULAR == "NotoDevanagari":
            pdfmetrics.registerFontFamily(
                "NotoDevanagari",
                normal="NotoDevanagari",
                bold=_RL_FONT_BOLD,
                italic="NotoDevanagari",
                boldItalic=_RL_FONT_BOLD,
            )
        _RL_FONTS_REGISTERED = True
    except Exception as exc:
        logger.warning(f"ReportLab Devanagari font registration fallback: {exc}")

    return _RL_FONT_REGULAR, _RL_FONT_BOLD


def _load_pil_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    config.ensure_fonts()
    candidates = (
        [config.FONT_BOLD_PATH, config.FONT_REGULAR_PATH]
        if bold
        else [config.FONT_REGULAR_PATH, config.FONT_BOLD_PATH]
    )
    for path in candidates:
        if path.exists() and path.stat().st_size > 10_000:
            try:
                return ImageFont.truetype(str(path), size=size)
            except Exception as exc:
                logger.warning(f"Failed loading PIL font {path}: {exc}")
    return ImageFont.load_default()


def _load_latin_pil_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    mpl_ttf_dir = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
    if bold:
        candidates = [
            mpl_ttf_dir / "DejaVuSans-Bold.ttf",
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
            mpl_ttf_dir / "DejaVuSans.ttf",
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        ]
    else:
        candidates = [
            mpl_ttf_dir / "DejaVuSans.ttf",
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
            mpl_ttf_dir / "DejaVuSans-Bold.ttf",
        ]
    for path in candidates:
        if path.exists() and path.stat().st_size > 10_000:
            try:
                return ImageFont.truetype(str(path), size=size)
            except Exception:
                pass
    return _load_pil_font(size, bold=bold)


def _is_devanagari(ch: str) -> bool:
    return "\u0900" <= ch <= "\u097f"


def _split_script_runs(text: str) -> List[Tuple[str, bool]]:
    if not text:
        return []
    runs: List[Tuple[str, bool]] = []
    cur_buf: List[str] = []
    cur_is_deva = _is_devanagari(text[0])

    for ch in text:
        if ch.isspace():
            cur_buf.append(ch)
            continue
        ch_is_deva = _is_devanagari(ch)
        if ch_is_deva != cur_is_deva and cur_buf:
            runs.append(("".join(cur_buf), cur_is_deva))
            cur_buf = [ch]
            cur_is_deva = ch_is_deva
        else:
            cur_buf.append(ch)
    if cur_buf:
        runs.append(("".join(cur_buf), cur_is_deva))
    return runs


def _measure_mixed_line(
    draw: ImageDraw.ImageDraw,
    line: str,
    latin_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    deva_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
) -> Tuple[int, int]:
    total_w = 0.0
    max_h = 0
    for seg, is_deva in _split_script_runs(line):
        f = deva_font if is_deva else latin_font
        total_w += draw.textlength(seg, font=f)
        bbox = draw.textbbox((0, 0), seg, font=f)
        max_h = max(max_h, bbox[3] - bbox[1])
    return int(round(total_w)), max_h


def _draw_mixed_line(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    line: str,
    latin_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    deva_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: Tuple[int, int, int] | Tuple[int, int, int, int],
) -> None:
    curr_x = float(x)
    for seg, is_deva in _split_script_runs(line):
        f = deva_font if is_deva else latin_font
        draw.text((curr_x, y), seg, font=f, fill=fill)
        curr_x += draw.textlength(seg, font=f)


def _escape_xml(text: Any) -> str:
    s = str(text or "")
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _draw_centered_text(
    draw: ImageDraw.ImageDraw,
    center_x: int,
    y: int,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: Tuple[int, int, int] | Tuple[int, int, int, int],
    max_width: Optional[int] = None,
    line_spacing: int = 8,
    latin_font: Optional[ImageFont.FreeTypeFont | ImageFont.ImageFont] = None,
) -> int:
    l_font = latin_font or _load_latin_pil_font(int(getattr(font, "size", 24)), bold=False)
    lines: List[str] = []
    if max_width:
        avg_char_w = max(8, int(getattr(font, "size", 24) * 0.52))
        wrap_cols = max(16, max_width // avg_char_w)
        for paragraph in text.split("\n"):
            wrapped = textwrap.wrap(paragraph, width=wrap_cols) or [""]
            lines.extend(wrapped)
    else:
        lines = text.split("\n")

    curr_y = y
    for line in lines:
        w, h = _measure_mixed_line(draw, line, l_font, font)
        _draw_mixed_line(draw, center_x - w // 2, curr_y, line, l_font, font, fill)
        curr_y += h + line_spacing
    return curr_y


# =============================================================================
# 1. WINNER CERTIFICATE GENERATOR (GOLD / SILVER / BRONZE PNG)
# =============================================================================


def generate_winner_certificate(
    rank: int,
    user_name: str,
    quiz_title: str,
    score: float,
    accuracy: float,
) -> bytes:
    width, height = 1600, 1130
    rank_int = int(rank)

    if rank_int == 1:
        theme = {
            "bg": (16, 22, 38),
            "card": (24, 33, 56),
            "primary": (245, 197, 66),      # Gold
            "secondary": (255, 232, 148),
            "accent": (212, 155, 26),
            "badge_en": "FIRST PLACE • GOLD MEDALIST",
            "badge_hi": "प्रथम स्थान • स्वर्ण पदक विजेता",
            "medal_label": "#1 GOLD",
        }
    elif rank_int == 2:
        theme = {
            "bg": (18, 25, 38),
            "card": (28, 38, 56),
            "primary": (203, 213, 225),     # Silver
            "secondary": (241, 245, 249),
            "accent": (148, 163, 184),
            "badge_en": "SECOND PLACE • SILVER MEDALIST",
            "badge_hi": "द्वितीय स्थान • रजत पदक विजेता",
            "medal_label": "#2 SILVER",
        }
    else:
        theme = {
            "bg": (26, 20, 18),
            "card": (38, 29, 26),
            "primary": (217, 138, 84),      # Bronze
            "secondary": (246, 203, 170),
            "accent": (180, 101, 52),
            "badge_en": "THIRD PLACE • BRONZE MEDALIST",
            "badge_hi": "तृतीय स्थान • कांस्य पदक विजेता",
            "medal_label": "#3 BRONZE",
        }

    img = Image.new("RGB", (width, height), theme["bg"])
    draw = ImageDraw.Draw(img)

    # Outer & inner decorative borders
    draw.rounded_rectangle(
        [36, 36, width - 36, height - 36],
        radius=28,
        fill=theme["card"],
        outline=theme["primary"],
        width=6,
    )
    draw.rounded_rectangle(
        [58, 58, width - 58, height - 58],
        radius=20,
        outline=theme["accent"],
        width=2,
    )

    # Corner ornamental rosettes
    corner_offsets = [(84, 84), (width - 84, 84), (84, height - 84), (width - 84, height - 84)]
    for cx, cy in corner_offsets:
        draw.ellipse([cx - 18, cy - 18, cx + 18, cy + 18], outline=theme["primary"], width=3)
        draw.ellipse([cx - 7, cy - 7, cx + 7, cy + 7], fill=theme["primary"])

    # Fonts (Devanagari + Latin pairs)
    font_title_en = _load_pil_font(56, bold=True)
    latin_title_en = _load_latin_pil_font(56, bold=True)
    font_title_hi = _load_pil_font(38, bold=True)
    latin_title_hi = _load_latin_pil_font(38, bold=True)
    font_badge = _load_pil_font(28, bold=True)
    latin_badge = _load_latin_pil_font(28, bold=True)
    font_sub = _load_pil_font(26, bold=False)
    latin_sub = _load_latin_pil_font(26, bold=False)
    font_name = _load_pil_font(64, bold=True)
    latin_name = _load_latin_pil_font(64, bold=True)
    font_quiz = _load_pil_font(36, bold=True)
    latin_quiz = _load_latin_pil_font(36, bold=True)
    font_metric_val = _load_pil_font(40, bold=True)
    latin_metric_val = _load_latin_pil_font(40, bold=True)
    font_metric_lbl = _load_pil_font(22, bold=False)
    latin_metric_lbl = _load_latin_pil_font(22, bold=False)
    font_footer = _load_pil_font(22, bold=False)
    latin_footer = _load_latin_pil_font(22, bold=False)

    cx = width // 2

    # Header Title (Bilingual)
    y = _draw_centered_text(
        draw, cx, 105, "CERTIFICATE OF EXCELLENCE", font_title_en, theme["primary"], latin_font=latin_title_en
    )
    y = _draw_centered_text(
        draw, cx, y + 4, "उत्कृष्टता प्रमाण पत्र", font_title_hi, theme["secondary"], latin_font=latin_title_hi
    )

    # Medal Pill Banner
    pill_w, pill_h = 760, 86
    pill_x0, pill_y0 = cx - pill_w // 2, y + 24
    draw.rounded_rectangle(
        [pill_x0, pill_y0, pill_x0 + pill_w, pill_y0 + pill_h],
        radius=43,
        fill=theme["bg"],
        outline=theme["primary"],
        width=3,
    )
    _draw_centered_text(draw, cx, pill_y0 + 12, theme["badge_en"], font_badge, theme["primary"], latin_font=latin_badge)
    _draw_centered_text(draw, cx, pill_y0 + 46, theme["badge_hi"], font_metric_lbl, theme["secondary"], latin_font=latin_metric_lbl)

    # Recipient Section
    y = pill_y0 + pill_h + 44
    y = _draw_centered_text(
        draw,
        cx,
        y,
        "This certificate is proudly awarded to / यह प्रमाण पत्र प्रदान किया जाता है:",
        font_sub,
        (203, 213, 225),
        latin_font=latin_sub,
    )

    clean_name = (user_name or "Participant").strip()[:42]
    y = _draw_centered_text(
        draw, cx, y + 18, clean_name, font_name, (255, 255, 255), max_width=1300, latin_font=latin_name
    )

    # Underline beneath winner name
    draw.line([cx - 340, y + 8, cx + 340, y + 8], fill=theme["primary"], width=3)

    # Quiz Title
    y = _draw_centered_text(
        draw,
        cx,
        y + 30,
        "For outstanding performance in / उत्कृष्ट प्रदर्शन हेतु:",
        font_sub,
        (203, 213, 225),
        latin_font=latin_sub,
    )
    clean_quiz = (quiz_title or "Competitive CBT Quiz").strip()[:85]
    y = _draw_centered_text(
        draw, cx, y + 10, clean_quiz, font_quiz, theme["secondary"], max_width=1320, latin_font=latin_quiz
    )

    # 3 Metric Cards (Rank, Score, Accuracy)
    card_y0 = 765
    card_h = 150
    card_w = 340
    gap = 45
    total_cards_w = card_w * 3 + gap * 2
    start_x = cx - total_cards_w // 2

    metrics = [
        ("RANK / स्थान", theme["medal_label"]),
        ("SCORE / प्राप्तांक", f"{float(score):.2f}"),
        ("ACCURACY / सटीकता", f"{float(accuracy):.1f}%"),
    ]

    for idx, (m_label, m_val) in enumerate(metrics):
        bx0 = start_x + idx * (card_w + gap)
        bx1 = bx0 + card_w
        draw.rounded_rectangle(
            [bx0, card_y0, bx1, card_y0 + card_h],
            radius=18,
            fill=theme["bg"],
            outline=theme["accent"],
            width=2,
        )
        _draw_centered_text(
            draw, bx0 + card_w // 2, card_y0 + 26, m_val, font_metric_val, theme["primary"], latin_font=latin_metric_val
        )
        _draw_centered_text(
            draw, bx0 + card_w // 2, card_y0 + 94, m_label, font_metric_lbl, (203, 213, 225), latin_font=latin_metric_lbl
        )

    # Footer Date & Verification Line
    date_str = datetime.now(timezone.utc).strftime("%d %B %Y")
    _draw_mixed_line(
        draw, 110, height - 118, f"Date / दिनांक: {date_str}", latin_footer, font_footer, (180, 192, 210)
    )

    sig_text = "Verified CBT Assessment Engine"
    sig_w, _ = _measure_mixed_line(draw, sig_text, latin_footer, font_footer)
    _draw_mixed_line(
        draw, width - 110 - sig_w, height - 118, sig_text, latin_footer, font_footer, theme["primary"]
    )

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# =============================================================================
# 2. VISUAL SCORECARD GENERATOR (MATPLOTLIB + PILLOW DARK MODERN REPORT CARD)
# =============================================================================


def generate_visual_scorecard(
    quiz_title: str,
    user_stats_or_leaderboard: Dict[str, Any] | List[Dict[str, Any]],
) -> bytes:
    config.ensure_fonts()

    # Keep DejaVu Sans primary for English and NotoSansDevanagari as fallback for Hindi
    try:
        from matplotlib import font_manager

        if config.FONT_REGULAR_PATH.exists():
            font_manager.fontManager.addfont(str(config.FONT_REGULAR_PATH))
            prop = font_manager.FontProperties(fname=str(config.FONT_REGULAR_PATH))
            plt.rcParams["font.sans-serif"] = ["DejaVu Sans", prop.get_name()]
            plt.rcParams["axes.unicode_minus"] = False
    except Exception as exc:
        logger.warning(f"Matplotlib Devanagari font registration warning: {exc}")

    # Normalize input (accepts either a single user stats dict or a leaderboard list)
    if isinstance(user_stats_or_leaderboard, list):
        lb_list = user_stats_or_leaderboard
        top = lb_list[0] if lb_list else {}
        correct = int(top.get("correct", 0))
        wrong = int(top.get("wrong", 0))
        unattempted = int(top.get("unattempted", 0))
        score = float(top.get("score", 0.0))
        time_taken = float(top.get("time_taken", 0.0))
        user_name = str(top.get("name", "Top Performer"))
    else:
        stats = user_stats_or_leaderboard or {}
        lb_list = stats.get("leaderboard", [])
        correct = int(stats.get("correct", 0))
        wrong = int(stats.get("wrong", 0))
        unattempted = int(stats.get("unattempted", 0))
        score = float(stats.get("score", correct))
        time_taken = float(stats.get("time_taken", 0.0))
        user_name = str(stats.get("name", "Candidate"))

    total_q = max(1, correct + wrong + unattempted)
    attempted = max(1, correct + wrong)
    accuracy = round((correct / attempted) * 100.0, 1) if (correct + wrong) > 0 else 0.0
    avg_time_per_q = round(time_taken / total_q, 2)

    # Render high-DPI dark Matplotlib figure
    fig = plt.figure(figsize=(12, 6.8), dpi=160)
    bg_hex = "#0F172A"
    panel_hex = "#1E293B"
    fig.patch.set_facecolor(bg_hex)

    # Title Banner
    clean_title = (quiz_title or "CBT Performance Report").strip()[:70]
    fig.suptitle(
        f"{clean_title}",
        fontsize=18,
        fontweight="bold",
        color="#F8FAFC",
        y=0.95,
    )
    fig.text(
        0.5,
        0.895,
        f"Candidate: {user_name}  |  Score: {score:.2f}  |  Accuracy: {accuracy:.1f}%",
        ha="center",
        fontsize=11.5,
        color="#38BDF8",
        fontweight="bold",
    )

    # Left Subplot: Donut Chart (Correct, Wrong, Skipped)
    ax1 = fig.add_axes([0.04, 0.12, 0.42, 0.70])
    ax1.set_facecolor(panel_hex)

    sizes = [correct, wrong, unattempted]
    labels = [
        f"Correct ({correct})",
        f"Wrong ({wrong})",
        f"Skipped ({unattempted})",
    ]
    slice_colors = ["#22C55E", "#EF4444", "#64748B"]

    if sum(sizes) == 0:
        sizes = [1]
        labels = ["No Attempts"]
        slice_colors = ["#475569"]

    wedges, _ = ax1.pie(
        sizes,
        colors=slice_colors,
        startangle=140,
        wedgeprops={"width": 0.38, "edgecolor": bg_hex, "linewidth": 3},
    )
    ax1.text(
        0,
        0.06,
        f"{accuracy:.1f}%",
        ha="center",
        va="center",
        fontsize=20,
        fontweight="bold",
        color="#F8FAFC",
    )
    ax1.text(
        0,
        -0.16,
        "ACCURACY",
        ha="center",
        va="center",
        fontsize=9.5,
        color="#94A3B8",
        fontweight="bold",
    )
    ax1.set_title("Response Breakdown", color="#E2E8F0", fontsize=12.5, fontweight="bold", pad=10)
    ax1.legend(
        wedges,
        labels,
        loc="lower center",
        bbox_to_anchor=(0.5, -0.13),
        ncol=3,
        frameon=False,
        fontsize=9.5,
        labelcolor="#E2E8F0",
    )

    # Right Subplot: Horizontal Bar Metrics (Accuracy %, Speed Score, Top Scorers)
    ax2 = fig.add_axes([0.52, 0.16, 0.44, 0.64])
    ax2.set_facecolor(panel_hex)

    if lb_list and len(lb_list) > 1:
        top_entries = lb_list[:5][::-1]
        bar_labels = [f"#{len(top_entries) - i} {str(e.get('name', 'User'))[:14]}" for i, e in enumerate(top_entries)]
        bar_vals = [max(0.0, float(e.get("score", 0.0))) for e in top_entries]
        bar_colors = ["#38BDF8", "#818CF8", "#A78BFA", "#F472B6", "#FBBF24"][-len(top_entries):]
        chart_heading = "Top Scorers Leaderboard"
        x_label = "Score"
    else:
        completion_pct = round(((correct + wrong) / total_q) * 100.0, 1)
        speed_efficiency = max(5.0, min(100.0, round(100.0 - (avg_time_per_q * 1.5), 1)))
        bar_labels = [
            f"Avg Time/Q ({avg_time_per_q}s)",
            f"Attempt Rate ({completion_pct}%)",
            f"Accuracy ({accuracy}%)",
        ]
        bar_vals = [speed_efficiency, completion_pct, accuracy]
        bar_colors = ["#38BDF8", "#A855F7", "#22C55E"]
        chart_heading = "Performance Metrics (%)"
        x_label = "Percentage / Index"
        ax2.set_xlim(0, 112)

    bars = ax2.barh(bar_labels, bar_vals, color=bar_colors, height=0.52, edgecolor="none")
    ax2.set_title(chart_heading, color="#E2E8F0", fontsize=12.5, fontweight="bold", pad=12)
    ax2.set_xlabel(x_label, color="#94A3B8", fontsize=10)
    ax2.tick_params(axis="x", colors="#94A3B8", labelsize=9.5)
    ax2.tick_params(axis="y", colors="#F1F5F9", labelsize=10)
    ax2.spines["top"].set_visible(False)
    ax2.spines["right"].set_visible(False)
    ax2.spines["left"].set_color("#334155")
    ax2.spines["bottom"].set_color("#334155")
    ax2.grid(axis="x", linestyle="--", alpha=0.2, color="#94A3B8")

    max_v = max(bar_vals) if bar_vals and max(bar_vals) > 0 else 100.0
    if not (lb_list and len(lb_list) > 1):
        max_v = 100.0
    for bar, val in zip(bars, bar_vals):
        ax2.text(
            val + (max_v * 0.02),
            bar.get_y() + bar.get_height() / 2,
            f"{val:.1f}",
            va="center",
            ha="left",
            color="#F8FAFC",
            fontsize=9.5,
            fontweight="bold",
        )

    # Footer bar
    fig.text(
        0.5,
        0.025,
        f"Total Questions: {total_q}  •  Total Time: {time_taken:.1f}s  •  Avg Time/Question: {avg_time_per_q:.2f}s",
        ha="center",
        fontsize=9.5,
        color="#94A3B8",
    )

    raw_buf = io.BytesIO()
    fig.savefig(raw_buf, format="PNG", facecolor=fig.get_facecolor())
    plt.close(fig)

    # Post-process with Pillow to add crisp rounded border frame
    raw_buf.seek(0)
    pil_img = Image.open(raw_buf).convert("RGB")
    framed = Image.new("RGB", (pil_img.width + 24, pil_img.height + 24), (15, 23, 42))
    framed.paste(pil_img, (12, 12))
    draw = ImageDraw.Draw(framed)
    draw.rounded_rectangle(
        [4, 4, framed.width - 5, framed.height - 5],
        radius=18,
        outline=(56, 189, 248),
        width=3,
    )

    out_buf = io.BytesIO()
    framed.save(out_buf, format="PNG", optimize=True)
    return out_buf.getvalue()


# =============================================================================
# 3. BRANDED TEST PDF GENERATOR (3 LAYOUT STYLES + WATERMARK + LOGO + HINDI)
# =============================================================================


def generate_branded_test_pdf(
    quiz_data: Dict[str, Any],
    layout_style: int = 1,
    header_title: str = "",
    series_name: str = "",
    watermark_text: str = "",
    logo_bytes: Optional[bytes] = None,
) -> bytes:
    reg_font, bold_font = _ensure_reportlab_fonts()
    style_mode = int(layout_style) if int(layout_style) in (1, 2, 3) else 1

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=header_title or quiz_data.get("title", "CBT Practice Set"),
    )

    styles = getSampleStyleSheet()
    style_series = ParagraphStyle(
        "SeriesHeader",
        parent=styles["Normal"],
        fontName=bold_font,
        fontSize=10,
        leading=14,
        textColor=colors.HexColor("#1D4ED8"),
        alignment=TA_CENTER,
        spaceAfter=2,
    )
    style_main_title = ParagraphStyle(
        "MainTitle",
        parent=styles["Title"],
        fontName=bold_font,
        fontSize=16,
        leading=21,
        textColor=colors.HexColor("#0F172A"),
        alignment=TA_CENTER,
        spaceAfter=4,
    )
    style_meta = ParagraphStyle(
        "MetaInfo",
        parent=styles["Normal"],
        fontName=reg_font,
        fontSize=9.5,
        leading=13,
        textColor=colors.HexColor("#475569"),
        alignment=TA_CENTER,
        spaceAfter=8,
    )
    style_question = ParagraphStyle(
        "QuestionText",
        parent=styles["Normal"],
        fontName=bold_font,
        fontSize=10.5,
        leading=15,
        textColor=colors.HexColor("#0F172A"),
        spaceBefore=6,
        spaceAfter=4,
    )
    style_option = ParagraphStyle(
        "OptionText",
        parent=styles["Normal"],
        fontName=reg_font,
        fontSize=10,
        leading=14,
        leftIndent=12,
        textColor=colors.HexColor("#1E293B"),
        spaceAfter=2,
    )
    style_option_correct = ParagraphStyle(
        "OptionCorrectText",
        parent=styles["Normal"],
        fontName=bold_font,
        fontSize=10,
        leading=14,
        leftIndent=12,
        textColor=colors.HexColor("#15803D"),
        backColor=colors.HexColor("#DCFCE7"),
        spaceAfter=2,
    )
    style_answer_line = ParagraphStyle(
        "AnswerLine",
        parent=styles["Normal"],
        fontName=bold_font,
        fontSize=10,
        leading=14,
        leftIndent=12,
        textColor=colors.HexColor("#15803D"),
        spaceBefore=2,
        spaceAfter=3,
    )
    style_explanation = ParagraphStyle(
        "ExplanationBox",
        parent=styles["Normal"],
        fontName=reg_font,
        fontSize=9.5,
        leading=13.5,
        leftIndent=12,
        rightIndent=8,
        textColor=colors.HexColor("#1E3A8A"),
        backColor=colors.HexColor("#EFF6FF"),
        borderPadding=(5, 6, 5, 6),
        spaceBefore=3,
        spaceAfter=6,
    )

    story: List[Any] = []

    # Optional Logo at top
    if logo_bytes:
        try:
            logo_reader = ImageReader(io.BytesIO(logo_bytes))
            iw, ih = logo_reader.getSize()
            max_h = 18 * mm
            scale = max_h / float(ih) if ih > 0 else 1.0
            rl_logo = RLImage(io.BytesIO(logo_bytes), width=iw * scale, height=max_h)
            rl_logo.hAlign = "CENTER"
            story.append(rl_logo)
            story.append(Spacer(1, 4))
        except Exception as exc:
            logger.warning(f"Skipping invalid logo_bytes in PDF generation: {exc}")

    # Branded Header Banner
    top_series = (series_name or quiz_data.get("topic") or "COMPETITIVE EXAM TEST SERIES").strip()
    top_title = (header_title or quiz_data.get("title") or "Practice Question Paper").strip()
    questions = quiz_data.get("questions", [])
    timer_sec = int(quiz_data.get("timer", 30))
    neg_mark = float(quiz_data.get("negative_marking", 0.0))

    header_rows: List[List[Any]] = []
    if top_series:
        header_rows.append([Paragraph(_escape_xml(top_series.upper()), style_series)])
    header_rows.append([Paragraph(_escape_xml(top_title), style_main_title)])
    meta_line = (
        f"Total Questions: {len(questions)}  |  Timer: {timer_sec}s/Q  |  "
        f"Negative Marking: -{neg_mark:.2f}  |  Quiz ID: {_escape_xml(quiz_data.get('quiz_id', 'CBT'))}"
    )
    header_rows.append([Paragraph(meta_line, style_meta)])

    header_table = Table(header_rows, colWidths=[doc.width])
    header_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
                ("BOX", (0, 0), (-1, -1), 1.2, colors.HexColor("#1D4ED8")),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ]
        )
    )
    story.append(header_table)
    story.append(Spacer(1, 10))

    # Render Questions according to Layout Style (1, 2, or 3)
    opt_letters = ["A", "B", "C", "D"]
    for idx, item in enumerate(questions, start=1):
        q_text = _escape_xml(item.get("q", ""))
        options = item.get("options", ["", "", "", ""])
        ans_idx = int(item.get("answer_idx", 0))
        if ans_idx < 0 or ans_idx >= len(options):
            ans_idx = 0

        story.append(Paragraph(f"Q{idx}. {q_text}", style_question))

        for o_idx in range(min(4, len(options))):
            letter = opt_letters[o_idx]
            opt_val = _escape_xml(options[o_idx])
            if style_mode == 1 and o_idx == ans_idx:
                story.append(
                    Paragraph(f"({letter}) {opt_val}  ✔", style_option_correct)
                )
            else:
                story.append(Paragraph(f"({letter}) {opt_val}", style_option))

        correct_letter = opt_letters[ans_idx] if ans_idx < 4 else "A"
        correct_opt_text = _escape_xml(options[ans_idx]) if options else ""

        if style_mode == 2:
            story.append(
                Paragraph(
                    f"Answer: ({correct_letter}) {correct_opt_text}",
                    style_answer_line,
                )
            )
        elif style_mode == 3:
            story.append(
                Paragraph(
                    f"Answer: ({correct_letter}) {correct_opt_text}",
                    style_answer_line,
                )
            )
            exp_hi = str(item.get("explanation_hi", "")).strip()
            exp_en = str(item.get("explanation_en", "")).strip()
            exp_parts: List[str] = []
            if exp_hi:
                exp_parts.append(f"<b>व्याख्या (Hindi):</b> {_escape_xml(exp_hi)}")
            if exp_en:
                exp_parts.append(f"<b>Explanation (English):</b> {_escape_xml(exp_en)}")
            if not exp_parts:
                exp_parts.append(
                    f"<b>Explanation:</b> Correct option is ({correct_letter}) {correct_opt_text}."
                )
            story.append(Paragraph("<br/>".join(exp_parts), style_explanation))

        story.append(Spacer(1, 5))

    # Page Canvas Hook: Diagonal Semi-Transparent Watermark + Page Footer
    wm_clean = (watermark_text or top_series or "").strip()

    def _draw_page_decorations(canvas_obj: Any, doc_obj: Any) -> None:
        canvas_obj.saveState()
        page_w, page_h = A4

        # Diagonal semi-transparent watermark
        if wm_clean:
            canvas_obj.saveState()
            canvas_obj.translate(page_w / 2.0, page_h / 2.0)
            canvas_obj.rotate(38)
            try:
                canvas_obj.setFillAlpha(0.11)
            except Exception:
                pass
            canvas_obj.setFillColor(colors.HexColor("#64748B"))
            wm_font_size = 44 if len(wm_clean) <= 22 else 32
            canvas_obj.setFont(bold_font, wm_font_size)
            canvas_obj.drawCentredString(0, 0, wm_clean)
            canvas_obj.restoreState()

        # Subtle footer with page number
        canvas_obj.setFont(reg_font, 8.5)
        canvas_obj.setFillColor(colors.HexColor("#64748B"))
        canvas_obj.drawString(16 * mm, 10 * mm, top_title[:65])
        canvas_obj.drawRightString(page_w - 16 * mm, 10 * mm, f"Page {doc_obj.page}")
        canvas_obj.restoreState()

    doc.build(story, onFirstPage=_draw_page_decorations, onLaterPages=_draw_page_decorations)
    return buf.getvalue()
