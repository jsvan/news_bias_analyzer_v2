"""
Anthropic Message Batches backend for the batch analyzer.

batch_analyzer.py drives the daemon loop and the openai_batches ledger; this
module holds everything provider-specific for Claude models:

- build_request():  one Message Batches request per article
- submit():         create a batch (no file upload - requests go inline)
- poll():           normalized batch status
- fetch_results():  normalized per-article results, the same shape the OpenAI
                    output parser produces, so process_batch_output() serves both
- list_recent():    batches for startup reconciliation

Switched in 2026-12-16 after OpenAI retired gpt-5-nano (every batch from
2026-12-12 failed with model_not_found). Batch ids are "msgbatch_...", which is
how the daemon tells an Anthropic ledger row from an OpenAI one - no schema
change to openai_batches.
"""

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import anthropic

from analyzer.prompts import ENTITY_SENTIMENT_PROMPT, ENTITY_SENTIMENT_SCHEMA

logger = logging.getLogger("batch_analyzer")

BATCH_ID_PREFIX = "msgbatch_"

# Standard per-1M-token prices (input, output) for prompts <=100K tokens.
# The Batches API halves these; estimate_cost_usd applies that. Re-verify at
# platform.claude.com/docs pricing when changing models - the daily spend cap
# depends on these.
PRICES_PER_1M = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}

# Output tokens per article (visible JSON ~250-400 + adaptive thinking), by
# effort. Deliberately high - the daily cap must overestimate, never under.
OUTPUT_TOKENS_PER_ARTICLE_BY_EFFORT = {
    "low": 2500, "medium": 8000, "high": 16000, "xhigh": 24000, "max": 32000,
}

# Room for adaptive thinking plus the JSON answer; non-streaming requests
# should stay at or under ~16k.
MAX_TOKENS = 16000


def is_anthropic_model(model: str) -> bool:
    return model.startswith("claude-")


def is_anthropic_batch(batch_id: str) -> bool:
    return bool(batch_id) and batch_id.startswith(BATCH_ID_PREFIX)


def effort() -> str:
    # "low" is the extraction-workload setting; Haiku 5.5 defaults to "medium"
    # if unset, which roughly doubles output spend. Changing this changes the
    # measurement instrument - date it in the ops notes.
    return os.environ.get("ANTHROPIC_EFFORT", "low")


def make_client() -> Optional[anthropic.Anthropic]:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        logger.error("ANTHROPIC_API_KEY not set (deploy/.env); cannot reach the Anthropic API")
        return None
    return anthropic.Anthropic()


def build_request(custom_id: str, analysis_text: str, model: str) -> Dict[str, Any]:
    """One Message Batches request. The system prompt is identical across every
    article, so it carries a cache breakpoint (~1.8k tokens, above Haiku 5.5's
    512-token minimum); batch caching is best-effort but cheap to ask for."""
    return {
        "custom_id": custom_id,
        "params": {
            "model": model,
            "max_tokens": MAX_TOKENS,
            "system": [{
                "type": "text",
                "text": ENTITY_SENTIMENT_PROMPT,
                "cache_control": {"type": "ephemeral"},
            }],
            "messages": [{"role": "user", "content": analysis_text}],
            "output_config": {
                "effort": effort(),
                "format": {"type": "json_schema", "schema": ENTITY_SENTIMENT_SCHEMA},
            },
        },
    }


def estimate_cost_usd(input_bytes: int, n_articles: int, model: str) -> float:
    in_price, out_price = PRICES_PER_1M.get(model, (4.00, 20.00))  # unknown: assume Opus-tier
    input_tokens = input_bytes / 3  # newer tokenizer runs denser than bytes/4
    output_tokens = n_articles * OUTPUT_TOKENS_PER_ARTICLE_BY_EFFORT.get(effort(), 8000)
    return 0.5 * (input_tokens * in_price + output_tokens * out_price) / 1_000_000


def submit(client: anthropic.Anthropic, requests: List[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
    """Create a batch. Returns (batch_id, None) or (None, error text)."""
    try:
        batch = client.messages.batches.create(requests=requests)
        logger.info(f"Created Anthropic batch: {batch.id}")
        return batch.id, None
    except anthropic.APIStatusError as e:
        logger.error(f"Error creating Anthropic batch: HTTP {e.status_code} {e.message}")
        return None, f"{e.status_code}: {e.message}"
    except anthropic.APIConnectionError as e:
        logger.error(f"Connection error creating Anthropic batch: {e}")
        return None, f"connection error: {e}"


def poll(client: anthropic.Anthropic, batch_id: str) -> Optional[Dict[str, Any]]:
    """Normalized status. Anthropic has no whole-batch 'failed' state - a batch
    always ends, and failures show up per request in request_counts."""
    try:
        b = client.messages.batches.retrieve(batch_id)
    except (anthropic.APIStatusError, anthropic.APIConnectionError) as e:
        logger.error(f"Error checking Anthropic batch {batch_id}: {e}")
        return None
    rc = b.request_counts
    return {
        "status": b.processing_status,  # in_progress | canceling | ended
        "succeeded": rc.succeeded,
        "errored": rc.errored,
        "canceled": rc.canceled,
        "expired": rc.expired,
    }


def fetch_results(client: anthropic.Anthropic, batch_id: str) -> List[Dict[str, Any]]:
    """Normalized per-request results: {custom_id, content, error}. content is
    the JSON text of the answer; error is set when there is no usable answer.
    Expired/canceled requests are left out, so their articles stay in_progress
    and the caller's leftover sweep requeues them."""
    out = []
    for r in client.messages.batches.results(batch_id):
        kind = r.result.type
        if kind == "succeeded":
            msg = r.result.message
            if msg.stop_reason != "end_turn":
                # refusal or max_tokens: structured output isn't guaranteed valid
                detail = msg.stop_reason
                if msg.stop_reason == "refusal" and getattr(msg, "stop_details", None):
                    detail += f" ({getattr(msg.stop_details, 'category', None)})"
                out.append({"custom_id": r.custom_id, "content": None, "error": f"stop_reason={detail}"})
                continue
            text = next((b.text for b in msg.content if b.type == "text"), None)
            out.append({"custom_id": r.custom_id, "content": text,
                        "error": None if text else "no text block in response"})
        elif kind == "errored":
            err = r.result.error.error
            out.append({"custom_id": r.custom_id, "content": None,
                        "error": f"{err.type}: {err.message}"})
    return out


def first_error(client: anthropic.Anthropic, batch_id: str) -> str:
    """The first errored request's message, for the ledger's error column."""
    try:
        for r in client.messages.batches.results(batch_id):
            if r.result.type == "errored":
                err = r.result.error.error
                return f"{err.type}: {err.message}"[:2000]
    except Exception as e:
        return f"could not read results: {e}"
    return ""


def list_recent(client: anthropic.Anthropic, cutoff: datetime) -> List[Any]:
    """Batches created after cutoff (newest first). Auto-paginates; stops at
    the first batch older than cutoff."""
    batches = []
    try:
        for b in client.messages.batches.list(limit=100):
            created = b.created_at
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created < cutoff and b.processing_status == "ended":
                break
            batches.append(b)
    except (anthropic.APIStatusError, anthropic.APIConnectionError) as e:
        logger.error(f"Could not list Anthropic batches for reconciliation: {e}")
        return []
    return batches
