import asyncio
import json
import logging
import random
import re
from typing import Any, Callable, Coroutine, Dict, List, Optional, TypeVar

from google import genai
from google.genai import types
from google.genai.errors import APIError
from pydantic import BaseModel, Field

import config

logger = logging.getLogger("QuizBotAIEngine")

MODEL_NAME = "gemini-4-hydrogen"
T = TypeVar("T")


# =============================================================================
# PYDANTIC STRUCTURED OUTPUT SCHEMAS
# =============================================================================


class MCQItemSchema(BaseModel):
    q: str = Field(..., description="The complete multiple-choice question text.")
    options: List[str] = Field(
        ...,
        min_length=4,
        max_length=4,
        description="Exactly 4 distinct answer choices [Option A, Option B, Option C, Option D].",
    )
    answer_idx: int = Field(
        ...,
        ge=0,
        le=3,
        description="Zero-based index (0, 1, 2, or 3) of the single correct option.",
    )
    explanation_hi: str = Field(
        ...,
        description="Crisp, accurate explanation in Hindi (Devanagari script).",
    )
    explanation_en: str = Field(
        ...,
        description="Crisp, accurate explanation in English.",
    )


class MCQBatchResponse(BaseModel):
    questions: List[MCQItemSchema] = Field(
        default_factory=list,
        description="List of extracted or generated multiple-choice questions.",
    )


class BilingualExplanationSchema(BaseModel):
    explanation_hi: str = Field(
        ...,
        description="Crisp, exam-oriented explanation in Hindi (Devanagari script).",
    )
    explanation_en: str = Field(
        ...,
        description="Crisp, exam-oriented explanation in English.",
    )


# =============================================================================
# CLIENT & RETRY ENGINE
# =============================================================================


def _get_client() -> genai.Client:
    if not config.GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not configured in environment variables.")
    return genai.Client(api_key=config.GEMINI_API_KEY)


def _is_rate_limit_error(exc: Exception) -> bool:
    if isinstance(exc, APIError):
        code = getattr(exc, "code", None)
        if code in (429, 503):
            return True
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "429",
            "resource_exhausted",
            "rate limit",
            "quota",
            "too many requests",
            "503",
            "unavailable",
        )
    )


async def _call_with_exponential_backoff(
    coro_factory: Callable[[], Coroutine[Any, Any, T]],
    max_retries: int = 6,
    base_delay: float = 2.0,
    max_delay: float = 60.0,
) -> T:
    attempt = 0
    while True:
        try:
            return await coro_factory()
        except Exception as exc:
            attempt += 1
            if not _is_rate_limit_error(exc) or attempt > max_retries:
                logger.error(f"Gemini API call failed after {attempt} attempt(s): {exc}")
                raise

            jitter = random.uniform(0.25, 1.25)
            delay = min(max_delay, base_delay * (2 ** (attempt - 1)) + jitter)
            logger.warning(
                f"Rate limit / transient error (HTTP 429/503) on attempt {attempt}/{max_retries}. "
                f"Retrying in {delay:.2f}s... Error: {exc}"
            )
            await asyncio.sleep(delay)


def _clean_and_normalize_mcq(raw_item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    q_text = str(raw_item.get("q", "")).strip()
    if not q_text:
        return None

    raw_opts = raw_item.get("options", [])
    if not isinstance(raw_opts, list) or len(raw_opts) < 4:
        return None

    cleaned_opts: List[str] = []
    for opt in raw_opts[:4]:
        # Strip accidental "A) ", "(a) ", "1. " prefixes if model included them
        opt_str = re.sub(r"^(?:\(?[A-Da-d1-4]\)|[A-Da-d1-4][\.\:\-])\s*", "", str(opt).strip())
        cleaned_opts.append(opt_str or str(opt).strip())

    if any(not o for o in cleaned_opts):
        return None

    try:
        ans_idx = int(raw_item.get("answer_idx", 0))
    except (TypeError, ValueError):
        ans_idx = 0

    if ans_idx < 0 or ans_idx > 3:
        ans_idx = 0

    exp_hi = str(raw_item.get("explanation_hi", "")).strip()
    exp_en = str(raw_item.get("explanation_en", "")).strip()

    return {
        "q": q_text,
        "options": cleaned_opts,
        "answer_idx": ans_idx,
        "explanation_hi": exp_hi,
        "explanation_en": exp_en,
    }


def _parse_response_json(response: types.GenerateContentResponse) -> Dict[str, Any]:
    if getattr(response, "parsed", None) is not None:
        parsed_obj = response.parsed
        if isinstance(parsed_obj, BaseModel):
            return parsed_obj.model_dump()
        if isinstance(parsed_obj, dict):
            return parsed_obj

    text = (response.text or "").strip()
    if not text:
        return {}

    # Strip markdown code fences if present
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    return json.loads(text)


# =============================================================================
# 1. EXAM QUESTION GENERATOR (BATCHED FOR 10-100 QUESTIONS WITHOUT TRUNCATION)
# =============================================================================


async def _generate_single_batch(
    client: genai.Client,
    exam_name: str,
    topic: str,
    difficulty: str,
    language: str,
    batch_count: int,
    existing_questions: List[str],
) -> List[Dict[str, Any]]:
    lang_norm = language.strip().lower()
    if "bilingual" in lang_norm or ("hindi" in lang_norm and "eng" in lang_norm):
        lang_instruction = (
            "Write BOTH the question ('q') and each of the 4 options ('options') in Bilingual format: "
            "English first followed by Hindi (Devanagari) separated by ' / ' or newline "
            "(e.g., 'What is the capital of Bihar? / बिहार की राजधानी क्या है?')."
        )
    elif "hindi" in lang_norm or "हिन्दी" in lang_norm or "हिंदी" in lang_norm:
        lang_instruction = (
            "Write the question ('q') and all 4 options ('options') strictly in pure, natural Hindi (Devanagari script). "
            "Use standard competitive exam Hindi terminology."
        )
    else:
        lang_instruction = (
            "Write the question ('q') and all 4 options ('options') strictly in clear, formal English."
        )

    avoid_block = ""
    if existing_questions:
        recent_titles = existing_questions[-40:]
        joined = "\n".join(f"- {q[:140]}" for q in recent_titles)
        avoid_block = (
            "\nCRITICAL UNIQUENESS CONSTRAINT: Do NOT repeat or paraphrase any of these already-generated questions:\n"
            f"{joined}\n"
        )

    prompt = f"""You are an expert Indian Competitive Examination Paper Setter specializing in {exam_name}.
Generate exactly {batch_count} authentic, high-yield Multiple Choice Questions (MCQs) on the topic: "{topic}".

EXAMINATION PROFILE:
- Target Exam: {exam_name} (match exact pattern, depth, factual rigor, and trap-option style of {exam_name}).
- Difficulty Level: {difficulty}.
- Question & Option Language Rule: {lang_instruction}

STRICT OUTPUT REQUIREMENTS:
1. Generate exactly {batch_count} distinct MCQs.
2. Each question MUST have exactly 4 plausible, non-overlapping options (do NOT prefix options with A., B., C., D.).
3. 'answer_idx' MUST be the exact 0-based integer index (0, 1, 2, or 3) of the single unambiguously correct option. Double-check every factual answer before finalizing.
4. Regardless of the question language, ALWAYS provide BOTH:
   - 'explanation_hi': Crisp, accurate 2-3 sentence explanation in Hindi (Devanagari) explaining why the correct option is right and eliminating key distractors.
   - 'explanation_en': Crisp, accurate 2-3 sentence explanation in English explaining why the correct option is right and eliminating key distractors.
{avoid_block}"""

    async def _invoke() -> types.GenerateContentResponse:
        return await client.aio.models.generate_content(
            model=MODEL_NAME,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=MCQBatchResponse,
                temperature=0.65,
                max_output_tokens=8192,
            ),
        )

    response = await _call_with_exponential_backoff(_invoke)
    data = _parse_response_json(response)
    raw_questions = data.get("questions", [])

    valid_items: List[Dict[str, Any]] = []
    seen_lower = {q.strip().lower() for q in existing_questions}
    for item in raw_questions:
        cleaned = _clean_and_normalize_mcq(item)
        if not cleaned:
            continue
        key = cleaned["q"].lower()
        if key in seen_lower:
            continue
        seen_lower.add(key)
        valid_items.append(cleaned)

    return valid_items


async def generate_exam_questions(
    exam_name: str,
    topic: str,
    difficulty: str = "Moderate",
    language: str = "Bilingual",
    count: int = 15,
) -> List[Dict[str, Any]]:
    target_count = max(1, min(100, int(count)))
    client = _get_client()

    collected: List[Dict[str, Any]] = []
    existing_texts: List[str] = []

    # Generate in safe batches of 15-18 questions to prevent output token truncation
    max_batch_size = 18
    safety_rounds = 0
    max_rounds = (target_count // 10) + 6

    while len(collected) < target_count and safety_rounds < max_rounds:
        safety_rounds += 1
        remaining = target_count - len(collected)
        batch_size = min(max_batch_size, remaining)

        logger.info(
            f"Generating batch (size={batch_size}, progress={len(collected)}/{target_count}) "
            f"for exam='{exam_name}', topic='{topic}', difficulty='{difficulty}', lang='{language}'"
        )

        batch_items = await _generate_single_batch(
            client=client,
            exam_name=exam_name,
            topic=topic,
            difficulty=difficulty,
            language=language,
            batch_count=batch_size,
            existing_questions=existing_texts,
        )

        if not batch_items:
            logger.warning("Empty batch returned by Gemini; retrying next round.")
            continue

        for item in batch_items:
            if len(collected) >= target_count:
                break
            collected.append(item)
            existing_texts.append(item["q"])

        # Gentle pacing between consecutive batch calls to avoid 429 spikes
        if len(collected) < target_count:
            await asyncio.sleep(0.8)

    return collected[:target_count]


# =============================================================================
# 2. VISION OCR MCQ EXTRACTOR (IMAGES / SCANNED PDF PAGES)
# =============================================================================


def _detect_image_mime(image_bytes: bytes) -> str:
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


async def _extract_from_image_chunk(
    client: genai.Client,
    chunk_bytes: List[bytes],
    page_offset: int,
) -> List[Dict[str, Any]]:
    contents: List[Any] = []
    for idx, img_bytes in enumerate(chunk_bytes, start=1):
        mime = _detect_image_mime(img_bytes)
        contents.append(f"--- Page/Image {page_offset + idx} ---")
        contents.append(types.Part.from_bytes(data=img_bytes, mime_type=mime))

    extraction_prompt = """You are an ultra-accurate OCR & Competitive Exam Digitization Engine.
Extract ALL Multiple Choice Questions (MCQs) visible across the provided exam/book image(s) in exact order.

STRICT EXTRACTION RULES:
1. Preserve the exact original language and script of every question and option (Hindi Devanagari, English, or Bilingual mixed text). Fix obvious OCR character glitches while keeping exact meaning, mathematical symbols, and numbers intact.
2. Each extracted MCQ MUST have:
   - 'q': Complete question statement (including any assertion-reason or match-the-following statements if part of the question). Strip question numbers like "Q.12" or "12." from the beginning.
   - 'options': Array of exactly 4 clean option strings (strip "(a)", "A.", "(1)", etc. prefixes). If a question has 5 options, keep the 4 primary content options.
   - 'answer_idx': If the answer key/tick mark/highlighted answer is visible in the image, use its 0-based index (0-3). If NO answer key is visible on the page, solve the question accurately using your domain expertise and set 'answer_idx' (0-3) to the factually correct option.
   - 'explanation_hi': Provide a clear, concise 2-3 sentence explanation in Hindi (Devanagari), either extracted from the solution section if present or generated accurately.
   - 'explanation_en': Provide a clear, concise 2-3 sentence explanation in English, either extracted from the solution section if present or generated accurately.
3. Ignore headers, footers, watermarks, page numbers, and incomplete cut-off questions that lack all 4 options."""

    contents.append(extraction_prompt)

    async def _invoke() -> types.GenerateContentResponse:
        return await client.aio.models.generate_content(
            model=MODEL_NAME,
            contents=contents,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=MCQBatchResponse,
                temperature=0.2,
                max_output_tokens=8192,
            ),
        )

    response = await _call_with_exponential_backoff(_invoke)
    data = _parse_response_json(response)
    raw_questions = data.get("questions", [])

    extracted: List[Dict[str, Any]] = []
    for item in raw_questions:
        cleaned = _clean_and_normalize_mcq(item)
        if cleaned:
            extracted.append(cleaned)
    return extracted


async def extract_mcq_from_image(image_bytes_list: List[bytes]) -> List[Dict[str, Any]]:
    if not image_bytes_list:
        return []

    client = _get_client()
    all_extracted: List[Dict[str, Any]] = []
    seen_questions: set[str] = set()

    # Process up to 3 pages per Vision API call so dense pages never truncate output tokens
    chunk_size = 3
    for start in range(0, len(image_bytes_list), chunk_size):
        chunk = image_bytes_list[start : start + chunk_size]
        logger.info(
            f"Extracting MCQs via Gemini Vision OCR from images {start + 1} to {start + len(chunk)} "
            f"of {len(image_bytes_list)}..."
        )
        items = await _extract_from_image_chunk(client, chunk, page_offset=start)
        for item in items:
            key = item["q"].strip().lower()
            if key not in seen_questions:
                seen_questions.add(key)
                all_extracted.append(item)

        if start + chunk_size < len(image_bytes_list):
            await asyncio.sleep(0.8)

    return all_extracted


# =============================================================================
# 3. BILINGUAL EXPLANATION GENERATOR (FOR IMPORTED QUESTIONS LACKING EXPLANATIONS)
# =============================================================================


async def generate_bilingual_explanation(
    question: str,
    options: List[str],
    correct_answer: str | int,
) -> Dict[str, str]:
    client = _get_client()

    opts = [str(o).strip() for o in options]
    if isinstance(correct_answer, int) and 0 <= correct_answer < len(opts):
        resolved_answer = f"Option {chr(65 + correct_answer)}: {opts[correct_answer]}"
    else:
        resolved_answer = str(correct_answer).strip()

    formatted_options = "\n".join(f"{chr(65 + idx)}. {opt}" for idx, opt in enumerate(opts))

    prompt = f"""You are a senior competitive exam educator. Provide a crisp, factually accurate bilingual explanation for the following MCQ.

Question:
{question.strip()}

Options:
{formatted_options}

Correct Answer:
{resolved_answer}

INSTRUCTIONS:
- 'explanation_hi': Write a clear, exam-focused 2-3 sentence explanation in Hindi (Devanagari script) explaining why the correct answer is right and briefly clarifying key facts.
- 'explanation_en': Write a clear, exam-focused 2-3 sentence explanation in English explaining why the correct answer is right and briefly clarifying key facts.
- Do NOT include markdown headers or extra filler."""

    async def _invoke() -> types.GenerateContentResponse:
        return await client.aio.models.generate_content(
            model=MODEL_NAME,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=BilingualExplanationSchema,
                temperature=0.3,
                max_output_tokens=1024,
            ),
        )

    response = await _call_with_exponential_backoff(_invoke)
    data = _parse_response_json(response)

    exp_hi = str(data.get("explanation_hi", "")).strip()
    exp_en = str(data.get("explanation_en", "")).strip()

    if not exp_hi:
        exp_hi = f"सही उत्तर: {resolved_answer}"
    if not exp_en:
        exp_en = f"Correct Answer: {resolved_answer}"

    return {
        "explanation_hi": exp_hi,
        "explanation_en": exp_en,
    }
