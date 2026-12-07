"""Reflex state for standings + gameweek management (Phase 8)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

from datetime import datetime

import reflex as rx

from platform_core import bidding_ops
from platform_core.authz import deny_room_admin, is_room_admin
from platform_core import scoring_ops
from platform_core import season_ops as so

from .state import AppState, aload, repo
from .liveness import client_connected

# "Calculate points" scrapes WhoScored and fits the sklearn keeper model. Run inside
# this long-lived web process that work loads curl_cffi / cloudscraper / tls_client
# (native TLS), pandas and sklearn into the heap AND holds several multi-MB match
# pages — a resident footprint that never returns to the OS on the 512 MB box, so
# after one run every request for every user is slow until a redeploy. We instead run
# it in a short-lived CHILD process (see scripts/score_links_worker.py) that exits
# when done, so the kernel reclaims all of that memory. The web process only handles
# lightweight JSON progress/results.
_SCORE_WORKER = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "scripts", "score_links_worker.py",
)
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Standings are identical for every viewer of a room/gameweek, but each client's
# loop recomputed them independently. Cache the computed payload process-wide,
# keyed by the doc version stamp, so N concurrent viewers share ONE compute per
# actual data change (exact invalidation — no TTL staleness window).
_STANDINGS_CACHE: dict = {}      # (code, selected_gw) -> (monotonic_ts, data, current_gw, gameweeks, doc_v)


# Fields the UI may write through set_field. Without a whitelist, setattr with a
# client-supplied name lets anyone set ANY var on this state — including
# is_admin or auth_user — straight over the websocket.
PLAYER_SEARCH_LIMIT = 100  # rows shown; the true match count is displayed alongside
_SEASON_WRITABLE_FIELDS = frozenset({"bid_hold_input", "bidding_deadline_value", "gw_input", "keep_top_input", "pre_gw1_bid_hold_input", "score_links", "show_best11_modal"})


class SeasonState(rx.State):
    room_code: str = ""
    room_name: str = ""
    is_admin: bool = False
    # Authenticated user this session loaded as. Backend-only (leading underscore),
    # so the client can neither read it nor write it through set_field.
    _auth_user: str = ""
    current_gameweek: str = "0"

    cumulative: list[dict[str, str]] = []
    gameweeks: list[str] = []
    selected_gw: str = ""
    gw_standings: list[dict[str, str]] = []
    _gw_best11_cache: dict = {}
    
    # best 11 modal
    show_best11_modal: bool = False
    best11_team_name: str = ""
    best11_players: list[dict[str, str]] = []
    best11_total: str = ""
    best11_chip: str = ""

    # admin gameweek tools
    gw_input: str = "1"
    gw_options: list[str] = [str(i) for i in range(1, 16)]   # dropdown: GW 1..15
    scores_text: str = ""
    msg: str = ""

    # knockout
    eliminated: list[str] = []
    knockout_count: str = "1"
    keep_top_input: str = "16"      # "keep the top N" cutoff for a knockout round

    # player-points search (standings page): find any player's points for a
    # particular gameweek or cumulatively, with their current owner.
    player_query: str = ""
    player_scope_sel: str = "Cumulative"   # "Cumulative" or a gameweek number
    player_results: list[dict[str, str]] = []
    # Search filters. They all apply at once (AND); within positions, any ticked one.
    player_pos_sel: list[str] = []
    player_club_sel: str = so.ALL_CLUBS
    player_owner_sel: str = so.ALL_OWNERS
    player_pos_options: list[str] = []
    player_club_options: list[str] = [so.ALL_CLUBS]
    player_owner_options: list[str] = [so.ALL_OWNERS]
    player_match_count: int = 0       # matches before the display cap

    # top scorers + deadlines
    top_scorers: list[dict[str, str]] = []
    deadline_gw: str = "1"
    deadline_value: str = ""        # ISO-ish datetime-local string
    deadlines: list[dict[str, str]] = []
    bidding_deadline_value: str = ""
    bidding_deadline_str: str = ""
    # Bid hold: hours a leading bid must stand unchallenged before it wins the player.
    bid_hold_input: str = ""            # after the GW1 deadline
    pre_gw1_bid_hold_input: str = ""    # until the GW1 deadline
    bid_hold_active: str = ""           # what is in force right now, for display
    # WhoScored auto-scoring
    score_links: str = ""
    scoring_running: bool = False
    scoring_done: int = 0          # matches scraped so far
    scoring_total: int = 0         # matches to scrape this run
    scoring_pct: int = 0           # 0-100 for the progress bar
    scoring_status: str = ""       # live "Scraped 3/24…" line
    scoring_failed: list[str] = [] # match labels WhoScored blocked this run
    scoring_fail_reason: str = ""  # why they failed, e.g. ScraperAPI out of credits
    # Owned players whose points matched no squad name — see
    # season_ops.audit_unmatched_scores. Points reaching nobody is silent
    # otherwise, so it is surfaced next to the standings rather than on request.
    unmatched: list[dict[str, str]] = []
    # Self-healing refresh (see RoomState.watching): repopulate standings after a
    # reconnect / free-tier restart instead of staying blank.
    watching: bool = False
    loop_running: bool = False
    # Consecutive ticks our own client was absent from Reflex's live-socket map.
    # Backend var (leading underscore) so it never goes over the wire. Two strikes
    # → standings_loop self-terminates instead of forever emitting deltas to a
    # disconnected client.
    _liveness_misses: int = 0
    # Change-gate markers (backend-only): the doc version + gameweek selection this
    # client last rendered. Standings can only change when the doc changes, so an
    # unchanged tick skips the compute-cache lookup AND the re-assignment (which
    # would re-send the whole table as a delta every 12s).
    _last_seen_v: int = -1
    _last_gw: str = ""

    @rx.event
    def set_field(self, name: str, value):
        if name not in _SEASON_WRITABLE_FIELDS:
            return
        setattr(self, name, value)

    @rx.var
    def player_scope_options(self) -> list[str]:
        return ["Cumulative"] + self.gameweeks

    @rx.event
    def set_player_query(self, q: str):
        self.player_query = q
        self._run_player_search()

    @rx.event
    def set_player_scope(self, scope: str):
        self.player_scope_sel = scope or "Cumulative"
        self._run_player_search()

    @rx.event
    def toggle_player_pos(self, pos: str):
        if pos in self.player_pos_sel:
            self.player_pos_sel = [x for x in self.player_pos_sel if x != pos]
        else:
            self.player_pos_sel = self.player_pos_sel + [pos]
        self._run_player_search()

    @rx.event
    def set_player_club(self, club: str):
        self.player_club_sel = club or so.ALL_CLUBS
        self._run_player_search()

    @rx.event
    def set_player_owner(self, owner: str):
        self.player_owner_sel = owner or so.ALL_OWNERS
        self._run_player_search()

    @rx.event
    def clear_player_filters(self):
        self.player_query = ""
        self.player_pos_sel = []
        self.player_club_sel = so.ALL_CLUBS
        self.player_owner_sel = so.ALL_OWNERS
        self._run_player_search()

    @rx.var
    def player_filters_active(self) -> bool:
        return bool(self.player_query.strip() or self.player_pos_sel
                    or self.player_club_sel != so.ALL_CLUBS
                    or self.player_owner_sel != so.ALL_OWNERS)

    def _load_player_filter_options(self, room: dict):
        opts = so.player_search_options(room)
        self.player_pos_options = opts["positions"]
        self.player_club_options = [so.ALL_CLUBS] + opts["clubs"]
        self.player_owner_options = [so.ALL_OWNERS] + opts["owners"]

    def _run_player_search(self, room: dict | None = None):
        if room is None:
            _, _, room = self._load_room()
        if not room:
            self.player_results = []
            self.player_match_count = 0
            return
        gw = None if self.player_scope_sel == "Cumulative" else self.player_scope_sel
        rows = so.search_player_points(
            room, self.player_query, gameweek=gw, limit=None,
            positions=self.player_pos_sel, club=self.player_club_sel,
            owner=self.player_owner_sel)
        self.player_match_count = len(rows)
        self.player_results = [
            {"player": r["player"], "points": str(r["points"]),
             "country": r["country"], "owner": r["owner"], "position": r["position"]}
            for r in rows[:PLAYER_SEARCH_LIMIT]
        ]

    def _load_room_as_admin(self):
        """Load the room for an ADMIN action, or refuse it.

        The plain ``_load_room`` also serves read paths (standings, player search),
        so permission is enforced here instead. Hiding the admin panel is not a
        check: these handlers are reachable over the websocket regardless of what
        the client rendered. Non-admins get ``room=None``; every caller bails on it.
        """
        code, doc, room = self._load_room()
        if room is not None and deny_room_admin(room, self._auth_user):
            self.is_admin = False
            self.msg = "⛔ Only the room admin can do that."
            return code, doc, None
        return code, doc, room

    def _load_room(self):
        code = (self.router._page.params.get("room", "") or "").upper()
        doc = repo.load()
        return code, doc, doc.get("rooms", {}).get(code)

    @rx.event
    async def on_load_standings(self):
        app = await self.get_state(AppState)
        # Break as soon as inputs are ready (usually instant). Don't wait on
        # is_hydrated — it's set only after on_load finishes, so waiting on it just
        # burned ~5s per load. See RoomState.on_load_hub for the full explanation.
        code = ""
        for _ in range(60):
            code = (self.router._page.params.get("room", "") or "").upper()
            if code and (app.auth_user or app.is_hydrated):
                break
            await asyncio.sleep(0.05)
        if not app.auth_user and not app.spectating:
            return rx.redirect("/")
        if not code:
            return
        try:
            doc = await aload()
            room = doc.get("rooms", {}).get(code)
            if room is None:
                return rx.redirect("/rooms") if app.auth_user else rx.redirect("/")
            self.room_code = code
            self.room_name = room.get("name", "")
            self._auth_user = app.auth_user
            self.is_admin = is_room_admin(room, app.auth_user)
            self.current_gameweek = str(room.get("current_gameweek", 0) or 0)
            self.gameweeks = so.gameweeks_with_scores(room)
            if not self.selected_gw and self.gameweeks:
                self.selected_gw = self.gameweeks[-1]
            self._load_bid_hold(room)
            self._recompute(room)
            self._load_player_filter_options(room)
            self._run_player_search(room)
        except Exception as exc:
            print(f"[on_load_standings] {exc}")
        self.watching = True
        if not self.loop_running:
            return SeasonState.standings_loop

    @rx.event(background=True)
    async def standings_loop(self):
        """Repopulate standings periodically so the table comes back after a reconnect
        or free-tier restart (the page has no other live updater)."""
        async with self:
            if self.loop_running:
                return
            self.loop_running = True
        try:
            while True:
                async with self:
                    if not self.watching or not self.room_code:
                        return
                    # Self-terminate once our own client is gone, instead of
                    # ticking forever and emitting deltas Reflex discards with a
                    # "disconnected client" warning. Two consecutive misses
                    # (~2 ticks = ~24s at the 12s interval below) before quitting,
                    # so a live client surviving a transient gap is spared.
                    if client_connected(self):
                        self._liveness_misses = 0
                    else:
                        self._liveness_misses += 1
                        if self._liveness_misses >= 2:
                            self.watching = False
                            return
                    code = self.room_code
                try:
                    async with self:
                        selected_gw = self.selected_gw
                    # Change gate: standings are a pure function of the doc, so while
                    # the version stamp and the viewer's gameweek selection are
                    # unchanged this tick can't alter anything — skip everything
                    # (no copy, no compute, no delta).
                    v = repo.doc_version()
                    if v == self._last_seen_v and selected_gw == self._last_gw:
                        await asyncio.sleep(12)
                        continue
                    key = (code, selected_gw)
                    cached = _STANDINGS_CACHE.get(key)
                    if cached and len(cached) >= 5 and cached[4] == v:
                        _, data, cur_gw, gws, _ = cached
                    else:
                        # load_room is served from the in-memory snapshot (~0.6ms),
                        # so it's cheap enough to call directly without a thread.
                        room = await asyncio.to_thread(repo.load_room, code)
                        if room is None:
                            await asyncio.sleep(12)
                            continue
                        data = await asyncio.to_thread(
                            self._compute_standings_data, room, selected_gw)
                        cur_gw = str(room.get("current_gameweek", 0) or 0)
                        gws = so.gameweeks_with_scores(room)
                        _STANDINGS_CACHE[key] = (time.monotonic(), data, cur_gw, gws, v)
                        # Drop stale entries so the cache can't grow unbounded.
                        for k in [k for k, v2 in _STANDINGS_CACHE.items()
                                  if time.monotonic() - v2[0] > 60]:
                            _STANDINGS_CACHE.pop(k, None)
                    async with self:
                        self.current_gameweek = cur_gw
                        self.gameweeks = gws
                        self._assign_standings(data)
                        # Pre-compute version: a save landing mid-render is re-rendered
                        # on the next tick, never skipped.
                        self._last_seen_v = v
                        self._last_gw = selected_gw
                except Exception as exc:
                    print(f"[standings_loop] tick failed, continuing: {exc}")
                await asyncio.sleep(12)
        finally:
            async with self:
                self.loop_running = False

    @rx.event
    def stop_watching(self):
        self.watching = False

    @staticmethod
    def _compute_standings_data(room: dict, selected_gw: str) -> dict:
        """Pure computation of everything _recompute assigns. No ``self`` access, so
        it can run in a worker thread (asyncio.to_thread) and keep the heavy Best-11
        search off the event loop / state lock — a slow tick must never block other
        users or peg the worker."""
        eliminated = sorted(so.eliminated_names(room))
        elim = set(eliminated)
        cumulative = [
            {"participant": r["participant"] + (" ❌" if r["participant"] in elim else ""),
             "points": str(r["points"])}
            for r in so.compute_cumulative_standings(room)
        ]
        gw_standings: list[dict] = []
        best11_cache: dict = {}
        if selected_gw:
            standings = so.compute_gameweek_standings(room, selected_gw)
            from season_engine.chips import CHIP_LABELS, TRIPLE_CAPTAIN
            gw_standings = [
                {"participant": r["participant"], "points": str(r["points"]),
                 "warn": "⚠️" if r.get("warnings") else "",
                 "chip": CHIP_LABELS.get(r.get("chip") or "", "")}
                for r in standings
            ]
            # Show each Best-11 in formation order: GK, DEF, MID, FWD (cricket:
            # WK, BAT, AR, BWL), highest scorer first within each line.
            pos_order = {"GK": 0, "DEF": 1, "MID": 2, "FWD": 3,
                         "WK": 0, "BAT": 1, "AR": 2, "BWL": 3}
            best11_cache = {
                r["participant"]: [
                    {"name": p["name"], "role": p.get("category", p.get("role", "")),
                     "score": str(p["score"]),
                     "cap": ("TC" if r.get("chip") == TRIPLE_CAPTAIN else "C") if p.get("captain") else "",
                     "base": str(p.get("base_score", p["score"]))}
                    for p in sorted(
                        r.get("best_11", []),
                        key=lambda p: (pos_order.get(p.get("category", ""), 9), -p["score"]),
                    )
                ] for r in standings
            }
        top_scorers = [
            {"player": r["player"], "points": str(r["points"]),
             "country": r["country"], "owner": r["owner"]}
            for r in so.top_player_scorers(room, limit=20)
        ]
        unmatched = []
        if selected_gw:
            for r in so.audit_unmatched_scores(room, selected_gw):
                cands = ", ".join(f"{c['name']} ({c['points']} pts)" for c in r["candidates"])
                unmatched.append({"participant": r["participant"], "player": r["player"],
                                  "team": r["team"], "candidates": cands})
        locked = room.get("gameweek_squads", {})
        deadlines = [
            {"gw": gw, "when": iso[:16].replace("T", " "),
             "status": "locked" if gw in locked else "scheduled"}
            for gw, iso in sorted(room.get("gameweek_deadlines", {}).items())
        ]
        return {
            "eliminated": eliminated, "cumulative": cumulative,
            "gw_standings": gw_standings, "best11_cache": best11_cache,
            "top_scorers": top_scorers, "deadlines": deadlines,
            "unmatched": unmatched,
        }

    def _assign_standings(self, data: dict):
        self.eliminated = data["eliminated"]
        self.cumulative = data["cumulative"]
        self.gw_standings = data["gw_standings"]
        self._gw_best11_cache = data["best11_cache"]
        self.top_scorers = data["top_scorers"]
        self.deadlines = data["deadlines"]
        if self.unmatched != data["unmatched"]:
            self.unmatched = data["unmatched"]

    def _recompute(self, room: dict):
        self._assign_standings(self._compute_standings_data(room, self.selected_gw))

    @rx.event
    def select_gw(self, gw: str):
        self.selected_gw = gw
        _, _, room = self._load_room()
        if room:
            self._recompute(room)

    @rx.event
    def open_best11(self, team_name: str):
        self.best11_team_name = team_name
        self.best11_players = self._gw_best11_cache.get(team_name, [])
        self.best11_chip = ""
        for row in self.gw_standings:
            if row["participant"] == team_name:
                self.best11_total = row["points"]
                self.best11_chip = row.get("chip", "")
                break
        self.show_best11_modal = True

    @rx.event
    def close_best11(self):
        self.show_best11_modal = False

    @rx.event
    def save_scores(self):
        self.msg = ""
        scores, errors = so.parse_scores_text(self.scores_text)
        if errors:
            self.msg = "⚠️ " + " ".join(errors[:3])
            return
        if not scores:
            self.msg = "⚠️ No scores entered."
            return
        code, doc, room = self._load_room_as_admin()
        if not room:
            return
        so.set_gameweek_scores(room, self.gw_input, scores)
        scoring_ops.forget_gameweek_matches(room, self.gw_input)
        repo.save(doc)
        self.selected_gw = str(self.gw_input)
        self.gameweeks = so.gameweeks_with_scores(room)
        self._recompute(room)
        self.msg = f"✅ Saved {len(scores)} scores for GW{self.gw_input}."

    @rx.event
    def lock_squads(self):
        code, doc, room = self._load_room_as_admin()
        if not room:
            return
        so.lock_squads_for_gameweek(room, self.gw_input)
        repo.save(doc)
        self.msg = f"🔒 Locked squads for GW{self.gw_input}."

    @rx.event
    def advance_gw(self):
        code, doc, room = self._load_room_as_admin()
        if not room:
            return
        gw = so.advance_gameweek(room)
        repo.save(doc)
        self.current_gameweek = str(gw)
        self.msg = f"⏭️ Advanced to GW{gw}."

    @rx.event
    def do_eliminate(self):
        self.msg = ""
        if not self.selected_gw:
            self.msg = "⚠️ Select a gameweek with scores first."
            return
        code, doc, room = self._load_room_as_admin()
        if not room:
            return
        try:
            count = max(1, int(self.knockout_count or 1))
        except ValueError:
            count = 1
        losers = so.eliminate_for_gameweek(room, self.selected_gw, count)
        repo.save(doc)
        self._recompute(room)
        self.msg = (f"❌ Eliminated: {', '.join(losers)}" if losers
                    else "No active participants to eliminate.")

    def _load_bid_hold(self, room: dict):
        """Mirror the room's bid-hold settings (and which one is live) into state."""
        self.bid_hold_input = str(room.get("bid_hold_hours")
                                  or bidding_ops.DEFAULT_BID_HOLD_HOURS)
        self.pre_gw1_bid_hold_input = str(room.get("pre_gw1_bid_hold_hours")
                                          or bidding_ops.DEFAULT_PRE_GW1_BID_HOLD_HOURS)
        now = datetime.now()
        hours = bidding_ops.bid_hold_hours(room, now)
        phase = "after the GW1 deadline" if bidding_ops.gw1_deadline_passed(room, now) \
            else "until the GW1 deadline"
        self.bid_hold_active = f"{hours}h in force now ({phase})"

    @rx.event
    def save_bid_hold(self, pre_gw1: bool):
        """Admin sets how long a leading bid must stand before it wins the player."""
        self.msg = ""
        code, doc, room = self._load_room_as_admin()
        if not room:
            return
        value = self.pre_gw1_bid_hold_input if pre_gw1 else self.bid_hold_input
        try:
            hours = bidding_ops.set_bid_hold_hours(room, value, pre_gw1=pre_gw1)
        except Exception as exc:
            self.msg = f"⚠️ {exc}"
            return
        repo.save(doc)
        self._load_bid_hold(room)
        when = "until the GW1 deadline" if pre_gw1 else "after the GW1 deadline"
        self.msg = (f"⏳ A leading bid now wins the player after {hours}h unchallenged "
                    f"({when}). Existing bids keep the deadline they were placed with.")

    @rx.event
    def save_bidding_deadline(self):
        self.msg = ""
        if not self.bidding_deadline_value:
            self.msg = "⚠️ Pick a date & time for the bidding deadline."
            return
        code, doc, room = self._load_room_as_admin()
        if not room:
            return
        so.set_bidding_deadline(room, self.bidding_deadline_value)
        repo.save(doc)
        # Denormalise the deadline into the isolated push index so the cron tick can find
        # it without ever reading the auction doc; reset this room's fired markers since
        # a fresh deadline starts a new alert schedule. Never let this break setting it.
        try:
            from platform_core import push
            push.set_deadline_index(code, self.bidding_deadline_value,
                                    str(room.get("current_gameweek", 1)))
            push.clear_fired(code)
        except Exception as exc:
            print(f"[push] deadline index update failed: {exc}")
        self.bidding_deadline_str = self.bidding_deadline_value.replace("T", " ")
        self.msg = ("⏰ Deadline set. Bidding opens now; new players until −1h, raise-only "
                    "(+5M) in the final 30m, bids award at the deadline, trading until +30m, "
                    "then squads auto-lock and the next gameweek starts.")

    @rx.event(background=True)
    async def run_whoscored_scoring(self):
        async with self:
            if self.scoring_running:
                return
            # Background handler: it loads the room itself rather than going
            # through _load_room_as_admin, so it must check permission here.
            _, _, room = self._load_room()
            if room is None or deny_room_admin(room, self._auth_user):
                self.is_admin = False
                self.msg = "⛔ Only the room admin can do that."
                return
            self.scoring_running = True
            self.msg = ""
            gw = self.gw_input
            links, rejected = scoring_ops.split_links(self.score_links)
            code = self.room_code
            self.scoring_total = len(links)
            self.scoring_done = 0
            self.scoring_pct = 0
            self.scoring_failed = []
            self.scoring_fail_reason = ""
            self.scoring_status = f"Starting… 0/{len(links)} matches"
        if rejected:
            # Refuse the whole paste rather than guess: a stray line is usually a
            # copy-paste slip, and the admin should fix it before a run starts.
            shown = ", ".join(f"“{r[:40]}”" for r in rejected[:3])
            async with self:
                self.scoring_running = False
                self.scoring_status = ""
                self.msg = (f"⚠️ {len(rejected)} line(s) aren't WhoScored match links "
                            f"(https://www.whoscored.com/matches/…): {shown}. "
                            "Remove them and try again.")
            return
        if not links:
            async with self:
                self.scoring_running = False
                self.scoring_status = ""
                self.msg = "⚠️ Paste at least one WhoScored match link."
            return
        doc = repo.load()
        room = doc.get("rooms", {}).get(code)
        if room is None:
            async with self:
                self.scoring_running = False
                self.scoring_status = ""
            return
        # Scrape + score in a SHORT-LIVED CHILD PROCESS (see _SCORE_WORKER note at
        # top of file). The child loads the whole heavy stack (curl_cffi, cloudscraper,
        # tls_client, pandas, the sklearn keeper model) and holds the multi-MB match
        # pages; when it exits, the kernel reclaims all of it — so a scoring run can no
        # longer leave the 512 MB web process bloated and laggy for everyone. It is
        # also network-bound, so the worker scrapes a few matches at once (bounded) and
        # streams per-match progress back as NDJSON, preserving the live progress bar.
        is_football = scoring_ops.is_football_room(room)
        countries = scoring_ops.fifa_countries(room) if is_football else []
        totals: dict = {}
        failed: list[str] = []
        scored: list[str] = []
        reason = ""
        n = len(links)
        payload = json.dumps(
            {"links": links, "is_football": is_football, "countries": countries,
             "positions": scoring_ops.registered_positions(room) if is_football else {}})
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, _SCORE_WORKER,
                cwd=_REPO_ROOT,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            proc.stdin.write(payload.encode())
            await proc.stdin.drain()
            proc.stdin.close()
            # Stream the worker's NDJSON: progress lines drive the bar, the result line
            # carries the merged totals + the matches WhoScored blocked this run.
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line.decode())
                except ValueError:
                    continue
                if msg.get("t") == "progress":
                    done = int(msg.get("done", 0))
                    async with self:
                        self.scoring_done = done
                        self.scoring_pct = int(done * 100 / max(1, n))
                        self.scoring_status = f"Scraped {done}/{n} matches…"
                elif msg.get("t") == "result":
                    totals = msg.get("totals") or {}
                    failed = list(msg.get("failed") or [])
                    scored = list(msg.get("scored") or [])
                    reason = str(msg.get("reason") or "")
            await proc.wait()
            if proc.returncode and not totals:
                err = (await proc.stderr.read()).decode(errors="replace")[-400:]
                print(f"[run_whoscored_scoring] worker exit {proc.returncode}: {err}")
        except Exception as exc:
            print(f"[run_whoscored_scoring] worker failed: {exc}")
        action = ""
        if totals:
            # Re-load: the scrape can take minutes, and the doc read before it may
            # be stale by now (bids, trades) — saving that copy would undo them.
            doc = repo.load()
            room = doc.get("rooms", {}).get(code) or room
            action = scoring_ops.apply_scoring_run(room, gw, totals, scored)
            if action != "conflict":
                repo.save(doc)
        async with self:
            self.scoring_running = False
            self.scoring_status = ""
            self.scoring_pct = 0
            self.scoring_failed = failed
            self.scoring_fail_reason = reason
            ok = n - len(failed)
            if action == "conflict":
                self.msg = (f"⚠️ Nothing saved. This run re-scored some of the matches "
                            f"already in GW{gw} but not all of them, and their old points "
                            f"can't be separated out. Paste EVERY match link for GW{gw} "
                            "to re-score it, or only matches it doesn't have yet.")
            elif totals:
                self.selected_gw = str(gw)
                self.gameweeks = so.gameweeks_with_scores(room)
                self._recompute(room)
                how = ("added to" if action == "added" else "saved for")
                self.msg = (f"✅ {ok}/{n} match(es) scored and {how} GW{gw} "
                            f"({len(room['gameweek_scores'][str(gw)])} players).")
            else:
                self.msg = "⚠️ No scores scraped — every match link failed."
            if failed:
                self.msg += (f"  ⚠️ {len(failed)} match(es) failed — listed below. "
                             "Retrying with just those links adds them to the gameweek "
                             "without touching the ones already scored.")

    @rx.event
    def save_deadline(self):
        self.msg = ""
        if not self.deadline_value:
            self.msg = "⚠️ Pick a date & time."
            return
        code, doc, room = self._load_room_as_admin()
        if not room:
            return
        so.set_deadline(room, self.deadline_gw, self.deadline_value)
        repo.save(doc)
        self._recompute(room)
        self.msg = (f"⏰ GW{self.deadline_gw} deadline set — squads auto-lock & the next "
                    f"gameweek starts then.")

    @rx.event
    def run_knockout_round(self, keep_top: int):
        """FIFA-style: keep top N, eliminate the rest, free their players to market."""
        self.msg = ""
        if not self.selected_gw:
            self.msg = "⚠️ Select a gameweek with scores first."
            return
        code, doc, room = self._load_room_as_admin()
        if not room:
            return
        elim, released = so.eliminate_below_position(room, self.selected_gw, int(keep_top))
        repo.save(doc)
        self._recompute(room)
        if elim:
            self.msg = (f"❌ Eliminated {', '.join(elim)} · released {len(released)} "
                        f"players to the open market for the next round.")
        else:
            self.msg = "No teams below the cutoff — nobody eliminated."

    @rx.event
    def run_knockout_keep_top(self):
        """Knockout round with an admin-typed cutoff (e.g. 19 teams -> keep 16)."""
        try:
            keep_top = int(self.keep_top_input)
        except (TypeError, ValueError):
            self.msg = "⚠️ Enter a whole number of teams to keep."
            return
        if keep_top < 1:
            self.msg = "⚠️ Keep at least 1 team."
            return
        return SeasonState.run_knockout_round(keep_top)

    @rx.event
    def reverse_elimination(self):
        code, doc, room = self._load_room_as_admin()
        if not room:
            return
        restored = so.reverse_last_elimination(room)
        repo.save(doc)
        self._recompute(room)
        self.msg = (f"↩️ Restored: {', '.join(restored)}" if restored
                    else "Nothing to reverse.")
