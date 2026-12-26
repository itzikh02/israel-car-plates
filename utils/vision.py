"""Israeli license plate extraction from images via Gemini Vision API (`google-genai`)."""

import asyncio
import io
import json
import os
import re
import time

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from PIL import Image, ImageOps

DEFAULT_MODEL = "gemini-3.5-flash-lite"
MAX_IMAGE_SIDE = 1024
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_PLATES_PER_IMAGE = 6
JPEG_QUALITY = 85
DEFAULT_TIMEOUT_SEC = 20.0

# Tighten Pillow's decompression-bomb limit (~25 MP instead of default ~89 MP)
Image.MAX_IMAGE_PIXELS = 25_000_000

PROMPT = (
    "זהה וחלץ לוחיות רישוי ישראליות שנראות בבירור ובמלואן בתמונה.\n"
    "הפרד בין שני סוגים:\n"
    "1. plates — רק לוחיות רישוי אזרחיות ישראליות (רקע צהוב עם ספרות שחורות). "
    "החזר ספרות בלבד (3 עד 8 ספרות), ללא מקפים, רווחים או אותיות.\n"
    "2. special_plates — לוחיות לא אזרחיות שאין להן מידע ציבורי:\n"
    "   - police: לוחית משטרה (רקע אדום, כיתוב לבן והאות מ').\n"
    "   - military: לוחית צבא/צה\"ל (רקע שחור, כיתוב לבן והאות צ').\n"
    "   - diplomatic: לוחית דיפלומטית (רקע לבן עם CD או CC).\n"
    "כללים חשובים:\n"
    "- לעולם אל תכניס מספר של לוחית משטרה, צבא או דיפלומטית לתוך plates — הכנס אותם אך ורק ל-special_plates.\n"
    "- התעלם לחלוטין ממספרי טלפון על רכבים, שלטי חנויות, תמרורים או טקסט שאינו לוחית רישוי.\n"
    "- אל תנחש ספרות מוסתרות, חתוכות או מטושטשות ואל תחזיר כפילויות.\n"
)

RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "plates": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
            "description": "Civilian yellow Israeli license plate numbers visible completely and clearly, digits only (3-8 digits). Never include police, military, or diplomatic plates.",
        },
        "special_plates": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "type": {
                        "type": "STRING",
                        "enum": ["police", "military", "diplomatic"],
                    },
                    "text": {"type": "STRING"},
                },
                "required": ["type"],
            },
            "description": "Non-civilian Israeli plates detected (police red/מ, military black/צ, diplomatic white CD/CC).",
        },
    },
    "required": ["plates", "special_plates"],
}

SPECIAL_PLATE_TYPES = ("police", "military", "diplomatic")


class VisionError(Exception):
    """Base error for Gemini Vision plate extraction."""


class VisionNotConfiguredError(VisionError):
    """Raised when GEMINI_API_KEY is not configured."""


class VisionRateLimitError(VisionError):
    """Raised when Gemini API returns 429 / RESOURCE_EXHAUSTED."""


class VisionUnavailableError(VisionError):
    """Raised when Gemini API returns 503 / UNAVAILABLE even after retry."""


class VisionTimeoutError(VisionError):
    """Raised when Gemini API request times out."""


class VisionParseError(VisionError):
    """Raised when Gemini returns malformed JSON."""


_client: genai.Client | None = None
_client_api_key: str | None = None


def get_api_key() -> str:
    return (os.getenv("GEMINI_API_KEY") or "").strip()


def get_model() -> str:
    return (os.getenv("GEMINI_MODEL") or DEFAULT_MODEL).strip() or DEFAULT_MODEL


def is_vision_enabled() -> bool:
    return bool(get_api_key())


def _get_client() -> genai.Client:
    global _client, _client_api_key
    api_key = get_api_key()
    if not api_key:
        raise VisionNotConfiguredError("GEMINI_API_KEY is not set")
    if _client is None or _client_api_key != api_key:
        _client = genai.Client(api_key=api_key)
        _client_api_key = api_key
    return _client


def format_plate(plate: str | int) -> str:
    """Format an Israeli license plate with dashes for readability."""
    digits = re.sub(r"\D", "", str(plate))
    if len(digits) == 8:
        return f"{digits[:3]}-{digits[3:5]}-{digits[5:]}"
    if len(digits) == 7:
        return f"{digits[:2]}-{digits[2:5]}-{digits[5:]}"
    if len(digits) == 6:
        return f"{digits[:3]}-{digits[3:]}"
    return digits


def normalize_plates(raw_plates, max_plates: int = MAX_PLATES_PER_IMAGE) -> list[str]:
    """Clean, validate (3-8 digits), deduplicate, and cap plate candidates."""
    if not isinstance(raw_plates, list):
        return []
    seen = set()
    cleaned = []
    for item in raw_plates:
        if item is None:
            continue
        digits = re.sub(r"\D", "", str(item))
        if 3 <= len(digits) <= 8 and digits not in seen:
            seen.add(digits)
            cleaned.append(digits)
            if len(cleaned) >= max_plates:
                break
    return cleaned


def normalize_special_plates(raw_special, max_plates: int = MAX_PLATES_PER_IMAGE) -> list[dict]:
    """Validate and deduplicate non-civilian plates (police, military, diplomatic)."""
    if not isinstance(raw_special, list):
        return []
    seen = set()
    cleaned = []
    for item in raw_special:
        if not isinstance(item, dict):
            continue
        ptype = str(item.get("type") or "").strip().lower()
        if ptype not in SPECIAL_PLATE_TYPES:
            continue
        text = str(item.get("text") or "").strip()[:24]
        key = (ptype, text)
        if key not in seen:
            seen.add(key)
            cleaned.append({"type": ptype, "text": text})
            if len(cleaned) >= max_plates:
                break
    return cleaned


def parse_vision_response(text: str | None) -> tuple[list[str], list[dict]]:
    """Parse structured JSON response from Gemini and return (civilian_plates, special_plates)."""
    if not text or not text.strip():
        raise VisionParseError("Empty response from Gemini")
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as e:
        raise VisionParseError(f"Invalid JSON from Gemini: {e}") from e
    if not isinstance(payload, dict) or not isinstance(payload.get("plates"), list):
        raise VisionParseError(f"Unexpected JSON structure: {payload!r}")
    plates = normalize_plates(payload["plates"])
    special = normalize_special_plates(payload.get("special_plates") or [])
    return plates, special


def parse_plates_response(text: str | None) -> list[str]:
    """Parse structured JSON response from Gemini and return normalized civilian plates."""
    plates, _ = parse_vision_response(text)
    return plates


def prepare_image(
    image_bytes: bytes,
    max_side: int = MAX_IMAGE_SIDE,
    quality: int = JPEG_QUALITY,
) -> bytes:
    """Fix EXIF orientation, convert to RGB, resize to max_side, and encode as JPEG in memory."""
    if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
        raise VisionError("Image is empty or exceeds maximum allowed size")
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode != "RGB":
                img = img.convert("RGB")
            if max(img.size) > max_side:
                img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            return buf.getvalue()
    except Exception as e:
        raise VisionError(f"Failed to process image: {e}") from e


async def extract_plates_from_image(
    image_bytes: bytes,
    *,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    client: genai.Client | None = None,
    model: str | None = None,
    retry_delay: float = 1.0,
) -> dict:
    """Extract Israeli license plates from raw image bytes using Gemini Vision.

    Retries once after `retry_delay` seconds on transient 503 UNAVAILABLE errors.

    Returns:
        {"plates": list[str], "input_tokens": int, "output_tokens": int, "latency_ms": int}
    """
    active_client = client if client is not None else _get_client()
    active_model = model or get_model()

    jpeg_bytes = await asyncio.to_thread(prepare_image, image_bytes)

    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=RESPONSE_SCHEMA,
        max_output_tokens=140,
        temperature=0.0,
    )
    contents = [
        types.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg"),
        PROMPT,
    ]

    t0 = time.perf_counter()
    response = None
    for attempt in range(2):  # initial attempt + 1 retry on 503
        try:
            response = await asyncio.wait_for(
                active_client.aio.models.generate_content(
                    model=active_model,
                    contents=contents,
                    config=config,
                ),
                timeout=timeout,
            )
            break
        except asyncio.TimeoutError as e:
            raise VisionTimeoutError(f"Gemini request timed out after {timeout}s") from e
        except genai_errors.APIError as e:
            code = getattr(e, "code", None)
            msg_upper = str(e).upper()
            if code == 429 or "RESOURCE_EXHAUSTED" in msg_upper or "429" in msg_upper:
                raise VisionRateLimitError(f"Gemini rate limit exceeded: {e}") from e
            if code == 503 or "UNAVAILABLE" in msg_upper or "503" in msg_upper:
                if attempt == 0:
                    await asyncio.sleep(retry_delay)
                    continue
                raise VisionUnavailableError(f"Gemini temporarily unavailable (503): {e}") from e
            raise VisionError(f"Gemini API error ({code}): {e}") from e
        except Exception as e:
            raise VisionError(f"Gemini request failed: {e}") from e

    latency_ms = int((time.perf_counter() - t0) * 1000)
    usage = getattr(response, "usage_metadata", None)
    input_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
    output_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)

    plates, special_plates = parse_vision_response(getattr(response, "text", None))
    return {
        "plates": plates,
        "special_plates": special_plates,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "latency_ms": latency_ms,
    }
