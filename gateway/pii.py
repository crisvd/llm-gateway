"""PII masking applied BEFORE a prompt leaves the gateway.

Covers Chilean RUT, e-mail addresses and Chilean phone numbers. Every distinct value becomes a placeholder such as
[RUT_1]; the mapping lives only in memory for the duration of one request, and placeholders found in the provider's
answer are put back so the caller sees what they expect.

This is pattern matching, not understanding. It misses what it does not recognise (a RUT without a dash, an e-mail
written "juan (at) example (dot) com", a name, an address) and it can mask innocent digit groups. The tests list both
kinds of error so the limit is visible, not implied."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# 12.345.678-5, 12345678-5, 12 345 678-5, 1.234.567-K, with optional spaces around the dash.
_RUT = re.compile(r"(?<![\w.])(?:\d{1,2}[.\s]\d{3}[.\s]\d{3}|\d{7,8})\s?-\s?[\dkK](?![\w])")
_EMAIL = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![\w-])")
# A hyphen glued to the front (ORD-20261225) means an identifier, not a phone: that trade-off misses 'fono-912345678'.
# Mobile: +56 9 1234 5678 / 9 1234 5678 / 912345678. Landline: (2) 2345 6789 / 2 2345 6789 / 41 234 5678.
_PHONE = re.compile(
    r"(?<![\w.,$-])(?:\+?56[\s-]?)?(?:9[\s-]?\d{4}[\s-]?\d{4}|\(?(?:2|[3-7]\d)\)?[\s-]?\d{3,4}[\s-]?\d{4})(?![\w])")
_PLACEHOLDER = re.compile(r"\[(?:RUT|EMAIL|PHONE)_\d+\]")

# Order matters: e-mail first (it contains digits), then RUT (so its digits are not read as a phone), then phone.
_PATTERNS = (("EMAIL", _EMAIL), ("RUT", _RUT), ("PHONE", _PHONE))


@dataclass
class Masked:
    messages: list[dict]
    mapping: dict[str, str] = field(default_factory=dict)      # placeholder -> original value
    counts: dict[str, int] = field(default_factory=dict)       # kind -> distinct values masked

    @property
    def total(self) -> int:
        return sum(self.counts.values())


def mask_messages(messages: list[dict]) -> Masked:
    out = Masked(messages=[])
    by_value: dict[tuple[str, str], str] = {}

    def sub(kind: str, pattern: re.Pattern, text: str) -> str:
        def repl(m: re.Match) -> str:
            value = m.group(0)
            key = (kind, re.sub(r"[\s.\-]", "", value).lower())      # the same RUT written two ways is one value
            ph = by_value.get(key)
            if ph is None:
                out.counts[kind] = out.counts.get(kind, 0) + 1
                ph = f"[{kind}_{out.counts[kind]}]"
                by_value[key] = ph
                out.mapping[ph] = value
            return ph
        return pattern.sub(repl, text)

    for m in messages:
        text = m["content"]
        for kind, pattern in _PATTERNS:
            text = sub(kind, pattern, text)
        out.messages.append({"role": m["role"], "content": text})
    return out


def restore(text: str, mapping: dict[str, str]) -> str:
    """Put the caller's own values back into the provider's answer. Only placeholders THIS request created are replaced."""
    if not mapping:
        return text
    return _PLACEHOLDER.sub(lambda m: mapping.get(m.group(0), m.group(0)), text)
