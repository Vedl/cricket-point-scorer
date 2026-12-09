"""Captain (x2, always in the Best-11, keeper takes over if he didn't play),
Triple Captain (x3) and Bench Boost (top 15, no formation) — chips once each,
one per gameweek, only until the QF cut. Player totals stay raw."""

import pytest

from platform_core import season_ops as so
from season_engine.best11 import select_best_11
from season_engine.chips import BENCH_BOOST, TRIPLE_CAPTAIN, resolve_captain

SQUAD = (
    [{"name": "Bayern Keeper", "role": "Goalkeeper"},
     {"name": "Arsenal Keeper", "role": "Goalkeeper"}]
    + [{"name": f"D{i}", "role": "Defender"} for i in range(6)]
    + [{"name": f"M{i}", "role": "Midfielder"} for i in range(6)]
    + [{"name": "Olise", "role": "Forward"}]
    + [{"name": f"F{i}", "role": "Forward"} for i in range(3)]
)


def _scores(**over):
    s = {"Bayern Keeper": 6, "Arsenal Keeper": 9}
    s.update({f"D{i}": 10 - i for i in range(6)})
    s.update({f"M{i}": 12 - i for i in range(6)})
    s.update({f"F{i}": 8 - i for i in range(3)})
    s["Olise"] = 50
    s.update(over)
    return s


def _room(scores=None, **p_over):
    alice = {"name": "Alice", "budget": 0,
             "squad": [dict(e, team="X", buy_price=1) for e in SQUAD]}
    alice.update(p_over)
    return {
        "tournament_type": "UEFA Champions League 2026/27",
        "gw1_locked": True,
        "current_gameweek": 3,
        "participants": [alice],
        "gameweek_scores": {"3": scores if scores is not None else _scores()},
    }


def _gw_points(room, gw="3"):
    so.lock_gameweek(room, gw)
    row = so.compute_gameweek_standings(room, gw)[0]
    return row


# --- engine --------------------------------------------------------------- #
def test_captain_doubles_and_top_scorers_stay_raw():
    room = _room()
    base = so.compute_gameweek_standings(room, "3")[0]["points"]    # no snapshot yet
    so.set_captain(room, "Alice", "Olise")
    row = _gw_points(room)
    assert row["points"] == base + 50
    olise = next(p for p in row["best_11"] if p["name"] == "Olise")
    assert olise["score"] == 100 and olise["base_score"] == 50 and olise["captain"]
    top = so.top_player_scorers(room)
    assert next(r for r in top if r["player"] == "Olise")["points"] == 50


def test_captain_with_negative_score_is_still_in_best_11():
    room = _room(_scores(Olise=-3))
    so.set_captain(room, "Alice", "Olise")
    row = _gw_points(room)
    assert any(p["name"] == "Olise" and p["score"] == -6 for p in row["best_11"])
    assert len(row["best_11"]) == 11


def test_captain_who_did_not_play_passes_to_best_keeper_who_played():
    s = _scores()
    del s["Olise"]
    room = _room(s)
    so.set_captain(room, "Alice", "Olise")
    row = _gw_points(room)
    assert row["captain"] == "Arsenal Keeper"
    assert next(p for p in row["best_11"] if p["name"] == "Arsenal Keeper")["score"] == 18


def test_keeper_fallback_skips_keeper_who_did_not_play():
    s = _scores()
    del s["Olise"], s["Arsenal Keeper"]
    room = _room(s)
    so.set_captain(room, "Alice", "Olise")
    assert _gw_points(room)["captain"] == "Bayern Keeper"


def test_no_one_played_no_bonus():
    s = _scores()
    del s["Olise"], s["Arsenal Keeper"], s["Bayern Keeper"]
    room = _room(s)
    so.set_captain(room, "Alice", "Olise")
    row = _gw_points(room)
    assert row["captain"] is None
    assert not any(p.get("captain") for p in row["best_11"])


def test_no_captain_picked_means_keeper_captains():
    room = _room()
    row = _gw_points(room)
    assert row["captain"] == "Arsenal Keeper"


def test_triple_captain_triples():
    room = _room()
    so.set_captain(room, "Alice", "Olise")
    so.set_chip(room, "Alice", TRIPLE_CAPTAIN)
    row = _gw_points(room)
    assert next(p for p in row["best_11"] if p["name"] == "Olise")["score"] == 150
    assert row["chip"] == TRIPLE_CAPTAIN
    assert room["participants"][0]["chips_used"] == {TRIPLE_CAPTAIN: "3"}


def test_triple_captain_passes_to_keeper_at_x3():
    s = _scores()
    del s["Olise"]
    room = _room(s)
    so.set_captain(room, "Alice", "Olise")
    so.set_chip(room, "Alice", TRIPLE_CAPTAIN)
    row = _gw_points(room)
    assert next(p for p in row["best_11"] if p["name"] == "Arsenal Keeper")["score"] == 27


def test_bench_boost_is_top_15_no_formation():
    room = _room()
    so.set_captain(room, "Alice", "Olise")
    so.set_chip(room, "Alice", BENCH_BOOST)
    row = _gw_points(room)
    assert len(row["best_11"]) == 15
    raw = sorted(_scores().values(), reverse=True)
    assert row["points"] == sum(raw[:15]) + 50       # Olise doubled
    # Both keepers count — no formation rule.
    names = {p["name"] for p in row["best_11"]}
    assert {"Arsenal Keeper", "Bayern Keeper"} <= names


def test_bench_boost_excludes_binding_ir():
    squad = SQUAD + [{"name": "Extra", "role": "Forward"}]      # 19 = IR binds
    room = _room(_scores(Extra=40))
    room["participants"][0]["squad"] = [dict(e, team="X", buy_price=1) for e in squad]
    room["participants"][0]["ir"] = "Extra"
    so.set_chip(room, "Alice", BENCH_BOOST)
    row = _gw_points(room)
    assert "Extra" not in {p["name"] for p in row["best_11"]}


def test_select_best_11_forces_low_captain_in():
    scores = _scores(F2=-10)
    team, _ = select_best_11(SQUAD, scores, is_football=True, captain="F2",
                             captain_multiplier=2)
    assert any(p["name"] == "F2" for p in team) and len(team) == 11


def test_resolve_captain_uses_fuzzy_names():
    assert resolve_captain([{"name": "Michael Olise", "role": "Forward"}],
                           {"Michael Olisé": 5}, "Michael Olise") == "Michael Olise"


# --- rules ---------------------------------------------------------------- #
def test_captain_and_chip_reset_each_gameweek_and_old_gws_unchanged():
    room = _room()
    # GW2 locked before captaincy existed: no "captain" key -> scored as before.
    room["gameweek_squads"] = {"2": {"Alice": {"squad": SQUAD, "ir": None}}}
    room["gameweek_scores"]["2"] = _scores()
    before = so.compute_gameweek_standings(room, "2")[0]["points"]
    so.set_captain(room, "Alice", "Olise")
    so.set_chip(room, "Alice", BENCH_BOOST)
    so.lock_gameweek(room, "3")
    alice = room["participants"][0]
    assert alice["captain"] is None and alice["active_chip"] is None
    assert so.compute_gameweek_standings(room, "2")[0]["points"] == before
    cum = so.compute_cumulative_standings(room)[0]
    assert cum["by_gameweek"]["3"] == so.compute_gameweek_standings(room, "3")[0]["points"]


def test_chip_once_per_season_and_one_per_gameweek():
    room = _room()
    so.set_chip(room, "Alice", TRIPLE_CAPTAIN)
    with pytest.raises(so.SeasonError, match="one chip per gameweek"):
        so.set_chip(room, "Alice", BENCH_BOOST)
    so.lock_gameweek(room, "3")
    with pytest.raises(so.SeasonError, match="already played"):
        so.set_chip(room, "Alice", TRIPLE_CAPTAIN)
    so.set_chip(room, "Alice", BENCH_BOOST)                 # the other one is fine


def test_cancelled_chip_is_not_spent():
    room = _room()
    so.set_chip(room, "Alice", TRIPLE_CAPTAIN)
    so.set_chip(room, "Alice", None)
    so.lock_gameweek(room, "3")
    assert room["participants"][0].get("chips_used", {}) == {}
    assert so.chip_status(room, "Alice")[TRIPLE_CAPTAIN] == "available"


def test_chips_close_at_qf_cut_and_reopen_on_reverse():
    room = _room()
    room["participants"].append({"name": "Bob", "budget": 0, "squad": []})
    so.set_chip(room, "Alice", TRIPLE_CAPTAIN)
    so.eliminate_below_position(room, "3", 16)                 # R16 cut: still open
    assert so.chips_window_open(room)
    so.eliminate_below_position(room, "3", 1)                  # past the QF cut
    assert not so.chips_window_open(room)
    assert room["participants"][0]["active_chip"] is None      # withdrawn, not spent
    with pytest.raises(so.SeasonError, match="round of 16"):
        so.set_chip(room, "Alice", BENCH_BOOST)
    assert so.chip_status(room, "Alice")[BENCH_BOOST] == "closed"
    so.reverse_last_elimination(room)
    assert so.chips_window_open(room)


def test_chip_queued_after_window_closed_is_not_spent_at_lock():
    room = _room()
    so.set_chip(room, "Alice", BENCH_BOOST)
    room["knockout_history"] = [{"gameweek": "3", "keep_top": 8, "eliminated": []}]
    so.lock_gameweek(room, "3")
    assert room["gameweek_squads"]["3"]["Alice"]["chip"] is None
    assert room["participants"][0].get("chips_used", {}) == {}


def test_captain_must_be_in_squad_and_not_ir():
    room = _room()
    with pytest.raises(so.SeasonError):
        so.set_captain(room, "Alice", "Mbappé")
    so.set_ir(room, "Alice", "F0")
    with pytest.raises(so.SeasonError, match="IR"):
        so.set_captain(room, "Alice", "F0")
    so.set_captain(room, "Alice", "Olise")
    with pytest.raises(so.SeasonError, match="captain"):
        so.set_ir(room, "Alice", "Olise")


def test_captain_released_before_lock_falls_back_to_keeper():
    room = _room()
    so.set_captain(room, "Alice", "Olise")
    alice = room["participants"][0]
    alice["squad"] = [e for e in alice["squad"] if e["name"] != "Olise"]
    row = _gw_points(room)
    assert room["gameweek_squads"]["3"]["Alice"]["captain"] is None
    assert row["captain"] == "Arsenal Keeper"


def test_cricket_rooms_unaffected():
    room = _room()
    room["tournament_type"] = "IPL 2026"
    with pytest.raises(so.SeasonError):
        so.set_captain(room, "Alice", "Olise")
    so.lock_gameweek(room, "3")
    assert "captain" not in room["gameweek_squads"]["3"]["Alice"]


def _firebase_round_trip(obj):
    """Firebase drops null values: ``{"captain": None}`` comes back without the key."""
    if isinstance(obj, dict):
        return {k: _firebase_round_trip(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_firebase_round_trip(v) for v in obj]
    return obj


def test_keeper_rule_survives_firebase_dropping_null_captain():
    # A team with no captain is snapshotted as captain None; after Firebase drops it
    # the snapshot must still score with the keeper as captain.
    room = _room()
    so.lock_gameweek(room, "3")
    room = _firebase_round_trip(room)
    assert "captain" not in room["gameweek_squads"]["3"]["Alice"]
    row = so.compute_gameweek_standings(room, "3")[0]
    assert row["captain"] == "Arsenal Keeper"
    keeper = next(p for p in row["best_11"] if p["name"] == "Arsenal Keeper")
    assert keeper["score"] == 18 and keeper["captain"]


def test_old_snapshots_without_captaincy_flag_score_unchanged():
    room = _room()
    base = so.compute_gameweek_standings(room, "3")[0]["points"]
    room["gameweek_squads"] = {"3": {"Alice": {"squad": SQUAD}}}
    assert so.compute_gameweek_standings(room, "3")[0]["points"] == base
