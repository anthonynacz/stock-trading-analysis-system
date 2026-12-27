"""Display names of the engine's actions. The stored values (STRONG_BUY ... STRONG_SELL) stay: the engine, the outcome
scoring and the April 2027 score test read them. Everything a person reads goes through `action_label`, because the
label sums up which signals fired and has not been shown to predict returns (services/CLAUDE.md § Score review).
Mirrored by frontend/src/utils/theme.ts ACTION_LABELS."""
from __future__ import annotations

ACTION_LABELS = {
    "STRONG_BUY": "Strongly positive",
    "BUY": "Positive",
    "HOLD": "Mixed",
    "SELL": "Negative",
    "STRONG_SELL": "Strongly negative",
}


def action_label(action: str | None) -> str:
    return ACTION_LABELS.get(action or "", (action or "?").replace("_", " "))
