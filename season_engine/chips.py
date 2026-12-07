"""Captaincy and chips — pure rules, no framework imports.

* Every participant has a captain each gameweek. The captain's score is
  multiplied (x2, or x3 with the Triple Captain chip) and he is always in the
  Best-11. A captain who did not play (no score entry that gameweek — unused subs
  never get one) hands the armband to the participant's highest-scoring keeper
  who did play; if no keeper played either, nobody gets the bonus. No captain
  picked = the keeper rule straight away.
* Triple Captain: captain scores x3 instead of x2.
* Bench Boost: the participant's top 15 scores count, no formation.

The multiplier only ever touches the Best-11 / standings total. A player's own
points (top scorers, player search) always stay at their raw value.
"""

from __future__ import annotations

from typing import Optional

from .best11 import BENCH_BOOST_SIZE, classify_football  # noqa: F401  (re-export)
from .names import build_index, lookup

TRIPLE_CAPTAIN = "triple_captain"
BENCH_BOOST = "bench_boost"
CHIPS = (TRIPLE_CAPTAIN, BENCH_BOOST)
CHIP_LABELS = {TRIPLE_CAPTAIN: "Triple Captain", BENCH_BOOST: "Bench Boost"}


def captain_multiplier(chip: Optional[str]) -> int:
    return 3 if chip == TRIPLE_CAPTAIN else 2


def _best(entry) -> float:
    if isinstance(entry, dict):
        return max(entry.values()) if entry else 0
    try:
        return float(entry)
    except (TypeError, ValueError):
        return 0


def _score_entry(player_scores: dict, index, name: str):
    entry = player_scores.get(name)
    if entry is None:
        entry = lookup(index, name, None)
    return entry


def resolve_captain(
    squad: list[dict],
    player_scores: dict,
    captain: Optional[str],
    *,
    excluded: Optional[str] = None,
) -> Optional[str]:
    """Who actually wears the armband this gameweek.

    ``captain`` if he is in ``squad`` (and not ``excluded`` — the binding IR
    player) and has a score; otherwise the highest-scoring keeper in the squad who
    has a score; otherwise ``None``.
    """
    index = build_index(player_scores)
    names = {p["name"] for p in squad if p["name"] != excluded}
    if captain and captain in names and _score_entry(player_scores, index, captain) is not None:
        return captain
    best_name, best_score = None, None
    for p in squad:
        if p["name"] == excluded:
            continue
        if classify_football(p.get("role", "")) != "GK":
            continue
        entry = _score_entry(player_scores, index, p["name"])
        if entry is None:
            continue
        s = _best(entry)
        if best_score is None or s > best_score:
            best_name, best_score = p["name"], s
    return best_name
