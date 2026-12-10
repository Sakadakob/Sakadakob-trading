"""Claude review of a trade candidate. Claude can only approve or reject;
size, stop and target come from code and the risk guard. Any error,
refusal or unparseable answer counts as a rejection (fail closed).
"""
import json
import logging

import anthropic

from skills_loader import SkillLibrary

log = logging.getLogger("review")

SYSTEM = """You review proposed spot crypto trades for an automated agent before any order is placed.
You see one long-entry candidate produced by fixed rules, with indicators, recent candles,
the stop-loss, the target and the market regime. Position size and limits are handled elsewhere.

Approve only when the setup is clean: the trend is intact, the entry is not chasing an
extended move, the stop sits at a sensible level for the recent volatility, and nothing in
the recent candles or the regime argues against it. When the picture is mixed or unclear,
reject. Missing a trade is cheaper than taking a bad one.

Keep the reason to one or two sentences that a person can read on a phone."""

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["approve", "reject"]},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        "reason": {"type": "string"},
    },
    "required": ["decision", "confidence", "reason"],
    "additionalProperties": False,
}


class Reviewer:
    def __init__(self, api_key, model):
        self.model = model
        self.client = anthropic.Anthropic(api_key=api_key, max_retries=3, timeout=120) if api_key else None
        self.skills = SkillLibrary()

    def review(self, context):
        """Returns dict(decision, confidence, reason, model)."""
        if self.client is None:
            return {"decision": "skipped", "confidence": None,
                    "reason": "ANTHROPIC_API_KEY not set (dry-run only)", "model": None}
        try:
            system, picked = self.skills.system_blocks(SYSTEM, context)
            log.info("review prompt: %d ECT full-text items: %s", len(picked), ",".join(picked))
        except Exception as e:  # noqa: BLE001 - never let reference material block a review
            log.warning("skill library failed (%s); reviewing without it", e)
            system = SYSTEM
        try:
            resp = self.client.messages.create(
                model=self.model,
                max_tokens=8000,
                system=system,
                messages=[{"role": "user", "content": json.dumps(context, default=str)}],
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
                extra_headers={"anthropic-beta": "server-side-fallback-2026-07-01"},
                extra_body={"fallbacks": "default"},
            )
        except anthropic.APIConnectionError as e:
            return self._reject(f"Claude unreachable: {e.__class__.__name__}")
        except anthropic.RateLimitError:
            return self._reject("Claude rate limited")
        except anthropic.APIStatusError as e:
            return self._reject(f"Claude API error {e.status_code}")

        if resp.stop_reason == "refusal":
            return self._reject("Claude declined to review", resp.model)
        if resp.stop_reason == "max_tokens":
            return self._reject("Claude answer was cut off", resp.model)
        text = next((b.text for b in resp.content if b.type == "text"), None)
        try:
            out = json.loads(text)
            if out["decision"] not in ("approve", "reject"):
                raise ValueError
        except (TypeError, ValueError, KeyError):
            return self._reject("Claude answer was not valid JSON", resp.model)
        out["model"] = resp.model
        return out

    def _reject(self, reason, model=None):
        log.warning("review failed closed: %s", reason)
        return {"decision": "reject", "confidence": None, "reason": reason, "model": model or self.model}
