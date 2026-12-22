"""Derive the hold budget ceiling the gateway policy compares against.

The ceiling is an integer number of cents because Cedar has no floating point
type. It comes from the traveler's saved budget fact in Aurora, read under RLS
by the backend before the runtime turn, so the model never chooses it.

Shared by the Phase 4 concierge and the Phase 5 workflow, and kept outside
the Phase 4 package so importing it does not load that agent stack.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping

DEFAULT_ENV = "MERIDIAN_DEFAULT_BUDGET_CEILING_CENTS"
DEFAULT_CENTS = 400000
# Jordan's seeded facts carry budget_cap ("$3,200") and per_person_range
# ("Prefers $2k-3.5k per person"). The first key present in this order decides; a lower
# key never overrides it, even when the first one cannot be read.
BUDGET_KEYS = ("budget_cap", "budget", "budget_ceiling", "budget_range", "per_person_range")
# Validate the whole preference. An unknown currency or unit is never treated as USD.
AMOUNT = re.compile(
    r"(?<![\w.])(?:(?P<prefix>US\s?\$|USD|\$)\s*)?"
    r"(?P<number>(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{1,2})?)"
    r"(?P<thousands>k)?(?:\s*(?P<suffix>USD))?(?!\w)",
    re.I | re.ASCII,
)
RANGE_JOIN = re.compile(r"\s*(?:-|\u2013|\u2014|to)\s*", re.I)
# Preserve saved phrases such as "Prefers $2k-3.5k per person" and "Max $3,500".
INTRO = re.compile(
    r"(?:(?:[a-z ]+, )?(?:(?:my|our|a|the) )?(?:real )?"
    r"(?:budget(?: cap| ceiling| range)?|price range|limit|cap)(?: is| of| at)?\s*[:=]?\s*)?"
    r"(?:max(?:imum)?|about|around|approx\.?|approximately|roughly|prefer(?:s|red)?|under|"
    r"no more than|up to|at most|less than|between|capped at)?",
    re.I | re.ASCII,
)
TAIL = re.compile(
    r"(?:(?:US )?dollars?\s*)?(?:(?:per |a |/ ?)(?:person|travell?er|adult)|each|pp|"
    r"max(?:imum)?|keep it low)?\.?",
    re.I | re.ASCII,
)
PARTY_COUNT = re.compile(
    r"(?:, ?| (?:for )?)(?P<count>[1-9][0-9]*) "
    r"(?:kids?|adults?|people|children|travell?ers?)\.?$",
    re.I,
)
PER_PERSON = re.compile(r"(?:\bper |\ba |/ ?)(?:person|travell?er|adult)\b|\beach\b|\bpp\b", re.I)
MAX_BUDGET_USD = 10_000_000


def default_budget_cents(env: Mapping[str, str | None] | None = None) -> int:
    """Validate the whole-trip default shared by release configuration and callers."""
    value = (os.environ if env is None else env).get(DEFAULT_ENV, str(DEFAULT_CENTS))
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value):
        raise ValueError(f"{DEFAULT_ENV} must be a positive integer number of cents")
    ceiling = int(value)
    if not 0 < ceiling <= 2**53 - 1:
        raise ValueError(f"{DEFAULT_ENV} must be between 1 and {2**53 - 1} cents")
    return ceiling


def _amount(match: re.Match) -> float:
    """The grammar has already limited the fractional part to cents."""
    value = float(match["number"].replace(",", ""))
    return value * 1000 if match["thousands"] else value


def _budget_text(text: str) -> str:
    """The text without its trailing party count; empty when the amount may be a party total."""
    text = " ".join(text.split())
    if "$" not in text and "usd" not in text.lower():
        return text
    party = PARTY_COUNT.search(text)
    if party and int(party["count"]) > 1 and not PER_PERSON.search(text):
        return ""  # it may be the party's total, which must never be multiplied by the party
    return PARTY_COUNT.sub("", text)


def _valid_intro(intro: str, first: re.Match) -> bool:
    # A leading clause may set another currency. A bare number after it has no USD basis.
    if "," in intro and not (first["prefix"] or first["suffix"]):
        return False
    return INTRO.fullmatch(intro) is not None


def _valid_amounts(amounts: list[float]) -> bool:
    return (
        all(0 < value <= MAX_BUDGET_USD for value in amounts)
        and amounts[0] <= amounts[-1]
    )


def parse_usd_amounts(text: str) -> list[float] | None:
    """Read one positive USD amount or an ascending range from a saved preference.

    Each amount can be bare or marked with $, US$ or USD. Commas group thousands,
    a decimal point introduces one or two digits, and k multiplies by 1,000.
    Check both the words around the amount and the entire span between bounds.
    """
    text = _budget_text(text)
    figures = list(AMOUNT.finditer(text))
    if len(figures) not in (1, 2):
        return None
    if len(figures) == 2 and not RANGE_JOIN.fullmatch(text[figures[0].end():figures[1].start()]):
        return None
    if any((m["prefix"] or "").upper() == "USD" and m["suffix"] for m in figures):
        return None
    if not _valid_intro(text[:figures[0].start()].rstrip(), figures[0]):
        return None
    if not TAIL.fullmatch(text[figures[-1].end():].lstrip()):
        return None
    amounts = [_amount(figure) for figure in figures]
    return amounts if _valid_amounts(amounts) else None


def _first_budget_text(facts: list[dict]) -> str | None:
    """The value of the highest-priority budget fact present, or None when there is none."""
    by_key: dict[str, str] = {}
    for fact in facts:
        by_key.setdefault(str(fact.get("key", "")).strip().lower(), str(fact.get("value", "")))
    return next((by_key[key] for key in BUDGET_KEYS if key in by_key), None)


def _cap_cents(text: str) -> int | None:
    """The largest US dollar figure in ``text`` in cents, or None when it is not clear.

    A non-finite figure is not clear, so no caller can raise on it.
    """
    amounts = parse_usd_amounts(text)
    if not amounts or not math.isfinite(max(amounts)):
        return None
    return int(round(max(amounts) * 100))


def budget_is_unclear(facts: list[dict]) -> bool:
    """Whether the first budget fact present has no unambiguous US dollar amount.

    A lower-priority fact or the default never stands in for it.
    """
    text = _first_budget_text(facts)
    return text is not None and _cap_cents(text) is None


def budget_ceiling_per_traveler_cents(facts: list[dict]) -> int | None:
    """Return the saved per-traveler cap in cents, or None when no cap can be read.

    This is the figure the traveler actually saved. The party ceiling the policy
    judges is this times the party size, so any surface that shows a budget can
    show the same basis the gateway used instead of a second, unrelated number.

    Args:
        facts: Aurora preference facts as ``{"key": ..., "value": ...}`` dicts, highest
            confidence first. When rows share a key, the first one wins.

    Returns:
        The largest US dollar figure in the first budget fact present, in cents. ``None`` when
        the traveler has saved no budget fact, or when the first one has no unambiguous US
        dollar amount; :func:`budget_is_unclear` tells the two apart.
    """
    text = _first_budget_text(facts)
    return _cap_cents(text) if text is not None else None


def budget_ceiling_from_facts(facts: list[dict], travelers: int) -> int:
    """Return the per-trip ceiling in cents from the traveler's saved budget fact.

    Args:
        facts: Aurora preference facts as ``{"key": ..., "value": ...}`` dicts.
        travelers: Party size; the saved budget is per person.

    Returns:
        The largest US dollar figure in the budget fact, per person, times the party size,
        in cents. ``0`` when the first budget fact present is unclear: every priced hold
        is above it, so the gateway policy authorizes nothing. Falls back to
        ``MERIDIAN_DEFAULT_BUDGET_CEILING_CENTS``, a whole-trip default that is not multiplied
        by the party, only when no budget fact is saved at all.
    """
    if budget_is_unclear(facts):
        return 0
    per_traveler = budget_ceiling_per_traveler_cents(facts)
    if per_traveler is not None:
        return per_traveler * max(1, int(travelers))
    return default_budget_cents()
