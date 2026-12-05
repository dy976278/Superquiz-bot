import io
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

import fitz  # PyMuPDF
import pandas as pd

import ai_engine

logger = logging.getLogger("QuizBotParsers")

# =============================================================================
# REGEX PATTERNS FOR BULK TEXT PARSING (HINDI, ENGLISH, HINGLISH, EMOJIS)
# =============================================================================

_EMOJI_NOISE_RE = re.compile(
    r"[\U0001F300-\U0001F9FF\U00002600-\U000026FF\U00002700-\U000027BF\uFE0F\u200D]+"
)

# Matches question start: Q1., Q.1, Q1), 1., 1), [1], प्रश्न 1., प्र.1, प्र 1:, Que 1.
_QUESTION_START_RE = re.compile(
    r"^\s*(?:[\*\-\•\👉\📌\🔹\🔸\❓\📝]+\s*)?"
    r"(?:Q(?:ue(?:stion)?)?\.?\s*\d+|प्रश्न\s*(?:सं\.?|संख्या)?\s*\d+|प्र\.?\s*\d+|\[\d+\]|\d+)"
    r"\s*[\.\)\:\-\]]\s*(.+)$",
    re.IGNORECASE,
)

# Matches standalone answer line: Ans: B, Answer: (C), Correct Answer - D, उत्तर: B, सही उत्तर: (क), Ans - 2
_ANSWER_LINE_RE = re.compile(
    r"^\s*(?:[\*\-\•\✅\✔\☑️\🎯\👉\🔑\💡]+\s*)?"
    r"(?:Correct\s+Ans(?:wer)?|Ans(?:wer)?|Key|सही\s*उत्तर|उत्तर|उ\.?)"
    r"\s*[\:\-\=\>\)]\s*\(?([A-Da-d1-4कखगघ])\)?(?:[\.\)\s\-]+(.*))?$",
    re.IGNORECASE,
)

# Matches explanation line: Exp: ..., Explanation: ..., Sol: ..., Solution: ..., व्याख्या: ..., हल: ...
_EXPLANATION_LINE_RE = re.compile(
    r"^\s*(?:[\*\-\•\💡\📖\📝\🔍]+\s*)?"
    r"(?:Exp(?:lanation)?|Sol(?:ution)?|Note|व्याख्या|स्पष्टीकरण|हल|विवरण)"
    r"\s*[\:\-\=\>]\s*(.+)$",
    re.IGNORECASE,
)

# Matches single option at start of line: (A) text, A. text, a) text, [A] text, 1) text, (क) text
_SINGLE_OPTION_RE = re.compile(
    r"^\s*(?:[\*\-\•]+\s*)?"
    r"(?:\(([A-Da-d1-4कखगघ])\)|\[([A-Da-d1-4कखगघ])\]|([A-Da-d1-4कखगघ])[\.\)\:\-])"
    r"\s*(.+)$"
)

# Matches multiple inline options on one line: (A) foo  (B) bar  (C) baz  (D) qux
_INLINE_OPTION_TOKEN_RE = re.compile(
    r"(?:^|\s{1,}|\t+)(?:\(([A-Da-d1-4कखगघ])\)|\[([A-Da-d1-4कखगघ])\]|([A-Da-d1-4कखगघ])[\.\)])\s*"
)

# Matches tick symbols indicating correct answer inside option text
_TICK_MARKER_RE = re.compile(r"(?:✔|✅|☑|✓|\[\s*✔\s*\]|\(\s*✔\s*\)|\(\s*correct\s*\)|\(\s*ans\s*\))", re.IGNORECASE)

_LETTER_TO_IDX: Dict[str, int] = {
    "a": 0,
    "1": 0,
    "क": 0,
    "b": 1,
    "2": 1,
    "ख": 1,
    "c": 2,
    "3": 2,
    "ग": 2,
    "d": 3,
    "4": 3,
    "घ": 3,
}


def _map_label_to_idx(label: str) -> Optional[int]:
    if not label:
        return None
    cleaned = label.strip().lower()
    return _LETTER_TO_IDX.get(cleaned)


def _strip_tick_and_detect(text: str) -> Tuple[str, bool]:
    has_tick = bool(_TICK_MARKER_RE.search(text))
    cleaned = _TICK_MARKER_RE.sub("", text).strip()
    return cleaned, has_tick


def _is_devanagari_dominant(text: str) -> bool:
    dev_chars = sum(1 for ch in text if "\u0900" <= ch <= "\u097F")
    latin_chars = sum(1 for ch in text if ("a" <= ch.lower() <= "z"))
    return dev_chars > latin_chars


def _split_inline_options(line: str) -> List[Tuple[int, str]]:
    matches = list(_INLINE_OPTION_TOKEN_RE.finditer(line))
    if len(matches) < 2:
        return []

    parsed: List[Tuple[int, str]] = []
    for i, m in enumerate(matches):
        lbl = m.group(1) or m.group(2) or m.group(3) or ""
        idx = _map_label_to_idx(lbl)
        if idx is None:
            continue
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(line)
        val = line[start:end].strip()
        if val:
            parsed.append((idx, val))
    return parsed


def _finalize_question_block(block: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    q_text = " ".join(block.get("q_lines", [])).strip()
    if not q_text:
        return None

    opts_map: Dict[int, str] = block.get("options_map", {})
    if len(opts_map) < 4:
        return None

    options: List[str] = []
    tick_idx: Optional[int] = None
    for idx in range(4):
        raw_opt = opts_map.get(idx, "").strip()
        if not raw_opt:
            return None
        clean_opt, has_tick = _strip_tick_and_detect(raw_opt)
        if has_tick and tick_idx is None:
            tick_idx = idx
        options.append(clean_opt or raw_opt)

    ans_idx: Optional[int] = block.get("answer_idx")
    if ans_idx is None and tick_idx is not None:
        ans_idx = tick_idx
    if ans_idx is None or ans_idx < 0 or ans_idx > 3:
        ans_idx = 0

    exp_raw = " ".join(block.get("exp_lines", [])).strip()
    exp_hi = ""
    exp_en = ""
    if exp_raw:
        if _is_devanagari_dominant(exp_raw):
            exp_hi = exp_raw
        else:
            exp_en = exp_raw

    return {
        "q": q_text,
        "options": options,
        "answer_idx": ans_idx,
        "explanation_hi": exp_hi,
        "explanation_en": exp_en,
    }


# =============================================================================
# 1. BULK TEXT PARSER (100+ QUESTIONS IN HINDI, ENGLISH, HINGLISH, EMOJIS)
# =============================================================================


def parse_bulk_text(raw_text: str) -> List[Dict[str, Any]]:
    if not raw_text or not raw_text.strip():
        return []

    lines = raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    questions: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    state = "IDLE"  # IDLE | QUESTION | OPTIONS | EXPLANATION

    def _start_new_question(first_line: str) -> Dict[str, Any]:
        clean_q, _ = _strip_tick_and_detect(first_line)
        return {
            "q_lines": [clean_q] if clean_q else [],
            "options_map": {},
            "answer_idx": None,
            "exp_lines": [],
            "last_opt_idx": None,
        }

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue

        # Skip pure separator lines like "-----" or "====="
        if re.fullmatch(r"[\-\=\_\*\~\.\s]{3,}", line):
            continue

        # Check Answer line
        ans_match = _ANSWER_LINE_RE.match(line)
        if ans_match and current is not None:
            lbl = ans_match.group(1)
            mapped = _map_label_to_idx(lbl)
            if mapped is not None:
                current["answer_idx"] = mapped
            trailing = (ans_match.group(2) or "").strip()
            if trailing:
                exp_inline = _EXPLANATION_LINE_RE.match(trailing)
                if exp_inline:
                    current["exp_lines"].append(exp_inline.group(1).strip())
                    state = "EXPLANATION"
            continue

        # Check Explanation line
        exp_match = _EXPLANATION_LINE_RE.match(line)
        if exp_match and current is not None:
            current["exp_lines"].append(exp_match.group(1).strip())
            state = "EXPLANATION"
            continue

        # Check Question start
        q_match = _QUESTION_START_RE.match(line)
        if q_match:
            # Distinguish numbered option "1. Option" from numbered question "1. Question"
            is_numbered_opt = (
                re.match(r"^\s*[1-4][\.\)]\s*", line) is not None
                and current is not None
                and state in ("QUESTION", "OPTIONS")
                and len(current["options_map"]) < 4
                and current["answer_idx"] is None
                and not current["exp_lines"]
            )
            if not is_numbered_opt:
                if current is not None:
                    finalized = _finalize_question_block(current)
                    if finalized:
                        questions.append(finalized)
                current = _start_new_question(q_match.group(1).strip())
                state = "QUESTION"
                continue

        if current is None:
            # Start implicit first question if text starts without Q1.
            cleaned_start = _EMOJI_NOISE_RE.sub("", line).strip()
            if cleaned_start:
                current = _start_new_question(cleaned_start)
                state = "QUESTION"
            continue

        # Check multiple inline options on same line (e.g., "(A) X  (B) Y  (C) Z  (D) W")
        inline_opts = _split_inline_options(line)
        if len(inline_opts) >= 2:
            for idx, val in inline_opts:
                current["options_map"][idx] = val
                current["last_opt_idx"] = idx
            state = "OPTIONS"
            continue

        # Check single option line
        opt_match = _SINGLE_OPTION_RE.match(line)
        if opt_match:
            lbl = opt_match.group(1) or opt_match.group(2) or opt_match.group(3) or ""
            opt_idx = _map_label_to_idx(lbl)
            opt_text = opt_match.group(4).strip()
            if opt_idx is not None and opt_text:
                # Handle case where two options sit on same line without double spaces
                sub_inline = _split_inline_options(line)
                if len(sub_inline) >= 2:
                    for s_idx, s_val in sub_inline:
                        current["options_map"][s_idx] = s_val
                        current["last_opt_idx"] = s_idx
                else:
                    current["options_map"][opt_idx] = opt_text
                    current["last_opt_idx"] = opt_idx
                state = "OPTIONS"
                continue

        # Continuation lines based on current state
        if state == "EXPLANATION":
            current["exp_lines"].append(line)
        elif state == "OPTIONS" and current["last_opt_idx"] is not None:
            # If all 4 options and answer are already parsed, trailing text is likely a new unnumbered question
            if len(current["options_map"]) >= 4 and current["answer_idx"] is not None:
                finalized = _finalize_question_block(current)
                if finalized:
                    questions.append(finalized)
                current = _start_new_question(line)
                state = "QUESTION"
            else:
                prev_idx = current["last_opt_idx"]
                current["options_map"][prev_idx] = f"{current['options_map'][prev_idx]} {line}".strip()
        else:
            current["q_lines"].append(line)

    if current is not None:
        finalized = _finalize_question_block(current)
        if finalized:
            questions.append(finalized)

    return questions


# =============================================================================
# 2. SPREADSHEET PARSER (.CSV & .XLSX)
# =============================================================================


def _match_column(columns: List[str], candidates: List[str]) -> Optional[str]:
    norm_map = {re.sub(r"[^a-z0-9\u0900-\u097F]", "", str(col).lower()): col for col in columns}
    for cand in candidates:
        cand_norm = re.sub(r"[^a-z0-9\u0900-\u097F]", "", cand.lower())
        if cand_norm in norm_map:
            return norm_map[cand_norm]
    for cand in candidates:
        cand_norm = re.sub(r"[^a-z0-9\u0900-\u097F]", "", cand.lower())
        for key, orig in norm_map.items():
            if cand_norm and cand_norm in key:
                return orig
    return None


def _resolve_spreadsheet_answer(raw_ans: Any, options: List[str]) -> int:
    if raw_ans is None or (isinstance(raw_ans, float) and pd.isna(raw_ans)):
        return 0
    ans_str = str(raw_ans).strip()
    if not ans_str:
        return 0

    # Check direct label like A, B, C, D, 1, 2, 3, 4, (B), Option C, क, ख
    clean_lbl = re.sub(r"^(?:option|opt|ans|answer|विकल्प)\s*", "", ans_str, flags=re.IGNORECASE)
    clean_lbl = clean_lbl.strip("().[]-: ")
    mapped = _map_label_to_idx(clean_lbl)
    if mapped is not None:
        return mapped

    # Check if answer cell contains exact text matching one of the 4 options
    ans_lower = ans_str.lower()
    for idx, opt in enumerate(options):
        if opt.strip().lower() == ans_lower:
            return idx

    return 0


def parse_spreadsheet(file_bytes: bytes, filename: str) -> List[Dict[str, Any]]:
    if not file_bytes:
        return []

    fname_lower = filename.strip().lower()
    buffer = io.BytesIO(file_bytes)

    if fname_lower.endswith(".csv"):
        df = None
        for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin1"):
            try:
                buffer.seek(0)
                df = pd.read_csv(buffer, encoding=encoding)
                break
            except Exception:
                continue
        if df is None:
            raise ValueError("Unable to decode CSV file. Ensure UTF-8 encoding.")
    elif fname_lower.endswith((".xlsx", ".xls")):
        buffer.seek(0)
        df = pd.read_excel(buffer, engine="openpyxl")
    else:
        raise ValueError("Unsupported spreadsheet format. Please upload .csv or .xlsx.")

    if df.empty:
        return []

    cols = [str(c) for c in df.columns]
    q_col = _match_column(cols, ["question", "questions", "q", "ques", "mcq", "प्रश्न", "सवाल"])
    opt_a_col = _match_column(cols, ["optiona", "opta", "option1", "opt1", "a", "choicea", "विकल्पa", "विकल्प1"])
    opt_b_col = _match_column(cols, ["optionb", "optb", "option2", "opt2", "b", "choiceb", "विकल्पb", "विकल्प2"])
    opt_c_col = _match_column(cols, ["optionc", "optc", "option3", "opt3", "c", "choicec", "विकल्पc", "विकल्प3"])
    opt_d_col = _match_column(cols, ["optiond", "optd", "option4", "opt4", "d", "choiced", "विकल्पd", "विकल्प4"])
    ans_col = _match_column(cols, ["answer", "ans", "correctanswer", "correct", "key", "rightanswer", "उत्तर", "सहीउत्तर"])
    exp_col = _match_column(cols, ["explanation", "exp", "solution", "sol", "details", "description", "व्याख्या", "हल"])
    exp_hi_col = _match_column(cols, ["explanationhi", "exphi", "hindisolution", "व्याख्याहिंदी"])
    exp_en_col = _match_column(cols, ["explanationen", "expen", "englishsolution"])

    # Fallback positional columns if header names were missing/non-standard
    if not (q_col and opt_a_col and opt_b_col and opt_c_col and opt_d_col):
        if len(cols) >= 6:
            q_col, opt_a_col, opt_b_col, opt_c_col, opt_d_col, ans_col = cols[:6]
            if len(cols) >= 7 and not exp_col:
                exp_col = cols[6]
        else:
            raise ValueError(
                "Spreadsheet must contain columns: Question, Option A, Option B, Option C, Option D, Answer."
            )

    parsed_questions: List[Dict[str, Any]] = []
    for _, row in df.iterrows():
        q_val = row.get(q_col)
        if q_val is None or (isinstance(q_val, float) and pd.isna(q_val)):
            continue
        q_text = str(q_val).strip()
        if not q_text or q_text.lower() == "nan":
            continue

        opts: List[str] = []
        valid_row = True
        for col in (opt_a_col, opt_b_col, opt_c_col, opt_d_col):
            val = row.get(col)
            if val is None or (isinstance(val, float) and pd.isna(val)):
                valid_row = False
                break
            opt_str = str(val).strip()
            if not opt_str or opt_str.lower() == "nan":
                valid_row = False
                break
            opts.append(opt_str)

        if not valid_row or len(opts) < 4:
            continue

        ans_idx = _resolve_spreadsheet_answer(row.get(ans_col) if ans_col else None, opts)

        exp_hi = ""
        exp_en = ""
        if exp_hi_col and pd.notna(row.get(exp_hi_col)):
            exp_hi = str(row.get(exp_hi_col)).strip()
        if exp_en_col and pd.notna(row.get(exp_en_col)):
            exp_en = str(row.get(exp_en_col)).strip()

        if not exp_hi and not exp_en and exp_col and pd.notna(row.get(exp_col)):
            exp_text = str(row.get(exp_col)).strip()
            if exp_text and exp_text.lower() != "nan":
                if _is_devanagari_dominant(exp_text):
                    exp_hi = exp_text
                else:
                    exp_en = exp_text

        parsed_questions.append(
            {
                "q": q_text,
                "options": opts,
                "answer_idx": ans_idx,
                "explanation_hi": exp_hi,
                "explanation_en": exp_en,
            }
        )

    return parsed_questions


# =============================================================================
# 3. PDF PARSER (DIGITAL TEXT + AUTO SCANNED PAGE DETECTION -> GEMINI VISION OCR)
# =============================================================================


async def parse_pdf_file(file_bytes: bytes, max_ocr_pages: int = 30) -> List[Dict[str, Any]]:
    if not file_bytes:
        return []

    doc = fitz.open(stream=file_bytes, filetype="pdf")
    digital_text_chunks: List[str] = []
    scanned_page_images: List[bytes] = []

    try:
        total_pages = len(doc)
        for page_num in range(total_pages):
            page = doc[page_num]
            page_text = (page.get_text("text") or "").strip()
            alnum_count = sum(1 for ch in page_text if ch.isalnum() or ("\u0900" <= ch <= "\u097F"))

            # Detect scanned/image-heavy pages (very low extractable text density)
            if alnum_count < 80:
                if len(scanned_page_images) < max_ocr_pages:
                    # Render at ~200 DPI (2.75x scale from 72 DPI) for crisp Hindi & English OCR
                    matrix = fitz.Matrix(2.75, 2.75)
                    pix = page.get_pixmap(matrix=matrix, alpha=False)
                    scanned_page_images.append(pix.tobytes("png"))
            else:
                digital_text_chunks.append(page_text)
    finally:
        doc.close()

    results: List[Dict[str, Any]] = []
    seen_questions: set[str] = set()

    # 1. Parse digital pages via fast deterministic regex parser
    if digital_text_chunks:
        combined_text = "\n".join(digital_text_chunks)
        digital_mcqs = parse_bulk_text(combined_text)
        for item in digital_mcqs:
            key = item["q"].strip().lower()
            if key not in seen_questions:
                seen_questions.add(key)
                results.append(item)

        # Fallback: if digital text had custom layout that regex couldn't segment into MCQs,
        # render first pages for Vision OCR if no questions were extracted
        if not results and not scanned_page_images:
            doc_fallback = fitz.open(stream=file_bytes, filetype="pdf")
            try:
                for p_idx in range(min(len(doc_fallback), max_ocr_pages)):
                    pix = doc_fallback[p_idx].get_pixmap(matrix=fitz.Matrix(2.5, 2.5), alpha=False)
                    scanned_page_images.append(pix.tobytes("png"))
            finally:
                doc_fallback.close()

    # 2. Process scanned/image-based pages in batches via Gemini 2.5 Flash Vision OCR
    if scanned_page_images:
        logger.info(f"Sending {len(scanned_page_images)} scanned PDF page(s) to Gemini Vision OCR...")
        ocr_mcqs = await ai_engine.extract_mcq_from_image(scanned_page_images)
        for item in ocr_mcqs:
            key = item["q"].strip().lower()
            if key not in seen_questions:
                seen_questions.add(key)
                results.append(item)

    return results


# =============================================================================
# 4. IMAGE / SCREENSHOT PARSER (GEMINI VISION OCR)
# =============================================================================


async def parse_images(image_bytes_list: List[bytes]) -> List[Dict[str, Any]]:
    if not image_bytes_list:
        return []
    return await ai_engine.extract_mcq_from_image(image_bytes_list)
