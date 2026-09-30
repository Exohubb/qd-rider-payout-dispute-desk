"""
app.llm.rephrase
===============

Lets the LLM reword the template reply into more natural Hinglish, behind a
strict fact-checker so it can never introduce a wrong number, trip id, or count.

The template reply (app.agent.reply) already contains exactly the right,
verified facts. So the rule is simple and safe:

  - The rephrased reply may only contain NUMBERS that already appear in the
    template (no invented amounts/counts).
  - Every TRIP ID present in the template must still be present.

If the rephrase violates either rule, or the LLM is unavailable/slow, we keep
the template verbatim. This is the "reply fact-checker" that makes it safe to
let a model talk to riders about money.
"""

from __future__ import annotations

import re

from app.llm.client import LLMClient

_NUM_RE = re.compile(r"\d+")
_TRIP_RE = re.compile(r"\bT\d{4,7}\b")


def rephrase(client: LLMClient, template: str) -> str:
    """Return a fact-safe rephrase of `template`, or `template` unchanged."""
    if not client.available or not template.strip():
        return template
    try:
        message = client.chat(
            [
                {
                    "role": "system",
                    "content": (
                        "Rewrite the assistant's reply to a delivery rider in warm, "
                        "natural Hinglish. Keep it short. You MUST keep every number "
                        "and every order id (like T926334) exactly as given, and add "
                        "no new numbers. Reply with only the rewritten text."
                    ),
                },
                {"role": "user", "content": template},
            ],
            max_tokens=200,
        )
        candidate = (message.get("content") or "").strip()
    except Exception:
        return template

    if candidate and _is_fact_safe(candidate, template):
        return candidate
    return template


def _is_fact_safe(candidate: str, template: str) -> bool:
    """True if the candidate carries the SAME numbers as the template (none
    added, none dropped) and keeps every trip id. Same numbers => no fact is
    invented and no verified amount is silently lost."""
    if set(_NUM_RE.findall(candidate)) != set(_NUM_RE.findall(template)):
        return False
    template_trips = set(_TRIP_RE.findall(template))
    candidate_trips = set(_TRIP_RE.findall(candidate))
    return template_trips <= candidate_trips
