"""Season operations over the room document (gameweek lifecycle + standings).

Bridges the room schema (``participants``, ``gameweek_scores``, ``gameweek_squads``)
to the pure ``season_engine`` algorithms. Pure dict operations — persistence is the
caller's job.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

from season_engine.knockout import select_for_elimination
from season_engine.names import build_index, canonical, lookup
from season_engine.chips import CHIP_LABELS, CHIPS
from season_engine.standings import captaincy_fields, cumulative_standings, gameweek_standings

from .config_layer import SPORT_BY_TOURNAMENT


def _is_football(room: dict) -> bool:
    return SPORT_BY_TOURNAMENT.get(room.get("tournament_type", ""), "cricket") == "football"


def _participants_for_standings(room: dict) -> list[dict]:
    out = []
    for p in room.get("participants", []):
        out.append(
            {
                "name": p["name"],
                "squad": [{"name": s["name"], "role": s.get("role", "")} for s in p.get("squad", [])],
                "ir": p.get("ir"),
            }
        )
    return out


def _participants_for_gameweek(room: dict, gameweek: str) -> list[dict]:
    """Participants with the LOCKED squad snapshot for ``gameweek`` when one
    exists (so points always come from locked squads, never the live ones);
    falls back to the current squad only for gameweeks that were never locked."""
    snap = room.get("gameweek_squads", {}).get(str(gameweek))
    out = []
    for p in _participants_for_standings(room):
        team_snap = (snap or {}).get(p["name"])
        if isinstance(team_snap, dict):
            squad = team_snap.get("squad") or []
            out.append({"name": p["name"],
                        "squad": [{"name": s["name"], "role": s.get("role", "")} for s in squad],
                        "ir": team_snap.get("ir"), **captaincy_fields(team_snap)})
        elif isinstance(team_snap, list):   # legacy snapshot shape
            out.append({"name": p["name"],
                        "squad": [{"name": s["name"], "role": s.get("role", "")} for s in team_snap],
                        "ir": p.get("ir")})
        else:
            out.append(p)
    return out


def compute_gameweek_standings(room: dict, gameweek: str) -> list[dict]:
    # enforce_ir=False = owner rule: the IR only binds for a FULL (>= 19) squad;
    # below that the IR player still counts in Best-11.
    scores = room.get("gameweek_scores", {}).get(str(gameweek), {})
    return gameweek_standings(
        _participants_for_gameweek(room, gameweek), scores,
        is_football=_is_football(room), gameweek=gameweek, enforce_ir=False,
    )


def compute_cumulative_standings(room: dict) -> list[dict]:
    all_scores = {str(k): v for k, v in room.get("gameweek_scores", {}).items()}
    squads_by_gw = room.get("gameweek_squads") or None
    return cumulative_standings(
        _participants_for_standings(room), all_scores,
        is_football=_is_football(room), squads_by_gw=squads_by_gw, enforce_ir=False,
    )


def gameweeks_with_scores(room: dict) -> list[str]:
    return sorted(room.get("gameweek_scores", {}).keys(), key=lambda g: (len(g), g))


def clubs_that_played(room: dict, gameweek: str) -> set[str]:
    """Which teams featured in a scored gameweek, read back from the scores.

    Every football match contributes both sides' ``"{Team} Keeper"`` line, so the
    keeper entries are an exact record of who played — no need to store the
    fixture list separately.
    """
    from .config_layer import room_player_pool
    from .scoring_ops import safe_score_key
    scores = room.get("gameweek_scores", {}).get(str(gameweek), {}) or {}
    teams = {p.team for p in room_player_pool(room)}
    return {t for t in teams if safe_score_key(f"{t} Keeper") in scores}


def audit_unmatched_scores(room: dict, gameweek: str) -> list[dict]:
    """Owned players who scored nothing, but look like a NAME MISMATCH.

    Points reaching no team is the quietest failure this app has: the squad name
    and the source's spelling canonicalise differently, the player is skipped, and
    the only symptom is a slightly lower score. It has happened with
    transliterations ("Lasheen"), split surnames ("Lewis-Skelly") and shortened
    given names ("Maxi Araújo") — each found only by someone noticing weeks later.

    A miss is only reported when it is genuinely suspicious:
      * the player is owned, and scored nothing for this gameweek;
      * his team DID play (so "no points" is not simply "no match");
      * and some scored name shares his surname — the signature of a spelling
        disagreement rather than an unused substitute — or one side is a MONONYM
        whose single name the other contains ("Wesley" for Wesley França, UEFA's
        "Gabriel" for "Gabriel Magalhães"). Mononyms have no surname to compare,
        so the surname test alone let both through for two gameweeks.

    Returns one row per suspect with the candidate names and their points, for an
    admin to eyeball. Never guesses — matching is names.py's job.
    """
    scores = room.get("gameweek_scores", {}).get(str(gameweek), {}) or {}
    if not scores:
        return []
    index = build_index(scores)
    played = clubs_that_played(room, gameweek)
    club_of = {p.name.lower(): p.team for p in _pool_players(room)}

    from .config_layer import registered_names
    registered = registered_names(room)
    owned_index = build_index({
        e["name"]: p["name"]
        for p in _participants_for_gameweek(room, gameweek)
        for e in p.get("squad", [])
    })
    by_surname: dict[str, list[str]] = {}
    by_token: dict[str, list[str]] = {}       # every token of a scored name
    mononyms: dict[str, list[str]] = {}       # scored names that are ONE token
    for key in scores:
        toks = canonical(key).split()
        if toks:
            by_surname.setdefault(toks[-1], []).append(key)
            for t in set(toks):
                by_token.setdefault(t, []).append(key)
            if len(toks) == 1:
                mononyms.setdefault(toks[0], []).append(key)

    rows = []
    for p in _participants_for_gameweek(room, gameweek):
        for entry in p.get("squad", []):
            name = entry["name"]
            if lookup(index, name) is not None:
                continue
            club = club_of.get(name.lower())
            if club is None or club not in played:
                continue
            toks = canonical(name).split()
            near = list(by_surname.get(toks[-1], [])) if toks else []
            if len(toks) == 1:
                near += by_token.get(toks[0], [])     # squad mononym: "Gabriel"
            for t in toks:
                near += mononyms.get(t, [])           # scored mononym: "Wesley"
            near = list(dict.fromkeys(near))
            # A scored name the SOURCE itself registers is a different, real
            # player — not a misspelling of this one. That is the whole test:
            # "Archie Brown" is Fenerbahçe's midfielder, so he is no clue about
            # Bayern's Nathaniel Brown; "Maxi Araújo" appears in no squad list,
            # which is precisely what an unrecognised spelling looks like.
            near = [k for k in near if canonical(k) not in registered]
            # And a name already matched to another squad player cannot be the
            # missing one either.
            near = [k for k in near if lookup(owned_index, k) is None]
            if not near:
                continue          # played-but-unused, not a spelling problem
            rows.append({
                "participant": p["name"],
                "player": name,
                "team": club,
                "candidates": [{"name": k, "points": _best_score(scores[k])} for k in near],
            })
    rows.sort(key=lambda r: (r["participant"], r["player"]))
    return rows


def _pool_players(room: dict):
    from .config_layer import room_player_pool
    return room_player_pool(room)


def _best_score(value) -> int:
    """A score is a number or a ``{position: score}`` dict."""
    if isinstance(value, dict):
        return max(value.values()) if value else 0
    return value


# --- lifecycle ----------------------------------------------------------- #
def set_gameweek_scores(room: dict, gameweek: str, scores: dict[str, int]) -> None:
    """Store a gameweek's per-player scores.

    Keys are forced Firebase-safe here as well as at the scraper's merge step:
    this is the single sink every scoring path reaches, and one illegal key fails
    the whole-document PUT with a 400, taking every other unsaved change with it.
    """
    from .scoring_ops import safe_score_key
    room.setdefault("gameweek_scores", {})[str(gameweek)] = {
        safe_score_key(name): value for name, value in (scores or {}).items()
    }


def parse_scores_text(text: str) -> tuple[dict[str, int], list[str]]:
    """Parse 'Player Name, score' lines into a score dict. Returns (scores, errors)."""
    scores: dict[str, int] = {}
    errors: list[str] = []
    for i, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        if "," not in line:
            errors.append(f"Line {i}: expected 'Player, score'.")
            continue
        name, _, val = line.rpartition(",")
        name = name.strip()
        try:
            scores[name] = int(round(float(val.strip())))
        except ValueError:
            errors.append(f"Line {i}: '{val.strip()}' is not a number.")
    return scores, errors


GW1_BOOST = 100


class SeasonError(Exception):
    """A season action failed (message is user-facing)."""


def _active_participant(room: dict, participant: str) -> dict:
    by = {p["name"]: p for p in room.get("participants", [])}
    p = by.get(participant)
    if p is None:
        raise SeasonError("Unknown team.")
    if p.get("is_eliminated"):
        raise SeasonError("You've been eliminated from the tournament — you can no longer make changes.")
    return p


def set_ir(room: dict, participant: str, player_name) -> None:
    """A participant nominates their Injury Reserve player (or None to clear)."""
    p = _active_participant(room, participant)
    if player_name and not any(e["name"] == player_name for e in p.get("squad", [])):
        raise SeasonError("That player isn't in your squad.")
    if player_name and player_name == p.get("captain"):
        raise SeasonError(f"{player_name} is your captain — pick a different captain before IR-ing him.")
    p["ir"] = player_name or None


# --- captaincy + chips --------------------------------------------------- #
# QF cut = "keep top 8". Once a cut that small has run, the group stage and round
# of 16 are over and Triple Captain / Bench Boost can no longer be played.
CHIP_LAST_CUT = 8


def captaincy_enabled(room: dict) -> bool:
    return _is_football(room)


def chips_window_open(room: dict) -> bool:
    for h in room.get("knockout_history", []) or []:
        try:
            if h.get("keep_top") is not None and int(h["keep_top"]) <= CHIP_LAST_CUT:
                return False
        except (TypeError, ValueError):
            continue
    return True


def set_captain(room: dict, participant: str, player_name) -> None:
    """Pick (or clear, with None) the captain for the upcoming gameweek lock."""
    if not captaincy_enabled(room):
        raise SeasonError("Captains are only used in football rooms.")
    p = _active_participant(room, participant)
    if player_name:
        if not any(e["name"] == player_name for e in p.get("squad", [])):
            raise SeasonError("That player isn't in your squad.")
        if player_name == p.get("ir"):
            raise SeasonError(f"{player_name} is on your IR — he can't be captain.")
    p["captain"] = player_name or None


def chip_status(room: dict, participant: str) -> dict:
    """``{chip: "active" | "used:GW" | "available" | "closed"}`` for one team."""
    by = {p["name"]: p for p in room.get("participants", [])}
    p = by.get(participant) or {}
    used = p.get("chips_used") or {}
    open_ = chips_window_open(room)
    out = {}
    for chip in CHIPS:
        if chip in used:
            out[chip] = f"used:{used[chip]}"
        elif p.get("active_chip") == chip and open_:
            out[chip] = "active"
        elif open_:
            out[chip] = "available"
        else:
            out[chip] = "closed"
    return out


def set_chip(room: dict, participant: str, chip) -> None:
    """Play a chip for the upcoming gameweek (``None`` cancels it). Only one chip
    per gameweek, each once per season, and only until the QF cut. A chip is spent
    when the gameweek locks — cancelling before then keeps it."""
    if not captaincy_enabled(room):
        raise SeasonError("Chips are only used in football rooms.")
    p = _active_participant(room, participant)
    if not chip:
        p["active_chip"] = None
        return
    if chip not in CHIPS:
        raise SeasonError("Unknown chip.")
    label = CHIP_LABELS[chip]
    if not chips_window_open(room):
        raise SeasonError(f"{label} can only be played in the group stage and round of 16.")
    used = p.get("chips_used") or {}
    if chip in used:
        raise SeasonError(f"You already played {label} in GW{used[chip]}.")
    other = p.get("active_chip")
    if other and other != chip:
        raise SeasonError(f"You've already got {CHIP_LABELS.get(other, other)} on this gameweek "
                          "— cancel it first. Only one chip per gameweek.")
    p["active_chip"] = chip


def half_price_release(room: dict, participant: str, player_name: str) -> int:
    """Release a player. Before the GW1 deadline: unlimited half-price refunds.
    After GW1: the first release each gameweek is half-price; any further releases
    that gameweek are FREE (no money back). Players from a nation the admin marked
    as knocked out always refund half price WITHOUT consuming the paid-release
    allowance. Returns the refund."""
    by = {p["name"]: p for p in room.get("participants", [])}
    p = by.get(participant)
    if p is None:
        raise SeasonError("Unknown team.")
    if p.get("is_eliminated"):
        raise SeasonError("You've been eliminated from the tournament — you can no longer release players.")
    e = next((x for x in p.get("squad", []) if x["name"].lower() == player_name.lower()), None)
    if e is None:
        raise SeasonError(f"You don't own {player_name}.")
    if e.get("acquired_via") == "loan":
        raise SeasonError(f"{player_name} is on loan to you — you can't release them.")

    ko = (e.get("team") or "") in set(knocked_out_countries(room))
    if ko:
        refund = math.ceil(e.get("buy_price", 0) / 2)  # KO release: half, no allowance used
    elif not room.get("gw1_locked"):
        refund = math.ceil(e.get("buy_price", 0) / 2)  # unlimited half-price pre-GW1
    elif p.get("half_releases_this_gw", 0) < 1:
        refund = math.ceil(e.get("buy_price", 0) / 2)  # one half-price per GW
        p["half_releases_this_gw"] = p.get("half_releases_this_gw", 0) + 1
    else:
        refund = 0                                    # further releases are free

    p["squad"].remove(e)
    p["budget"] = p.get("budget", 0) + refund
    room.setdefault("transactions", []).append(
        {"ts": datetime.now().isoformat(), "type": "half_release", "participant": participant,
         "player": player_name, "refund": refund, "buy_price": e.get("buy_price", 0),
         "role": e.get("role", ""), "player_team": e.get("team", ""), "ko": ko})
    return refund


# --- knocked-out nations --------------------------------------------------- #
def knocked_out_countries(room: dict) -> list[str]:
    return list(room.get("knocked_out_countries", []) or [])


def mark_country_knocked_out(room: dict, country: str, knocked: bool = True) -> list[str]:
    """Admin marks a nation as knocked out of the tournament (or undoes it).

    While knocked out: players of that nation can't receive open bids (any
    standing open bids on them are cancelled here), and owners may release them
    at half price without using their paid release for the gameweek.
    Returns the names of players whose open bids were cancelled."""
    country = (country or "").strip()
    if not country:
        raise SeasonError("Pick a country.")
    cur = room.setdefault("knocked_out_countries", [])
    cancelled: list[str] = []
    if knocked:
        if country not in cur:
            cur.append(country)
        ob = room.get("open_bids", {}) or {}
        for name in [n for n, b in ob.items() if (b.get("team") or "") == country]:
            del ob[name]
            cancelled.append(name)
        # Also drop sealed market bids on this nation's players.
        from . import bidding_ops as bo
        nation_players = {p["name"].lower() for p in bo._pool(room)
                          if (p.get("team") or "") == country}
        room["active_bids"] = [b for b in room.get("active_bids", [])
                               if (b.get("player") or "").lower() not in nation_players]
    elif country in cur:
        cur.remove(country)
    return cancelled


def lock_gameweek(room: dict, gameweek: str) -> tuple[dict, bool]:
    """Lock squads for a gameweek: apply the IR + 19-cap pipeline per participant,
    snapshot the squads, freeze the market, and (on the first ever lock) grant the
    +100M boost. Returns ``(per_participant_notes, was_first_lock)``.
    """
    from season_engine.squad_lock import lock_participant

    notes_all: dict[str, list[str]] = {}
    for p in room.get("participants", []):
        if p.get("is_eliminated"):
            continue
        released, notes = lock_participant(p)
        if notes:
            notes_all[p["name"]] = notes
        # Log auto-releases (squad-cap trim / unaffordable IR) so they show in the
        # announcements feed and can be reversed by the admin if needed.
        for e in released:
            room.setdefault("transactions", []).append({
                "ts": datetime.now().isoformat(), "type": "half_release",
                "participant": p["name"], "player": e.get("name", "?"), "refund": 0,
                "buy_price": e.get("buy_price", 0), "role": e.get("role", ""),
                "player_team": e.get("team", ""), "auto": True,
                "reason": "auto-released at squad lock",
            })
        p["half_releases_this_gw"] = 0  # reset allowance for the new gameweek

    # Snapshot AFTER the pipeline so scoring uses the locked squads + IR.
    captaincy = captaincy_enabled(room)
    window_open = chips_window_open(room)
    snap = {}
    for p in room.get("participants", []):
        entry = {
            "squad": [{"name": s["name"], "role": s.get("role", "")} for s in p.get("squad", [])],
            "ir": p.get("ir"),
        }
        if captaincy:
            # The flag survives Firebase, which drops ``captain: None``.
            entry["captaincy"] = True
            names = {s["name"] for s in p.get("squad", [])}
            cap = p.get("captain")
            # A captain released/traded/IR'd since he was picked falls back to the
            # keeper rule (stored as None) rather than scoring for a team he left.
            entry["captain"] = cap if (cap in names and cap != p.get("ir")) else None
            chip = p.get("active_chip")
            used = p.get("chips_used") or {}
            if (chip in CHIPS and chip not in used and window_open
                    and not p.get("is_eliminated")):
                entry["chip"] = chip
                p.setdefault("chips_used", {})[chip] = str(gameweek)
            else:
                entry["chip"] = None
            # The armband and chip are picked fresh every gameweek.
            p["captain"] = None
            p["active_chip"] = None
        snap[p["name"]] = entry
    room.setdefault("gameweek_squads", {})[str(gameweek)] = snap
    room["bidding_open"] = False
    room["trading_open"] = False

    # Any trade still unresolved at lock (not yet accepted, or accepted but not
    # admin-approved) dies with the gameweek — auto-rejected, never applied.
    for t in room.get("pending_trades", []):
        if t.get("status") in ("pending", "awaiting_admin"):
            t["status"] = "auto_rejected"

    first = not room.get("gw1_locked")
    if first:
        room["gw1_locked"] = True
        for p in room.get("participants", []):
            p["budget"] = p.get("budget", 0) + GW1_BOOST
    room["locked_gameweek"] = str(gameweek)
    return notes_all, first


# Backwards-compatible alias (simple callers).
def lock_squads_for_gameweek(room: dict, gameweek: str) -> None:
    lock_gameweek(room, gameweek)


def advance_gameweek(room: dict) -> int:
    cur = int(room.get("current_gameweek", 0) or 0)
    new_gw = cur + 1
    room["current_gameweek"] = new_gw
    
    # Auto-return expired loans
    loans = room.get("active_loans", [])
    returned = []
    for l in loans:
        try:
            if int(l.get("return_gameweek", 999)) <= new_gw:
                returned.append(l)
        except (ValueError, TypeError):
            pass
            
    if returned:
        by = {p["name"]: p for p in room.get("participants", [])}
        for loan in returned:
            to_team = by.get(loan["to"])
            from_team = by.get(loan["from"])
            if to_team:
                cur_p = next((p for p in to_team.get("squad", []) if (p.get("name") if isinstance(p, dict) else p) == loan["player"]), None)
                if cur_p is not None:
                    to_team["squad"].remove(cur_p)
            if from_team:
                returned_entry = dict(loan["entry"])
                # Defensive: the returning player is owned outright again — never
                # leave them flagged on-loan (older loan records snapshotted the
                # entry after it was marked, so normalise here too).
                if returned_entry.get("acquired_via") == "loan":
                    returned_entry["acquired_via"] = "trade"
                from_team.setdefault("squad", []).append(returned_entry)
            loans.remove(loan)
            
    return new_gw


# --- top player scorers -------------------------------------------------- #
def _player_point_totals(room: dict, gameweek: str | None = None) -> dict[str, int]:
    """Points per *player* — for a single ``gameweek`` (str) or cumulative across all
    gameweeks (``gameweek=None``). Dual-position scores count the player's best slot."""
    gw_scores = room.get("gameweek_scores", {})
    if gameweek is None:
        sources = gw_scores.values()
    else:
        sources = [gw_scores.get(str(gameweek), {})]
    totals: dict[str, int] = {}
    for scores in sources:
        for player, pts in scores.items():
            if isinstance(pts, dict):     # dual-position: count their best position
                pts = max(pts.values()) if pts else 0
            try:
                totals[player] = totals.get(player, 0) + int(pts)
            except (TypeError, ValueError):
                pass
    return totals


def _player_owner_index(room: dict):
    owner = {}
    for p in room.get("participants", []):
        for e in p.get("squad", []):
            owner[e["name"]] = p["name"]
    return build_index(owner)


def _player_country_index(room: dict):
    """Fuzzy name → country index. A player's squad ``team`` field is their country
    for football (the franchise for cricket), the same field the squad sort uses."""
    country = {}
    for p in room.get("participants", []):
        for e in p.get("squad", []):
            if e.get("team"):
                country[e["name"]] = e["team"]
    return build_index(country)


def top_player_scorers(room: dict, limit: int = 25) -> list[dict]:
    """Cumulative points per *player* across all gameweeks, with current owner."""
    owner_index = _player_owner_index(room)
    country_index = _player_country_index(room)
    rows = [{"player": n, "points": t, "owner": lookup(owner_index, n, "—"),
             "country": lookup(country_index, n, "—")}
            for n, t in _player_point_totals(room).items()]
    rows.sort(key=lambda r: r["points"], reverse=True)
    return rows[:limit]


FOOTBALL_POSITION_ORDER = ("GK", "DEF", "MID", "FWD")
ALL_CLUBS = "All clubs"
ALL_OWNERS = "All owners"
FREE_AGENTS = "Free agents"


def _role_label(room: dict, role: str) -> str:
    """A player's listed position as a filterable label.

    Football pools list free-text roles ("Midfielder", "Centre Back"), so they are
    normalised to GK/DEF/MID/FWD; any other sport keeps its own role names."""
    role = (role or "").strip()
    if SPORT_BY_TOURNAMENT.get(room.get("tournament_type", ""), "cricket") == "football":
        from scoring.positions import map_role_to_pos
        return map_role_to_pos(role) or "—"
    return role or "—"


def _player_pool_index(room: dict):
    """Fuzzy name → ``(position, club)`` from the room's OWN pool (the same list the
    auction is run from), so players nobody owns can still be filtered by position
    and club. Tolerant of the spelling gaps between WhoScored and the pool."""
    from .config_layer import registered_keepers, room_player_pool
    return build_index({p.name: (_role_label(room, p.role), p.team or "—")
                        for p in room_player_pool(room) + registered_keepers(room)})


def player_search_options(room: dict) -> dict[str, list[str]]:
    """Choices for the search filters: ``{"positions", "clubs", "owners"}``."""
    from .config_layer import room_player_pool
    pool = room_player_pool(room)
    labels = {_role_label(room, p.role) for p in pool} - {"—"}
    positions = [x for x in FOOTBALL_POSITION_ORDER if x in labels] \
        + sorted(labels - set(FOOTBALL_POSITION_ORDER))
    clubs = sorted({p.team for p in pool if p.team and p.team != "Unknown"}, key=str.lower)
    owners = [pt["name"] for pt in room.get("participants", []) if pt.get("name")]
    return {"positions": positions, "clubs": clubs,
            "owners": [FREE_AGENTS] + sorted(owners, key=str.lower)}


def search_player_points(room: dict, query: str = "", gameweek: str | None = None,
                         limit: int | None = 50, positions=None, club: str = "",
                         owner: str = "") -> list[dict]:
    """Points per player for a single ``gameweek`` (str) or cumulative (``None``),
    sorted high→low. Each row carries the player's position, club (``country``) and
    current owner.

    Every filter given must hold at once (they combine with AND):
      * ``query``     — case-insensitive substring of the name
      * ``positions`` — any of these listed positions (e.g. ``["DEF", "MID"]``)
      * ``club``      — exact club (or country) name
      * ``owner``     — a team name, or ``FREE_AGENTS`` for unowned players
    Empty / ``ALL_CLUBS`` / ``ALL_OWNERS`` mean "don't filter on this". Position and
    club come from the room's pool, so unowned players are filterable too; a player
    the pool cannot place matches no position/club filter.
    """
    owner_index = _player_owner_index(room)
    country_index = _player_country_index(room)
    pool_index = _player_pool_index(room)
    q = (query or "").strip().lower()
    want_pos = {x.upper() for x in (positions or [])} or None
    want_club = (club or "").strip()
    want_club = "" if want_club == ALL_CLUBS else want_club.lower()
    want_owner = (owner or "").strip()
    want_owner = "" if want_owner == ALL_OWNERS else want_owner

    rows = []
    for n, t in _player_point_totals(room, gameweek).items():
        if q and q not in n.lower():
            continue
        pos, pool_club = lookup(pool_index, n, ("—", "—"))
        who = lookup(owner_index, n, "—")
        club_name = lookup(country_index, n, None) or pool_club
        if want_pos and pos.upper() not in want_pos:
            continue
        if want_club and club_name.lower() != want_club:
            continue
        if want_owner == FREE_AGENTS and who != "—":
            continue
        if want_owner and want_owner != FREE_AGENTS and who != want_owner:
            continue
        rows.append({"player": n, "points": t, "owner": who, "country": club_name,
                     "position": pos})
    rows.sort(key=lambda r: r["points"], reverse=True)
    return rows if limit is None else rows[:limit]


# --- gameweek deadlines + automation ------------------------------------- #
# Trading stays open until T + this many minutes; at T+30m squads lock, the gameweek
# advances and the market freezes. Single source of truth (used here and by the
# deadline push scheduler).
TRADING_LOCK_MIN = 30


def set_deadline(room: dict, gameweek: str, iso: str) -> None:
    room.setdefault("gameweek_deadlines", {})[str(gameweek)] = iso


def deadlines(room: dict) -> dict:
    return room.get("gameweek_deadlines", {})


def set_bidding_deadline(room: dict, iso: str) -> None:
    """Admin sets the bidding deadline for the current gameweek; un-freezes the market."""
    room["bidding_deadline"] = iso
    room["bids_resolved"] = False
    room["locked_for_deadline"] = False
    room["bidding_open"] = True
    room["trading_open"] = True
    if int(room.get("current_gameweek", 0) or 0) < 1:
        room["current_gameweek"] = 1


def trading_open(room: dict, now: datetime) -> bool:
    """Trading is allowed until the trading deadline (bidding deadline + 30m)."""
    from . import bidding_ops as bo
    dl = bo.bidding_deadline(room)
    if dl is None:
        return False
    return now < dl + timedelta(minutes=TRADING_LOCK_MIN)


def deadline_work_due(room: dict, now: datetime) -> bool:
    """Cheap check: does this room have bidding-deadline work pending right now?
    (Awards at the deadline, or the +30m lock/advance/freeze.) Used by the
    per-page live loops so the timeline still fires when the scheduler thread
    is disabled — any connected client drives it."""
    from . import bidding_ops as bo
    dl = bo.bidding_deadline(room)
    if dl is None:
        return False
    if now >= dl and not room.get("bids_resolved"):
        return True
    return now >= dl + timedelta(minutes=TRADING_LOCK_MIN) and not room.get("locked_for_deadline")


def process_room_deadline(room: dict, now: datetime) -> list[str]:
    """Drive the bidding/trading/lock timeline from the single bidding deadline.

    At the deadline: award all standing bids. At deadline+30m: lock squads,
    advance the gameweek, and freeze bidding+trading until the admin sets a new
    deadline. Returns a list of human-readable events that happened.
    """
    from . import bidding_ops as bo
    dl = bo.bidding_deadline(room)
    if dl is None:
        return []
    events: list[str] = []
    awarded = bo.resolve_deadline(room, now)
    if awarded:
        events.append(f"awarded {len(awarded)} open bids")
    if now >= dl + timedelta(minutes=TRADING_LOCK_MIN) and not room.get("locked_for_deadline"):
        gw = str(int(room.get("current_gameweek", 1) or 1))
        lock_gameweek(room, gw)
        advance_gameweek(room)
        room["locked_for_deadline"] = True
        room["bidding_open"] = False
        room["trading_open"] = False
        room["bidding_deadline"] = None      # frozen until admin sets the next one
        room["bids_resolved"] = False
        events.append(f"locked GW{gw}, started the next gameweek, froze the market")
    return events


def process_due_deadlines(room: dict, now: datetime) -> list[str]:
    """Auto-lock + advance any gameweek whose deadline has passed and which hasn't
    been locked yet. Returns the gameweeks processed."""
    processed: list[str] = []
    locked = room.get("gameweek_squads", {})
    for gw, iso in sorted(room.get("gameweek_deadlines", {}).items()):
        if gw in locked:
            continue
        try:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is not None:
                dt = dt.astimezone().replace(tzinfo=None)
        except (ValueError, TypeError):
            continue
        if now >= dt:
            lock_gameweek(room, gw)
            advance_gameweek(room)
            processed.append(gw)
    return processed


# --- knockout ------------------------------------------------------------ #
def eliminated_names(room: dict) -> set[str]:
    return {p["name"] for p in room.get("participants", []) if p.get("is_eliminated")}


def cancel_participant_bids(room: dict, names) -> None:
    """Drop every standing open bid and sealed market bid held by ``names``.

    Called when participants are eliminated so their held budget is freed and no
    stale bid can be awarded to a knocked-out team at the deadline."""
    names = set(names)
    if not names:
        return
    ob = room.get("open_bids", {}) or {}
    for player in [n for n, b in ob.items() if b.get("high_bidder") in names]:
        del ob[player]
    room["active_bids"] = [b for b in room.get("active_bids", [])
                           if b.get("participant") not in names]


def eliminate_for_gameweek(room: dict, gameweek: str, count: int = 1) -> list[str]:
    """Eliminate the bottom ``count`` active participants by that gameweek's Best-11."""
    standings = compute_gameweek_standings(room, gameweek)
    losers = select_for_elimination(
        standings, count=count, already_eliminated=eliminated_names(room)
    )
    by = {p["name"]: p for p in room.get("participants", [])}
    for name in losers:
        if name in by:
            by[name]["is_eliminated"] = True
    cancel_participant_bids(room, losers)
    if losers:
        room.setdefault("knockout_history", []).append(
            {"gameweek": str(gameweek), "eliminated": losers}
        )
    return losers


# Knockout ladder: round name -> how many teams may CONTEST that round. Each cut is
# run before the round it qualifies for, so with 19 teams you keep the top 16 before
# the round-of-16 gameweek, the top 8 before the quarters, and so on. The admin
# presets in the season page mirror this list.
KNOCKOUT_ROUNDS = [
    ("Round of 16", 16),
    ("Quarter-final", 8),
    ("Semi-final", 4),
    ("Final", 2),
    ("Winner", 1),
]


def eliminate_below_position(room: dict, gameweek: str, keep_top: int) -> tuple[list[str], list[str]]:
    """Keep the top ``keep_top`` active teams by CUMULATIVE standings; eliminate the rest.

    Ranking is by cumulative points across all scored gameweeks (the season table),
    NOT the single selected gameweek — the knockout keeps the best teams overall.
    ``gameweek`` is retained only to tag the ``knockout_history`` record (which round
    this cut belongs to), so the round stays reversible/auditable.

    Eliminated teams' players are released into the open-market pool so survivors
    can bid on them in the next round (the FIFA WC knockout flow). Reversible.
    Returns ``(eliminated_names, released_player_names)``.
    """
    standings = compute_cumulative_standings(room)
    already = eliminated_names(room)
    active = [r for r in standings if r["participant"] not in already]
    if len(active) <= keep_top:
        return [], []

    losers = [r["participant"] for r in active[keep_top:]]
    by = {p["name"]: p for p in room.get("participants", [])}
    pool = room.setdefault("unsold_players", [])
    pool_names = {(p.get("name") if isinstance(p, dict) else p) for p in pool}

    entries = []
    released: list[str] = []
    for name in losers:
        p = by.get(name)
        if not p:
            continue
        # Snapshot the squad so the round can be reversed.
        squad_snapshot = [dict(e) for e in p.get("squad", [])]
        entries.append({"name": name, "squad": squad_snapshot})
        p["is_eliminated"] = True
        for e in squad_snapshot:
            if e["name"] not in pool_names:
                pool.append({"name": e["name"], "role": e.get("role", ""), "team": e.get("team", "")})
                pool_names.add(e["name"])
                released.append(e["name"])
        p["squad"] = []  # players are now free agents

    cancel_participant_bids(room, losers)
    room.setdefault("knockout_history", []).append({
        "gameweek": str(gameweek), "keep_top": keep_top,
        "eliminated": losers, "entries": entries, "released": released,
    })
    if not chips_window_open(room):
        # The QF cut closes the chip window: chips queued for the next lock are
        # withdrawn (never spent) so no one sees a chip that will not count.
        for p in room.get("participants", []):
            p["active_chip"] = None
    return losers, released


def reverse_last_elimination(room: dict) -> list[str]:
    """Undo the most recent knockout round.

    Un-eliminates the teams, restores any released squads, and removes the
    released players from the market pool.
    """
    history = room.get("knockout_history", [])
    if not history:
        return []
    last = history.pop()
    by = {p["name"]: p for p in room.get("participants", [])}
    for name in last["eliminated"]:
        if name in by:
            by[name]["is_eliminated"] = False
    # Restore squads (position-cutoff rounds snapshot them).
    for entry in last.get("entries", []):
        if entry["name"] in by:
            by[entry["name"]]["squad"] = entry["squad"]
    # Remove the released players from the market pool.
    released = set(last.get("released", []))
    if released:
        room["unsold_players"] = [
            p for p in room.get("unsold_players", [])
            if (p.get("name") if isinstance(p, dict) else p) not in released
        ]
    return last["eliminated"]
