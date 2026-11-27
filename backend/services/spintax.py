from __future__ import annotations

import random
import re
from typing import Sequence

from backend.models.orm import SafeWordReplacement

_BRACKET_RE = re.compile(r"\{([^{}]+)\}")
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")


def render_spintax(template: str, variables: dict[str, str] | None = None) -> str:
    """Resolve {var_name} variable pools first, then expand {a|b|c} Spintax choices."""
    if not template:
        return ""
    text = template
    if variables:
        def _replace_var(match: re.Match[str]) -> str:
            key = match.group(1)
            if key in variables and variables[key].strip():
                choices = [part.strip() for part in variables[key].split("|") if part.strip()]
                if choices:
                    return random.choice(choices)
            return match.group(0)

        text = _PLACEHOLDER_RE.sub(_replace_var, text)

    # Resolve nested or flat {option1|option2} groups iteratively
    for _ in range(5):
        changed = False

        def _pick_branch(match: re.Match[str]) -> str:
            nonlocal changed
            raw = match.group(1)
            if "|" in raw:
                changed = True
                opts = [o.strip() for o in raw.split("|")]
                return random.choice(opts)
            return match.group(0)

        text = _BRACKET_RE.sub(_pick_branch, text)
        if not changed:
            break

    return re.sub(r"\s{2,}", " ", text).strip()


def apply_safe_words(
    text: str,
    rules: Sequence[SafeWordReplacement],
) -> tuple[str, bool, list[str]]:
    """
    Apply platform anti-suppression replacements or hard-blocks.
    Returns: (processed_text, is_blocked, triggered_words)
    """
    if not text:
        return text, False, []

    result = text
    triggered: list[str] = []
    for rule in rules:
        if not rule.enabled or not rule.risky_word:
            continue
        if rule.risky_word in result:
            triggered.append(rule.risky_word)
            if rule.action == "block":
                return result, True, triggered
            variants = [v.strip() for v in rule.safe_variants.split("|") if v.strip()]
            replacement = random.choice(variants) if variants else ""
            result = result.replace(rule.risky_word, replacement)

    return result, False, triggered
