"""WhoScored match points calculator — available to every logged-in participant."""

from __future__ import annotations

import asyncio

import reflex as rx

from scoring import whoscored_points

from .state import AppState


# Fields the UI may write through set_field. Without a whitelist, setattr with a
# client-supplied name lets anyone set ANY var on this state — including
# is_admin or auth_user — straight over the websocket.
_WS_WRITABLE_FIELDS = frozenset({"url"})


def _room_positions(code: str) -> dict | None:
    """The room's listed positions, so the calculator scores every player exactly as
    the points table does. ``None`` (no room / not football) lets the scorer pick the
    pool from the match link."""
    if not code:
        return None
    from platform_core import scoring_ops
    from .state import repo
    try:
        room = repo.load_room(code)
    except Exception:
        return None
    if not room or not scoring_ops.is_football_room(room):
        return None
    return scoring_ops.registered_positions(room)


class WhoScoredState(rx.State):
    url: str = ""
    running: bool = False
    error: str = ""
    results: list[dict[str, str]] = []
    count: int = 0
    room_code: str = ""

    @rx.event
    def set_field(self, name: str, value):
        if name not in _WS_WRITABLE_FIELDS:
            return
        setattr(self, name, value)

    @rx.event
    async def guard(self):
        app = await self.get_state(AppState)
        for _ in range(60):  # allow either a member or a hydrated spectator session
            if app.auth_user or app.is_hydrated:
                break
            await asyncio.sleep(0.05)
        if not app.auth_user and not app.spectating:
            return rx.redirect("/")
        self.room_code = (self.router._page.params.get("room", "") or "").upper()

    @rx.event(background=True)
    async def run(self):
        async with self:
            if self.running:
                return
            self.running = True
            self.error = ""
            self.results = []
            self.count = 0
            url = self.url.strip()
            code = self.room_code
        if not url:
            async with self:
                self.running = False
                self.error = "Paste a WhoScored match link first."
            return
        try:
            positions = await asyncio.to_thread(_room_positions, code)
            rows = await asyncio.to_thread(whoscored_points, url, positions)
            err = None
        except Exception as exc:  # network / parse / bot-block
            rows, err = None, str(exc)
        async with self:
            self.running = False
            if rows is None:
                self.error = f"Couldn't read that match (WhoScored may be blocking): {err}"
            elif not rows:
                self.error = "No player data found at that link."
            else:
                self.results = [
                    {"player": r["player"], "team": r["team"], "pos": r["pos"],
                     "score": str(r["score"]), "minutes": str(r["minutes"])}
                    for r in rows
                ]
                self.count = len(rows)
