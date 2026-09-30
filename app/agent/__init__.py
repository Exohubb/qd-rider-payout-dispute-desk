"""
app.agent
=========

The reasoning layer that sits between a raw rider message and the deterministic
policy engine.

  extract  - turns a message (plus conversation context) into structured
             policy.Claim objects and an intent. This is a rules-based extractor
             that works in Hinglish and English; it is also the deterministic
             FALLBACK used when the LLM is unavailable or rate-limited (step 7
             layers an LLM tool-loop on top of the same Claim contract).
  reply    - renders a rider-facing reply from the policy Decisions, in the
             rider's language, mentioning the concrete facts (trip ids, amounts)
             so the reply is verifiable.

Design rule (unchanged across the stack): this layer decides WHAT the rider is
disputing and how to word the answer; it never decides amounts or moves money.
"""
