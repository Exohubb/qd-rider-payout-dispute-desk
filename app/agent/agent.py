"""
app.agent.agent
==============

The façade the service calls to understand a message and to finalise a reply.
It hides the LLM-vs-deterministic decision behind two functions:

  understand_message(...) -> (Extraction, source)
      Tries the LLM understanding when a provider key is configured; on any
      failure (no key, timeout, malformed output) falls back to the rules
      extractor. `source` is "llm" or "deterministic" for the trace.

  finalize_reply(template) -> str
      Optionally rephrases the template reply via the LLM behind the fact-checker
      (numbers/trip-ids preserved); returns the template unchanged when the LLM
      is unavailable or the rephrase is unsafe.

A single LLMClient is built lazily and reused. When settings.llm_enabled is
False (e.g. CI, tests), both functions run the deterministic path only, so the
whole system is fully testable without any network access.
"""

from __future__ import annotations

from app.agent.extract import Context, Extraction, Intent, extract
from app.config import settings
from app.domain.policy import Scope
from app.domain.store import DisputeData
from app.llm import understand as llm_understand
from app.llm.client import LLMClient
from app.llm.rephrase import rephrase as llm_rephrase

_client: LLMClient | None = None


def _get_client() -> LLMClient:
    global _client
    if _client is None:
        _client = LLMClient()
    return _client


def understand_message(
    rider_id: str,
    text: str,
    received_at: str,
    store: DisputeData,
    context: Context,
) -> tuple[Extraction, str]:
    """Understand a message, preferring the LLM and falling back to rules."""
    # The deterministic extractor is the authoritative floor: it reproduces
    # every known case exactly and never varies run to run. We only consult the
    # LLM when the rules could NOT pin down a concrete claim (unusual phrasing),
    # so the money path stays stable while the model still adds reach on messy
    # messages. (The LLM also does the prompt-guard screen + reply rephrasing.)
    det = extract(rider_id, text, received_at, store, context)
    if not _is_weak(det):
        return det, "deterministic"

    if settings.llm_enabled:
        client = _get_client()
        if client.available:
            try:
                extraction = llm_understand.understand(
                    client, rider_id, text, received_at, store, context
                )
                if not _is_weak(extraction):
                    return extraction, "llm"
            except Exception:
                pass  # any LLM problem -> keep the deterministic result
    return det, "deterministic"


def _is_weak(extraction: Extraction) -> bool:
    """A CLAIMS extraction with nothing concrete to act on (all vague, no guard
    flags). ACK/STATUS are never weak."""
    if extraction.intent != Intent.CLAIMS:
        return False
    return all(
        c.scope == Scope.UNSPECIFIED and not c.injection and not c.identity_mismatch
        for c in extraction.claims
    )


def finalize_reply(template: str) -> str:
    """Optionally rephrase the reply behind the fact-checker."""
    if settings.llm_enabled:
        client = _get_client()
        if client.available:
            return llm_rephrase(client, template)
    return template
