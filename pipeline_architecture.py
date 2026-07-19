"""
pipeline_architecture.py

The AI extraction orchestrator. Takes a parsed email dict from
dynamic_email_retriever.py, attempts to extract structured transaction
JSON using a waterfall of free-tier AI providers, validates the schema,
and returns clean data ready for Supabase insertion.

Requirements:
    pip install httpx

Environment variables (set via direnv .envrc):
    GEMINI_API_KEY       — Google AI Studio (used for both Gemma and Gemini models)
    GROQ_API_KEY         — Groq (free tier, very fast Llama inference)
    CEREBRAS_API_KEY     — Cerebras (free tier, fastest inference available)
"""

import json
import logging
import os
import time
from typing import Optional

import httpx

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# AI Provider Registry
#
# Priority order:
#   1. Gemma 4 26B A4B IT  — Primary. 15,000 RPD free, same GEMINI_API_KEY,
#                             same Google AI Studio endpoint. MoE model so only
#                             4B params active per pass — fast and cheap.
#   2. Gemini 3.1 Flash Lite — Secondary Google fallback. Actually on the free
#                              tier (500 RPD, 15 RPM). Uses same GEMINI_API_KEY.
#                              NOTE: Gemini 2.0 Flash is NOT on the free tier
#                              (0/0 limits) — do not use it.
#   3. Groq (Llama 3.3 70B) — Content truncated to 80K chars to avoid HTTP 413.
#   4. Cerebras (Llama 3.3 70B) — Fast free fallback, 128K context.
# ---------------------------------------------------------------------------
AI_PROVIDERS = [
    {
        "name":      "Gemma 4 26B",
        "type":      "gemini",
        "model":     "gemma-4-26b-a4b-it",
        "env_key":   "GEMINI_API_KEY",
        "base_url":  "https://generativelanguage.googleapis.com/v1beta/models/gemma-4-26b-a4b-it:generateContent",
        "timeout":   120,   # large PDFs can take 60-90s
        "max_chars": None,  # 256K token context — no truncation needed
    },
    {
        "name":      "Gemini 3.1 Flash Lite",
        "type":      "gemini",
        "model":     "gemini-3.1-flash-lite",
        "env_key":   "GEMINI_API_KEY",
        "base_url":  "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent",
        "timeout":   120,
        "max_chars": None,
    },
    {
        "name":      "Groq (Llama 3.3 70B)",
        "type":      "openai_compat",
        "model":     "llama-3.3-70b-versatile",
        "env_key":   "GROQ_API_KEY",
        "base_url":  "https://api.groq.com/openai/v1/chat/completions",
        "timeout":   60,
        # Groq returns HTTP 413 for oversized payloads. Truncate to 80 000 chars
        # (~20 K tokens) which comfortably fits within Groq's request size limit.
        "max_chars": 80_000,
    },
    {
        "name":      "Cerebras (Llama 3.3 70B)",
        "type":      "openai_compat",
        "model":     "llama-3.3-70b",
        "env_key":   "CEREBRAS_API_KEY",
        "base_url":  "https://api.cerebras.ai/v1/chat/completions",
        "timeout":   60,
        "max_chars": None,  # 128K context
    },
]


# ---------------------------------------------------------------------------
# Schema validation constants
# ---------------------------------------------------------------------------
ALLOWED_TYPES = {
    "WITHDRAWAL", "TRANSFER", "DEPOSIT",
    "AIRTIME", "DATA",
    "ELECTRICITY", "NEPA", "TV", "DSTV", "GOTV", "STARTIMES",
    "BETTING", "BILLS",
    "INTERNAL",   # OWealth cycle, bank levies, USSD charges — zero profit
}

REQUIRED_TX_FIELDS = {"type", "amount", "status"}


# ---------------------------------------------------------------------------
# Response cleaner
# ---------------------------------------------------------------------------
def clean_ai_response(raw: str) -> str:
    """
    Strip markdown code fences that AIs sometimes insert despite instructions.
    Must be called before json.loads() or it will crash on the backticks.
    """
    cleaned = raw.strip()
    if cleaned.startswith("```json"):
        cleaned = cleaned[7:]
    elif cleaned.startswith("```"):
        cleaned = cleaned[3:]
    if cleaned.endswith("```"):
        cleaned = cleaned[:-3]
    return cleaned.strip()


# ---------------------------------------------------------------------------
# Schema validator
# ---------------------------------------------------------------------------
def validate_json(raw_response: str) -> Optional[dict]:
    """
    Parse and validate the AI's response against the expected schema.

    Returns the parsed dict on success, None on any validation failure.
    An empty transactions list is valid (some emails are receipts with no rows).
    """
    try:
        data = json.loads(clean_ai_response(raw_response))
    except json.JSONDecodeError as exc:
        log.warning(f"JSON decode failed: {exc}")
        return None

    # Top-level must be {"transactions": [...]}
    if not isinstance(data, dict):
        log.warning("Validation failed: response is not a JSON object.")
        return None

    if "transactions" not in data:
        log.warning("Validation failed: missing top-level 'transactions' key.")
        return None

    if not isinstance(data["transactions"], list):
        log.warning("Validation failed: 'transactions' is not an array.")
        return None

    # Validate each transaction object
    for i, tx in enumerate(data["transactions"]):
        missing = REQUIRED_TX_FIELDS - set(tx.keys())
        if missing:
            log.warning(f"Transaction[{i}] missing fields: {missing}")
            return None

        if tx.get("type") not in ALLOWED_TYPES:
            log.warning(f"Transaction[{i}] has unrecognised type: '{tx.get('type')}'")
            return None

        if not isinstance(tx.get("amount"), (int, float)):
            log.warning(
                f"Transaction[{i}] amount is not numeric: '{tx.get('amount')}' "
                f"(type: {type(tx.get('amount')).__name__})"
            )
            return None

    return data


# ---------------------------------------------------------------------------
# API callers
# ---------------------------------------------------------------------------
def call_gemini(provider: dict, content: str, system_prompt: str) -> str:
    """Call the Google Generative Language API (Gemini or Gemma models)."""
    api_key = os.environ.get(provider["env_key"])
    if not api_key:
        raise ValueError(f"Environment variable '{provider['env_key']}' is not set.")

    url     = provider['base_url']
    payload = {
        "contents": [
            {
                "role":  "user",
                "parts": [{"text": f"{system_prompt}\n\n---\n\n{content}"}],
            }
        ],
        "generationConfig": {
            "temperature": 0.0,    # Deterministic extraction, not creative text
        },
    }

    headers  = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    timeout  = provider.get("timeout", 120)
    response = httpx.post(url, json=payload, headers=headers, timeout=timeout)
    response.raise_for_status()
    return response.json()["candidates"][0]["content"]["parts"][0]["text"]


def call_openai_compat(provider: dict, content: str, system_prompt: str) -> str:
    """
    Call any OpenAI-compatible chat endpoint.
    Works for Groq, Together AI, and others that follow the same contract.
    """
    api_key = os.environ.get(provider["env_key"])
    if not api_key:
        raise ValueError(f"Environment variable '{provider['env_key']}' is not set.")

    # Truncate content if this provider has a request-size limit
    max_chars = provider.get("max_chars")
    if max_chars and len(content) > max_chars:
        log.warning(
            f"{provider['name']}: content is {len(content):,} chars — truncating to "
            f"{max_chars:,} chars to avoid HTTP 413."
        )
        content = content[:max_chars]

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type":  "application/json",
    }
    payload = {
        "model":       provider["model"],
        "temperature": 0.0,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user",   "content": content},
        ],
    }

    timeout  = provider.get("timeout", 60)
    response = httpx.post(provider["base_url"], json=payload, headers=headers, timeout=timeout)
    response.raise_for_status()
    return response.json()["choices"][0]["message"]["content"]


# ---------------------------------------------------------------------------
# Admin alert
# ---------------------------------------------------------------------------
def send_admin_alert(message: str) -> None:
    """
    Notify yourself when the entire AI fallback chain fails.

    Uses Telegram by default — set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID
    in your .envrc to enable. Falls back to a loud log error if not configured.

    To get your TELEGRAM_CHAT_ID: message @userinfobot on Telegram.
    """
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id   = os.environ.get("TELEGRAM_CHAT_ID")

    if bot_token and chat_id:
        try:
            httpx.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json={"chat_id": chat_id, "text": f"[POS Dashboard Alert]\n\n{message}"},
                timeout=10,
            )
            log.info("Admin alert sent via Telegram.")
        except Exception as exc:
            log.error(f"Telegram alert failed: {exc}")
    else:
        log.error(
            f"ADMIN ALERT (add TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID to .envrc): {message}"
        )


# ---------------------------------------------------------------------------
# Main fallback orchestrator
# ---------------------------------------------------------------------------
def extract_pos_data_with_fallback(email_data: dict, system_prompt: str) -> Optional[dict]:
    """
    Attempts to extract structured transaction JSON from a single email's
    content using a waterfall of free-tier AI providers.

    - Skips any provider whose API key is not set in the environment.
    - Falls back to the next provider on rate limits (HTTP 429/503) or
      invalid schema responses.
    - Sends an admin alert if every provider in the chain fails.

    Args:
        email_data:    Dict from retrieve_pos_emails() with 'body' and 'attachments'.
        system_prompt: The POS_EXTRACTION_PROMPT from ai_extraction_prompt.py.

    Returns:
        Parsed dict with 'transactions' key, or None on total failure.
    """
    # Assemble everything the AI needs to see: body + all attachment content
    content_parts = []

    if email_data.get("body"):
        content_parts.append(f"[EMAIL BODY]\n{email_data['body']}")

    for attachment in email_data.get("attachments", []):
        content_text = attachment.get("content_text")

        # PDFs are deferred in dynamic_email_retriever to avoid double-loading pdfplumber.
        # Extract text here only when the AI route actually needs it.
        if content_text is None and attachment.get("attachment_type") == "pdf":
            raw = attachment.get("raw_bytes")
            if raw:
                from dynamic_email_retriever import parse_pdf_attachment
                content_text = parse_pdf_attachment(raw)
                attachment["content_text"] = content_text  # cache for reuse

        if not content_text:
            continue

        content_parts.append(
            f"[ATTACHMENT: {attachment['filename']} ({attachment['attachment_type']})]\n"
            f"{content_text}"
        )

    if not content_parts:
        log.warning(
            f"No parsable content in email: '{email_data.get('subject')}' "
            f"from {email_data.get('sender')}. Skipping AI call."
        )
        return None

    full_content = "\n\n".join(content_parts)

    # ── Provider waterfall ────────────────────────────────────────────────
    for provider in AI_PROVIDERS:
        if not os.environ.get(provider["env_key"]):
            log.info(f"Skipping {provider['name']} — {provider['env_key']} not set.")
            continue

        try:
            log.info(f"Attempting extraction with {provider['name']}...")

            if provider["type"] == "gemini":
                raw_response = call_gemini(provider, full_content, system_prompt)
            else:  # "openai_compat" covers Groq, Cerebras, etc.
                raw_response = call_openai_compat(provider, full_content, system_prompt)

            parsed = validate_json(raw_response)

            if parsed is not None:
                tx_count = len(parsed["transactions"])
                log.info(
                    f"Success — {tx_count} transaction(s) extracted by {provider['name']}."
                )
                # Tag which model did the work (useful for debugging provider drift)
                parsed["_meta"] = {
                    "extracted_by": provider["name"],
                    "email_subject": email_data.get("subject"),
                    "email_date":    email_data.get("email_date"),
                }
                return parsed
            else:
                log.warning(
                    f"{provider['name']} returned an invalid schema. Falling back."
                )

        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in (429, 503):
                log.warning(
                    f"{provider['name']} rate-limited or unavailable (HTTP {status}). Falling back."
                )
            else:
                log.error(f"{provider['name']} HTTP {status}: {exc}")

        except ValueError as exc:
            # Missing API key — already logged above, just continue
            log.debug(str(exc))

        except Exception as exc:
            log.error(f"{provider['name']} unexpected error: {exc}", exc_info=True)

        # Brief pause before hitting the next provider
        time.sleep(1)

    # ── Total failure ─────────────────────────────────────────────────────
    send_admin_alert(
        f"All AI providers failed to parse an email.\n"
        f"Subject: {email_data.get('subject')}\n"
        f"Sender:  {email_data.get('sender')}\n"
        f"Date:    {email_data.get('email_date')} {email_data.get('email_time')}\n\n"
        f"Check retriever.log for details."
    )
    return None
