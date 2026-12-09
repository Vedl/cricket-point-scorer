"""Room hub state — replaces the (removed) in-app live auction.

The live auction now happens off-app (Zoom); the hub shows the participant's own
team (budget, squad, IR) and every other team at a glance, plus IR selection and
half-price releases.
"""

from __future__ import annotations

import asyncio
import reflex as rx

from platform_core.authz import is_room_admin

from platform_core import season_ops as so
from platform_core.season_ops import SeasonError

from .state import AppState, aload, repo
from .liveness import client_connected

# Cumulative standings are identical for every member of a room, but each hub
# client's loop recomputed them (Best-11 search across every scored gameweek —
# tens of ms, and growing every gameweek). Cache the result process-wide keyed by
# the doc version stamp: recomputed once per actual data change, shared by all
# clients and page loads, exact invalidation (no TTL staleness).
_CUM_STANDINGS_CACHE: dict[str, tuple[int, list]] = {}


def _cached_cum_standings(code: str, room: dict) -> list[dict]:
    v = repo.doc_version()
    hit = _CUM_STANDINGS_CACHE.get(code)
    if hit is not None and v and hit[0] == v:
        return hit[1]
    data = so.compute_cumulative_standings(room)
    if v:
        _CUM_STANDINGS_CACHE[code] = (v, data)
    return data


# Fields the UI may write through set_field. Without a whitelist, setattr with a
# client-supplied name lets anyone set ANY var on this state — including
# is_admin or auth_user — straight over the websocket.
_ROOM_WRITABLE_FIELDS = frozenset({"rename_input", "squads_search"})


class RoomState(rx.State):
    room_code: str = ""
    room_name: str = ""
    tournament: str = ""
    is_admin: bool = False
    # Room that is_admin/my_team were resolved for. Backend-only (leading
    # underscore), so it is never sent to — or settable by — the client.
    _identity_room: str = ""
    is_spectator: bool = False
    my_team: str = ""

    my_budget: int = 0
    my_squad: list[dict[str, str]] = []
    my_ir: str = ""
    # Captaincy + chips (football rooms only). Chip status strings come from
    # season_ops.chip_status: "available" | "active" | "closed" | "Used in GW<n>".
    captaincy_on: bool = False
    my_captain: str = ""
    tc_status: str = "available"
    bb_status: str = "available"
    locked_captain: str = ""
    locked_chip: str = ""
    # True once this member's team has been knocked out of the league — they can
    # no longer make squad changes (enforced server-side in season_ops/market_ops).
    am_eliminated: bool = False
    teams: list[dict[str, str]] = []
    # detailed squads viewer
    all_team_names: list[str] = []
    view_team_sel: str = ""
    view_squad: list[dict[str, str]] = []
    view_budget: str = "0"
    view_ir: str = ""
    squads_search: str = ""
    squads_search_results: list[dict[str, str]] = []
    locked_gws: list[str] = []
    view_locked_gw: str = ""
    locked_rows: list[dict[str, str]] = []
    confirm_release_player: str = ""
    current_gameweek: str = "0"
    gw1_locked: bool = False
    next_deadline: str = ""
    msg: str = ""
    rename_input: str = ""
    rename_error: str = ""
    squad_sort_by: str = "Price"
    # --- personal dashboard (the "hub") ---
    my_rank: str = "—"
    my_points: str = "0"
    my_bids: list[dict[str, str]] = []          # open bids I'm currently leading
    my_bids_total: str = "0"
    my_wins: list[dict[str, str]] = []          # open-bidding wins since my last visit
    hub_trades: list[dict[str, str]] = []       # trades proposed TO me (pending)

    # Self-healing refresh: the hub/squads/standings pages have no live updater, so
    # after a free-tier spin-down/restart a reconnecting client kept its emptied state
    # forever (on_load doesn't re-fire on reconnect). watching/loop_running drive a
    # light background loop that re-fetches the room so the data always comes back.
    watching: bool = False
    loop_running: bool = False
    # Consecutive ticks our own client was absent from Reflex's live-socket map.
    # Backend var (leading underscore) so it never goes over the wire. Two strikes
    # → the loop self-terminates (see hub_loop) instead of forever emitting deltas
    # to a disconnected client.
    _liveness_misses: int = 0
    # Change-gate marker (backend-only): the doc version this client last rendered.
    # Nothing on the hub depends on wall-clock (countdown-free page), so while the
    # doc is unchanged and identity is resolved a tick is a no-op.
    _last_seen_v: int = -1

    @rx.event
    def select_sort_by(self, val: str):
        self.squad_sort_by = val
        code, doc, room = self._load()
        if room:
            self._refresh(room)
            self._compute_view(room)

    @rx.event
    def set_field(self, name: str, value):
        if name not in _ROOM_WRITABLE_FIELDS:
            return
        setattr(self, name, value)

    def _load(self):
        code = (self.router._page.params.get("room", "") or "").upper()
        doc = repo.load()
        return code, doc, doc.get("rooms", {}).get(code)

    @rx.event
    def handle_rename(self):
        if self.is_spectator:
            return
        code, doc, room = self._load()
        if not room:
            return
        new = self.rename_input.strip()
        if new == self.my_team:
            self.rename_error = ""
            return
        from platform_core.admin_ops import rename_team, AdminError
        try:
            rename_team(room, self.my_team, new)
            repo.save(doc)
            self.rename_error = ""
            self.my_team = new
            self.rename_input = ""
            self._refresh(room)
            return rx.window_alert(f"Team successfully renamed to {self.my_team}!")
        except AdminError as e:
            self.rename_error = str(e)
        except Exception as e:
            self.rename_error = "An error occurred."

    def _resolve_identity(self, app, room: dict, code: str, spectate_param: str = "") -> None:
        """(Re)compute member identity from the (possibly late-hydrated) auth user.

        Called on load AND from the self-healing loop each tick. Within ONE room it
        only ever UPGRADES, so a reconnect that momentarily reads an empty
        ``auth_user`` can never demote a member back to the read-only spectator view
        (the "accidentally a spectator" bug, worst on mobile where LocalStorage
        hydration lags).

        That stickiness must NOT survive a change of room. The state object is
        per-session, so an admin of room A who opened room B kept ``is_admin`` — and
        saw B's admin controls. Identity is therefore reset whenever the room the
        session is looking at changes."""
        if code and code != self._identity_room:
            self._identity_room = code
            self.is_admin = False
            self.my_team = ""
            self.is_spectator = False
        user = app.auth_user
        if user:
            if is_room_admin(room, user) and not self.is_admin:
                self.is_admin = True
            team = next((p["name"] for p in room.get("participants", [])
                         if p.get("user") == user), "")
            if team and self.my_team != team:
                self.my_team = team
        # A resolved member/admin is never a spectator — and we don't re-blank them.
        if self.is_admin or self.my_team:
            if self.is_spectator:
                self.is_spectator = False
            return
        # Not (yet) a known member: honour a valid read-only spectator session.
        spec = app.grant_spectator_if_valid(code, room, spectate_param)
        if self.is_spectator != spec:
            self.is_spectator = spec

    @rx.event
    async def on_load_hub(self):
        app = await self.get_state(AppState)
        # Break as soon as the room code (URL param) is available — usually instantly.
        # We deliberately do NOT wait on app.is_hydrated: it is set only AFTER on_load
        # finishes, so a foreground handler can never observe it flip — the old wait
        # just burned ~5s on every page load (the "insane lag"). Any auth-derived field
        # that isn't ready yet is filled in by the self-healing loop moments later.
        code = ""
        for _ in range(60):
            code = (self.router._page.params.get("room", "") or "").upper()
            if code:
                break
            await asyncio.sleep(0.05)
        if not code:
            return  # genuinely no room in the URL — don't bounce
        # Give the persisted auth user a moment to hydrate before deciding
        # member-vs-spectator. On mobile / installed PWA this LocalStorage value can
        # arrive AFTER is_hydrated flips, which was silently demoting real members to
        # the read-only ("spectator") view. We wait briefly here, and hub_loop below
        # re-resolves identity every tick so a late arrival self-heals with no reload.
        for _ in range(20):  # ~1s grace; a genuine spectator never has auth_user
            if app.auth_user:
                break
            await asyncio.sleep(0.05)
        try:
            doc = await aload()
            room = doc.get("rooms", {}).get(code)
            if room is None:
                if app.auth_user:
                    return rx.redirect("/rooms")
                return
            self.room_code = code
            self.room_name = room.get("name", "")
            self.tournament = room.get("tournament_type", "")
            app.active_tournament = self.tournament   # drives per-room theming
            self._resolve_identity(app, room, code,
                                   self.router._page.params.get("spectate", "") or "")
            self.current_gameweek = str(room.get("current_gameweek", 0) or 0)
            self.gw1_locked = bool(room.get("gw1_locked"))
            self._refresh(room)
            if self._compute_dashboard(room):
                repo.save(doc)   # persist "seen" marker only when new wins appeared
            # Click-through from a team card: ?team=NAME preselects that squad.
            team_param = self.router._page.params.get("team", "")
            if team_param and team_param in self.all_team_names:
                self.view_team_sel = team_param
                self._compute_view(room)
        except Exception as exc:
            # Never leave the participant on a blank page; the self-healing loop retries.
            print(f"[on_load_hub] {exc}")
        # Keep the page's data alive across reconnects/restarts (see watching docstring).
        self.watching = True
        if not self.loop_running:
            return RoomState.hub_loop

    @rx.event(background=True)
    async def hub_loop(self):
        """Re-fetch the room every few seconds so the hub/squads view repopulates
        itself after a reconnect or a free-tier restart — and stays roughly live —
        instead of being stuck on whatever (possibly empty) state it loaded with."""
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
                    # (~2 ticks = ~20s at the 10s interval below) before quitting,
                    # so a live client surviving a transient gap is spared.
                    if client_connected(self):
                        self._liveness_misses = 0
                    else:
                        self._liveness_misses += 1
                        if self._liveness_misses >= 2:
                            self.watching = False
                            return
                    code = self.room_code
                    # Identity still unresolved (auth hydrating / spectator pending)?
                    # Then every tick must re-resolve until it settles.
                    unresolved = not (self.is_admin or self.my_team or self.is_spectator)
                try:
                    # READ-ONLY peek at the shared snapshot (no deep copy) — enough
                    # for the change checks; the copy + rebuild runs only on change.
                    room_ro = await asyncio.to_thread(repo.peek_room, code)
                    if room_ro is not None:
                        # Keep the gameweek timeline on schedule from here too (the
                        # hub is the most commonly open page): award bids at the
                        # deadline, lock+advance+freeze at +30m. Shares the bidding
                        # page's cooldown guard so only one client does the heavy work.
                        from datetime import datetime
                        from .bidding_state import _claim_expire_processing
                        from platform_core import bidding_ops as bo
                        now = datetime.now()
                        room = None   # deep copy, made only if this tick must render
                        if so.deadline_work_due(room_ro, now) and _claim_expire_processing(code):
                            doc = await aload()
                            full_room = doc.get("rooms", {}).get(code)
                            if full_room:
                                changed = bool(bo.process_expired(full_room, now))
                                changed = bool(so.process_room_deadline(full_room, now)) or changed
                                if changed:
                                    repo.save(doc)
                                room = full_room
                        # Timed deadline push alerts (1h/30m/at each milestone), driven
                        # from this loop so they fire from normal app activity — no
                        # external cron needed. Throttled + deduped inside dispatch.
                        try:
                            from platform_core import push
                            await asyncio.to_thread(
                                push.dispatch_due_alerts, code, bo.bidding_deadline(room_ro), now)
                        except Exception as exc:
                            print(f"[hub_loop] push dispatch: {exc}")
                        # Change gate: nothing on the hub is wall-clock-dependent, so
                        # while the doc version is unchanged (and identity settled) a
                        # tick emits nothing and copies nothing.
                        v = repo.doc_version()
                        if room is not None or v != self._last_seen_v or unresolved:
                            if room is None:
                                room = await asyncio.to_thread(repo.load_room, code)
                            if room is not None:
                                async with self:
                                    # Re-resolve identity: if auth_user hydrated late
                                    # (mobile/PWA), a member stuck in the read-only view
                                    # is promoted back to their team here without a
                                    # reload. get_state MUST be inside the lock in a
                                    # background task.
                                    app = await self.get_state(AppState)
                                    self._resolve_identity(app, room, code)
                                    self._refresh(room)
                                    try:
                                        self._compute_dashboard(room)   # display only, no save
                                    except Exception as exc:
                                        print(f"[hub_loop] dashboard: {exc}")
                                    # Pre-copy version: a save landing mid-render is
                                    # re-rendered next tick, never skipped.
                                    self._last_seen_v = v
                except Exception as exc:
                    print(f"[hub_loop] tick failed, continuing: {exc}")
                await asyncio.sleep(10)
        finally:
            async with self:
                self.loop_running = False

    @rx.event
    def stop_watching(self):
        self.watching = False

    def _compute_dashboard(self, room: dict) -> bool:
        """Populate the personal hub widgets. Returns True if the document was
        mutated (the 'wins seen' marker advanced) and should be saved."""
        from platform_core import market_ops as mo

        me = self.my_team
        # Open bids I'm currently leading.
        ob = room.get("open_bids", {})
        bids = [{"player": n, "amount": str(b.get("high_bid", 0))}
                for n, b in ob.items() if b.get("high_bidder") == me]
        bids.sort(key=lambda x: -int(x["amount"]))
        if self.my_bids != bids:
            self.my_bids = bids
        new_total = str(sum(int(b["amount"]) for b in bids))
        if self.my_bids_total != new_total:
            self.my_bids_total = new_total

        # Trades proposed to me (I receive give_players, I give get_players).
        new_trades = [
            {"id": t.get("id", ""),
             "text": (f"{t.get('from', '?')} → you receive [{', '.join(t.get('give_players') or []) or '—'}]"
                      f"{(' +'+str(t.get('give_cash', 0))+'M') if t.get('give_cash') else ''}, "
                      f"give [{', '.join(t.get('get_players') or []) or '—'}]"
                      f"{(' +'+str(t.get('get_cash', 0))+'M') if t.get('get_cash') else ''}")}
            for t in mo.incoming_trades(room, me)]
        if self.hub_trades != new_trades:
            self.hub_trades = new_trades

        # Current standings rank (shared, version-keyed compute — see module top).
        try:
            standings = _cached_cum_standings(self.room_code, room)
            names = [r["participant"] for r in standings]
            if me in names:
                i = names.index(me)
                new_rank, new_points = f"{i + 1} / {len(names)}", str(standings[i]["points"])
            else:
                new_rank, new_points = "—", "0"
        except Exception:
            new_rank, new_points = "—", "0"
        if self.my_rank != new_rank:
            self.my_rank = new_rank
        if self.my_points != new_points:
            self.my_points = new_points

        # Open-bidding wins since my last hub visit.
        my_buys = [t for t in room.get("transactions", [])
                   if t.get("type") == "market_buy" and t.get("participant") == me]
        me_p = next((p for p in room.get("participants", []) if p["name"] == me), None)
        seen = (me_p or {}).get("seen_buys", 0)
        new_wins = [{"player": t["player"], "amount": str(t.get("amount", 0))}
                    for t in my_buys[seen:]]
        if self.my_wins != new_wins:
            self.my_wins = new_wins
        if me_p is not None and len(my_buys) != seen:
            me_p["seen_buys"] = len(my_buys)
            return True
        return False

    def _refresh(self, room: dict):
        # Assignments below are equality-guarded: Reflex marks a var dirty on EVERY
        # assignment (no value diffing), so unguarded reassignment of these lists
        # re-sent the full hub payload to every client on every loop tick.
        by = {p["name"]: p for p in room.get("participants", [])}
        me = by.get(self.my_team, {})
        new_budget = me.get("budget", 0)
        if self.my_budget != new_budget:
            self.my_budget = new_budget
        new_elim = bool(me.get("is_eliminated"))
        if self.am_eliminated != new_elim:
            self.am_eliminated = new_elim
        new_ir = me.get("ir") or ""
        if self.my_ir != new_ir:
            self.my_ir = new_ir
        new_cap_on = so.captaincy_enabled(room)
        if self.captaincy_on != new_cap_on:
            self.captaincy_on = new_cap_on
        my_names = {e.get("name") for e in (me.get("squad") or []) if isinstance(e, dict)}
        new_cap = me.get("captain") or ""
        if new_cap not in my_names:
            new_cap = ""          # released/traded since picked: keeper rule applies
        if self.my_captain != new_cap:
            self.my_captain = new_cap
        if new_cap_on and self.my_team:
            # "used:3" is shown as-is ("Used in GW3"); the rest are keywords.
            st = {k: (f"Used in GW{v[5:]}" if v.startswith("used:") else v)
                  for k, v in so.chip_status(room, self.my_team).items()}
            if self.tc_status != st["triple_captain"]:
                self.tc_status = st["triple_captain"]
            if self.bb_status != st["bench_boost"]:
                self.bb_status = st["bench_boost"]
        
        from platform_core.season_ops import _is_football
        is_fb = _is_football(room)
        
        def get_pos_weight(role_str):
            r = (role_str or "").lower()
            if is_fb:
                if "keeper" in r or r == "gk": return 1
                if "def" in r or "back" in r: return 2
                if "mid" in r: return 3
                return 4
            else:
                if "keep" in r or "wk" in r: return 1
                if "bat" in r: return 2
                if "all" in r or "ar" in r: return 3
                if "bowl" in r: return 4
                return 5

        squad_data = me.get("squad") or []
        if isinstance(squad_data, dict):
            squad_data = list(squad_data.values())

        def safe_price(p):
            try:
                return float(p.get("buy_price", 0))
            except (ValueError, TypeError):
                return 0

        if self.squad_sort_by == "Position":
            sorted_squad = sorted(squad_data, key=lambda x: (get_pos_weight(x.get("role")), -safe_price(x)))
        elif self.squad_sort_by == "Country":
            # For football the "team" field IS the player's country; for cricket it's
            # the franchise. Group alphabetically, highest price first within a country.
            sorted_squad = sorted(squad_data, key=lambda x: ((x.get("team") or "").lower(), -safe_price(x)))
        else:
            sorted_squad = sorted(squad_data, key=lambda x: -safe_price(x))

        ko_set = set(room.get("knocked_out_countries", []) or [])
        new_my_squad = [
            {"name": e.get("name", "Unknown"), "role": e.get("role", ""), "team": e.get("team", ""),
             "price": str(e.get("buy_price", 0)),
             "ir": "yes" if e.get("name") == me.get("ir") else "no",
             "cap": "yes" if new_cap and e.get("name") == new_cap else "no",
             "ko": "yes" if e.get("team") in ko_set else "no",
             "loaned": "yes" if e.get("acquired_via") == "loan" else "no"}
            for e in sorted_squad
        ]
        if self.my_squad != new_my_squad:
            self.my_squad = new_my_squad
        p1_lbl, p2_lbl, p3_lbl, p4_lbl = ("GK", "DEF", "MID", "FWD") if is_fb else ("BAT", "BOWL", "AR", "WK")

        def _counts(sq):
            c = {"p1": 0, "p2": 0, "p3": 0, "p4": 0}
            for e in sq:
                r = (e.get("role") or "").lower()
                if is_fb:
                    if "keeper" in r or r == "gk": c["p1"] += 1
                    elif "def" in r or "back" in r: c["p2"] += 1
                    elif "mid" in r: c["p3"] += 1
                    else: c["p4"] += 1
                else:
                    if "keep" in r or "wk" in r: c["p4"] += 1
                    elif "all" in r or "ar" in r: c["p3"] += 1
                    elif "bowl" in r: c["p2"] += 1
                    else: c["p1"] += 1
            return c

        new_teams = []
        for p in room.get("participants", []):
            sq = p.get("squad") or []
            c = _counts(sq)
            new_teams.append({
                "name": p["name"], "budget": str(p.get("budget", 0)),
                "squad": str(len(sq)),
                "p1_lbl": p1_lbl, "p2_lbl": p2_lbl, "p3_lbl": p3_lbl, "p4_lbl": p4_lbl,
                "p1": str(c["p1"]), "p2": str(c["p2"]),
                "p3": str(c["p3"]), "p4": str(c["p4"]),
                "status": "out" if p.get("is_eliminated") else "in",
                "is_me": "yes" if p["name"] == self.my_team else "no"})
        if self.teams != new_teams:
            self.teams = new_teams
        # nearest upcoming deadline (the single bidding deadline)
        bd = room.get("bidding_deadline")
        new_deadline = bd[:16].replace("T", " ") if bd else ""
        if self.next_deadline != new_deadline:
            self.next_deadline = new_deadline

        # squads viewer
        new_names = [p["name"] for p in room.get("participants", [])]
        if self.all_team_names != new_names:
            self.all_team_names = new_names
        if not self.view_team_sel or self.view_team_sel not in new_names:
            self.view_team_sel = self.my_team or (new_names[0] if new_names else "")
        self._compute_view(room)
        new_locked_gws = sorted(room.get("gameweek_squads", {}).keys(), key=lambda g: (len(g), g))
        if self.locked_gws != new_locked_gws:
            self.locked_gws = new_locked_gws
        if not self.view_locked_gw and new_locked_gws:
            self.view_locked_gw = new_locked_gws[-1]
        self._compute_locked(room)

    def _compute_view(self, room: dict):
        by = {p["name"]: p for p in room.get("participants", [])}
        p = by.get(self.view_team_sel, {})
        new_budget = str(p.get("budget", 0))
        if self.view_budget != new_budget:
            self.view_budget = new_budget
        new_ir = p.get("ir") or ""
        if self.view_ir != new_ir:
            self.view_ir = new_ir
        
        from platform_core.season_ops import _is_football
        is_fb = _is_football(room)
        
        def get_pos_weight(role_str):
            r = (role_str or "").lower()
            if is_fb:
                if "keeper" in r or r == "gk": return 1
                if "def" in r or "back" in r: return 2
                if "mid" in r: return 3
                return 4
            else:
                if "keep" in r or "wk" in r: return 1
                if "bat" in r: return 2
                if "all" in r or "ar" in r: return 3
                if "bowl" in r: return 4
                return 5

        squad_data = p.get("squad") or []
        if isinstance(squad_data, dict):
            squad_data = list(squad_data.values())

        def safe_price_view(pl):
            try:
                return float(pl.get("buy_price", 0))
            except (ValueError, TypeError):
                return 0

        if self.squad_sort_by == "Position":
            sorted_squad = sorted(squad_data, key=lambda x: (get_pos_weight(x.get("role")), -safe_price_view(x)))
        elif self.squad_sort_by == "Country":
            sorted_squad = sorted(squad_data, key=lambda x: ((x.get("team") or "").lower(), -safe_price_view(x)))
        else:
            sorted_squad = sorted(squad_data, key=lambda x: -safe_price_view(x))

        ko_set = set(room.get("knocked_out_countries", []) or [])
        new_view_squad = [
            {"name": e.get("name", "Unknown"), "role": e.get("role", ""), "team": e.get("team", ""),
             "price": str(e.get("buy_price", 0)),
             "ir": "yes" if e.get("name") == p.get("ir") else "no",
             "ko": "yes" if e.get("team") in ko_set else "no",
             "loaned": "yes" if e.get("acquired_via") == "loan" else "no"}
            for e in sorted_squad
        ]
        if self.view_squad != new_view_squad:
            self.view_squad = new_view_squad

    def _compute_locked(self, room: dict):
        snap = room.get("gameweek_squads", {}).get(self.view_locked_gw, {})
        team = snap.get(self.view_team_sel) if isinstance(snap, dict) else None
        rows = []
        cap, chip = "", ""
        if isinstance(team, dict):
            from season_engine.chips import CHIP_LABELS
            from season_engine.standings import snapshot_has_captaincy
            ir = team.get("ir")
            cap = team.get("captain") or ""
            chip = CHIP_LABELS.get(team.get("chip") or "", "")
            for e in (team.get("squad") or []):
                rows.append({"name": e["name"], "role": e.get("role", ""),
                             "ir": "yes" if e["name"] == ir else "no",
                             "cap": "yes" if cap and e["name"] == cap else "no"})
            if snapshot_has_captaincy(team) and not cap:
                cap = "— (keeper rule)"
        if self.locked_rows != rows:
            self.locked_rows = rows
        if self.locked_captain != cap:
            self.locked_captain = cap
        if self.locked_chip != chip:
            self.locked_chip = chip

    @rx.event
    def select_view_team(self, name: str):
        self.view_team_sel = name
        code, doc, room = self._load()
        if room:
            self._compute_view(room)
            self._compute_locked(room)

    @rx.event
    def do_squads_search(self):
        from platform_core.textutil import fold
        code, doc, room = self._load()
        if not room: return
        query = fold(self.squads_search)
        results = []
        ko_set = set(room.get("knocked_out_countries", []) or [])
        if query:
            for p in room.get("participants", []):
                for e in (p.get("squad") or []):
                    if query in fold(e.get("name", "")):
                        results.append({
                            "name": e["name"],
                            "role": e.get("role", ""),
                            "team": p["name"],
                            "price": str(e.get("buy_price", 0)),
                            "ir": "yes" if e["name"] == p.get("ir") else "no",
                            "ko": "yes" if e.get("team") in ko_set else "no",
                            "loaned": "yes" if e.get("acquired_via") == "loan" else "no",
                        })
        self.squads_search_results = results

    @rx.event
    def select_locked_gw(self, gw: str):
        self.view_locked_gw = gw
        code, doc, room = self._load()
        if room:
            self._compute_locked(room)

    @rx.event
    def set_ir(self, player: str):
        self.msg = ""
        if self.is_spectator:
            return
        code, doc, room = self._load()
        if not room:
            return
        try:
            so.set_ir(room, self.my_team, player)
        except SeasonError as exc:
            self.msg = f"⚠️ {exc}"
            return
        repo.save(doc)
        self._refresh(room)
        self.msg = f"🩹 IR set to {player}."

    def _season_action(self, fn, ok_msg: str):
        self.msg = ""
        if self.is_spectator:
            return
        code, doc, room = self._load()
        if not room:
            return
        try:
            fn(room)
        except SeasonError as exc:
            self.msg = f"⚠️ {exc}"
            return
        repo.save(doc)
        self._refresh(room)
        self.msg = ok_msg

    @rx.event
    def set_captain(self, player: str):
        self._season_action(lambda r: so.set_captain(r, self.my_team, player),
                            f"©️ {player} is your captain for GW{self.current_gameweek}.")

    @rx.event
    def clear_captain(self):
        self._season_action(lambda r: so.set_captain(r, self.my_team, None),
                            "Captain cleared — your best keeper who plays will captain.")

    @rx.event
    def play_chip(self, chip: str):
        from season_engine.chips import CHIP_LABELS
        self._season_action(lambda r: so.set_chip(r, self.my_team, chip),
                            f"🃏 {CHIP_LABELS.get(chip, chip)} is on for GW{self.current_gameweek}. "
                            "You can cancel it until the deadline.")

    @rx.event
    def cancel_chip(self):
        self._season_action(lambda r: so.set_chip(r, self.my_team, None),
                            "Chip cancelled — it's still available to use later.")

    @rx.event
    def clear_ir(self):
        if self.is_spectator:
            return
        code, doc, room = self._load()
        if not room:
            return
        so.set_ir(room, self.my_team, None)
        repo.save(doc)
        self._refresh(room)
        self.msg = "IR cleared."

    @rx.event
    def hub_accept_trade(self, trade_id: str):
        from platform_core import market_ops as mo
        from season_engine.trading import TradeError
        self.msg = ""
        if self.is_spectator:
            return
        code, doc, room = self._load()
        if not room:
            return
        try:
            mo.accept_trade(room, trade_id)
        except TradeError as exc:
            self.msg = f"⚠️ {exc}"
            return
        repo.save(doc)
        self._refresh(room)
        self._compute_dashboard(room)
        self.msg = "✅ Trade accepted — sent to the admin for approval."

    @rx.event
    def hub_reject_trade(self, trade_id: str):
        from platform_core import market_ops as mo
        if self.is_spectator:
            return
        code, doc, room = self._load()
        if not room:
            return
        mo.reject_trade(room, trade_id)
        repo.save(doc)
        self._refresh(room)
        self._compute_dashboard(room)
        self.msg = "Trade rejected."

    @rx.event
    def set_confirm_release_player(self, player: str):
        self.confirm_release_player = player

    @rx.event
    def half_release(self, player: str):
        self.confirm_release_player = ""
        self.msg = ""
        if self.is_spectator:
            return
        code, doc, room = self._load()
        if not room:
            return
        try:
            refund = so.half_price_release(room, self.my_team, player)
        except SeasonError as exc:
            self.msg = f"⚠️ {exc}"
            return
        repo.save(doc)
        self._refresh(room)
        self.msg = f"🗑️ Released {player} for +{refund}M (half price)."
        from fantasy_auction import notify
        notify.released(room, self.my_team, player, code)
