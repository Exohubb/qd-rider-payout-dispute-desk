"""
app.llm
=======

The optional LLM layer. It makes the agent genuinely "understand" free-form
Hinglish and rephrase replies naturally, while the deterministic core (extract +
policy + reply templates) remains the safety net and the source of every number.

  client   - a provider-agnostic, OpenAI-compatible chat client with an ordered
             fallback chain (Groq primary -> Groq secondary -> Gemini). Any
             failure or timeout raises so the caller can fall back to rules.
  guard    - a cheap prompt-injection / impersonation screen (Groq's
             llama-prompt-guard model) run before we trust a message's intent.
  understand - asks the model to extract structured Claims (the SAME contract
             the policy engine consumes) and an optional clarifying question. It
             never returns amounts or decisions.
  rephrase - lets the model reword the template reply, then a fact-checker
             rejects any output that introduces a number/trip-id/count not
             present in the verified facts (falling back to the template).

If no provider key is configured (settings.llm_enabled is False, e.g. in CI),
this layer is skipped entirely and the deterministic path runs alone.
"""
