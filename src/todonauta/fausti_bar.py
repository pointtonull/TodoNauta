"""FaustiMode's status bar component: it shows the window's `user.faustiMode` and a click cycles it (ADR-046).

The watcher (`todonauta.fausti_watch`) registers it on each connection it holds, so it lives while the watcher runs. A
status bar shows it once the component is in the profile's layout: Settings > Profiles > Session > Configure Status
Bar lists it as "FaustiMode" while it is registered, or a script writes `layout_entry()` into the layout. With the
watcher stopped, iTerm2 draws a 🐞 in its place.

- **What it shows:** the mode of the window that holds the bar, as `mode_of` reads it (unset or unknown is `off`),
  through the reference `tab.window.user.faustiMode?`. iTerm2 runs the function again when that variable changes, so
  `tn fausti manual` shows at once; it is not polled.
- **Its colour is the mode:** dark red off, yellow manual, green auto (`COLORS`). A script cannot colour its item (iTerm2
  3.7.9), so the colour is the item's knobs in the layout: the profile's own layout holds off's, and `Painter`, run by
  the watcher, gives each pane of a flagged window a layout of its own in that mode's colours (a session-local
  profile change; the bar follows the window's active pane).
- **A click** sets the next mode, off, manual, auto, off again, on the window of the session whose bar was clicked.

Stdlib only at import: the `iterm2` package loads when the component is registered or its layout entry is built.
"""

from __future__ import annotations

import base64
import copy
import json
from typing import NamedTuple

from todonauta import fausti

# The component's id: iTerm2 keeps it in every layout that holds the component and builds the click's RPC name from
# it (`__todonauta_faustimode__on_click`), so renaming it leaves a 🐞 in those layouts.
IDENTIFIER = "todonauta.faustimode"
# The variable, as the session that owns the bar reaches it (a window variable is not `window.` from a session), and
# with `?`: a window nobody flagged has no such variable, and iTerm2 draws a 🐞 for an unset one without it.
REFERENCE = f"tab.window.{fausti.VARIABLE}?"
FUNCTION = "faustimode_status_bar"  # the RPC's name; the saved layout entry holds it
SHORT = "FaustiMode"
DETAILED = f"The window's FaustiMode ({fausti.VARIABLE}, set by tn fausti): off, manual or auto. A click sets the next."
EXEMPLAR = "FaustiMode manual"
# A script component's class in a layout, and the key of its saved registration (a base64 string; iTerm2 reads the
# older "registration request", raw data, first).
LAYOUT_CLASS = "iTermStatusBarRPCProvidedTextComponent"
REGISTRATION_KEY = "registration request v2"
LAYOUT_KEY = "Status Bar Layout"  # the profile key that holds a status bar's layout
TEXT_KNOB, BACKGROUND_KNOB = "shared text color", "shared background color"


def _color(red, green, blue) -> dict:
    """A colour as iTerm2 stores it in a profile, here the value of an item's colour knob."""
    return {"Red Component": red, "Green Component": green, "Blue Component": blue,
            "Alpha Component": 1.0, "Color Space": "sRGB"}


WHITE, BLACK = _color(1.0, 1.0, 1.0), _color(0.0, 0.0, 0.0)
# The item's colours in each mode, as its knobs (the user's pick, 2026-12-07, in place of an emoji for each mode): a
# dark red off, so it is not the tab counter's brighter "very high" red beside it; yellow manual, with black text; green
# auto. A profile's layout holds off's (the iTerm2 project's `iterm_tab_count` keeps a copy, compared by its tests).
COLORS = {
    "off": {TEXT_KNOB: WHITE, BACKGROUND_KNOB: _color(0.50, 0.05, 0.05)},
    "manual": {TEXT_KNOB: BLACK, BACKGROUND_KNOB: _color(1.00, 0.86, 0.15)},
    "auto": {TEXT_KNOB: WHITE, BACKGROUND_KNOB: _color(0.08, 0.50, 0.18)},
}


def next_mode(value) -> str:
    """The mode a click sets: the one after `value` in MODES, read through `mode_of` (unset or unknown is off)."""
    return fausti.MODES[(fausti.MODES.index(fausti.mode_of(value)) + 1) % len(fausti.MODES)]


def label(value) -> list[str]:
    """What the bar shows for a window whose variable holds `value`, longest first: iTerm2 draws the longest that fits."""
    mode = fausti.mode_of(value)
    return [f"FaustiMode {mode}", mode]


def component():
    """The iterm2 StatusBarComponent: no knobs, redrawn when the variable changes (no update cadence)."""
    import iterm2

    return iterm2.StatusBarComponent(short_description=SHORT, detailed_description=DETAILED, knobs=[],
                                     exemplar=EXEMPLAR, update_cadence=None, identifier=IDENTIFIER)


def registration_request():
    """The RPCRegistrationRequest that `async_register` has the library send, built offline, as iTerm2 saves it in a
    layout entry (the library's async_subscribe_to_server_originated_rpc_notification, with no timeout)."""
    from iterm2 import api_pb2
    from iterm2.notifications import RPC_ROLE_STATUS_BAR_COMPONENT

    request = api_pb2.RPCRegistrationRequest()
    request.name = FUNCTION
    for name in ("knobs", "mode"):
        request.arguments.add().name = name
    request.role = RPC_ROLE_STATUS_BAR_COMPONENT
    default = request.defaults.add()
    default.name, default.path = "mode", REFERENCE
    component().set_fields_in_proto(request.status_bar_component_attributes)
    return request


def layout_entry(knobs=None) -> dict:
    """The component as an item of a profile's "Status Bar Layout" `components`, with these knob values (iTerm2's own
    knobs, such as "shared text color" or "base: priority", go here too). iTerm2 uses the running registration when
    there is one; the saved one only describes it until the watcher registers."""
    data = registration_request().SerializeToString()
    return {"class": LAYOUT_CLASS, "configuration": {"knobs": dict(knobs or {}),
                                                      REGISTRATION_KEY: base64.b64encode(data).decode("ascii")}}


async def async_cycle(app, session_id: str, log=print) -> str | None:
    """Set the next mode on the window that holds `session_id` and return it; None, logged, when there is none."""
    session = app.get_session_by_id(session_id)
    window = app.get_window_and_tab_for_session(session)[0] if session is not None else None
    if window is None:
        log(f"status bar click: no window holds the pane {session_id}")
        return None
    before = await window.async_get_variable(fausti.VARIABLE)
    mode = next_mode(before)
    await window.async_set_variable(fausti.VARIABLE, mode)
    log(f"{window.window_id}: status bar click: {fausti.mode_of(before)} to {mode}")
    return mode


async def async_register(connection, app, log=print) -> None:
    """Register the component on `connection`; a click acts on `app`, the watcher's App for that connection.

    The registration ends with the connection, so a watcher registers again on each one it opens."""
    import iterm2

    bar = component()

    async def faustimode_status_bar(knobs, mode=iterm2.Reference(REFERENCE)):
        return label(mode)

    async def on_click(session_id):
        try:
            await async_cycle(app, session_id, log)
        except Exception as error:  # iTerm2 only notes a failed click in its script history: say it here
            log(f"status bar click on {session_id} failed: {type(error).__name__}: {error}")

    await bar.async_register(connection, iterm2.StatusBarRPC(faustimode_status_bar), onclick=on_click)


# ---- the item's colour: a layout of its own for each pane of a flagged window ---------------------------------------


def same(a, b) -> bool:
    """Equal, with numbers compared to 1e-6: iTerm2 may hand back a colour component as a slightly different float."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(same(a[key], b[key]) for key in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
        return abs(a - b) < 1e-6
    return a == b


def is_item(item) -> bool:
    """Whether a layout item is this component: a script component whose saved registration holds IDENTIFIER. The
    class alone is not enough, the tab counter is a script component too."""
    if not isinstance(item, dict) or item.get("class") != LAYOUT_CLASS:
        return False
    saved = (item.get("configuration") or {}).get(REGISTRATION_KEY)
    try:
        return isinstance(saved, str) and IDENTIFIER.encode() in base64.b64decode(saved, validate=True)
    except ValueError:
        return False


def _items(layout) -> list[dict]:
    components = layout.get("components") if isinstance(layout, dict) else None
    return [item for item in components or [] if is_item(item)]


def painted(layout, mode: str):
    """A copy of `layout` (a "Status Bar Layout") whose item has `mode`'s colours; off is the layout as it is, so that
    a pane goes back to whatever its profile holds."""
    layout = copy.deepcopy(layout)
    if mode != fausti.DEFAULT:
        for item in _items(layout):
            item.setdefault("configuration", {}).setdefault("knobs", {}).update(copy.deepcopy(COLORS[mode]))
    return layout


def shown(layout) -> str:
    """The flagged mode whose colours the item has in `layout`, else off (off's own colours, no item, other colours)."""
    for item in _items(layout):
        background = ((item.get("configuration") or {}).get("knobs") or {}).get(BACKGROUND_KNOB)
        for mode, knobs in COLORS.items():
            if mode != fausti.DEFAULT and same(background, knobs[BACKGROUND_KNOB]):
                return mode
    return fausti.DEFAULT


class Pane(NamedTuple):
    """What a painter knows of a pane: its profile's guid (the shared profile's, not a session's copy), the mode whose
    colours its item has, and the shared layout it was painted from, as JSON (None: not painted by this painter)."""

    guid: str | None
    mode: str
    source: str | None = None


class Painter:
    """Keeps the item of every pane in its window's mode's colours (`async_paint`, once a pass).

    A pane of a flagged window gets its profile's layout with the item in that mode's colours, as a layout of its own
    (a session-local change): iTerm2 draws one bar a window, from the active pane, so every pane is written. When the
    window goes off, or the pane moves to an off window, the profile's layout is written back, which ends the
    session's own value (iTerm2 drops a local value equal to the profile's). A pane is read once, the first pass that
    sees it, so a pane left painted by an earlier watcher is found; after that only the profiles' layouts are read,
    one call a pass while a pane is painted, and a changed one (the counter's memory colour, a rewrite of the
    profiles' layouts by another script) is painted again. `read_pane(session id)` answers (guid, the pane's layout),
    `read_shared(guids)` {guid: the profile's layout}, `write(session id, layout)` sets the pane's own;
    `rpc_painter` makes them iTerm2 calls."""

    def __init__(self, read_pane, read_shared, write, log=print):
        self.read_pane, self.read_shared, self.write, self.log = read_pane, read_shared, write, log
        self.panes: dict[str, Pane] = {}
        self.errors: set[str] = set()  # the last pass's, so a failure that repeats each pass is logged once

    async def async_paint(self, windows) -> None:
        """`windows`: [(window, mode)] for every window the watcher looks at, off ones included."""
        wanted = {session.session_id: (window.window_id, mode)
                  for window, mode in windows for tab in window.tabs for session in tab.all_sessions}  # the minimized too
        self.panes = {sid: pane for sid, pane in self.panes.items() if sid in wanted}
        errors = []
        for sid in wanted:
            if sid not in self.panes:
                try:
                    guid, layout = await self.read_pane(sid)
                except Exception as error:  # a pane closed since the look: gone next pass
                    errors.append(f"status bar colour: reading pane {sid} failed: {type(error).__name__}: {error}")
                    continue
                self.panes[sid] = Pane(guid, shown(layout))
        due = {sid: mode for sid, (_, mode) in wanted.items()
               if sid in self.panes and (mode != fausti.DEFAULT or self.panes[sid].mode != fausti.DEFAULT)}
        if due:
            try:
                shared = await self.read_shared({self.panes[sid].guid for sid in due} - {None})
            except Exception as error:
                shared = {}
                errors.append(f"status bar colour: reading the profiles failed: {type(error).__name__}: {error}")
            written: dict[tuple[str, str], int] = {}
            for sid, mode in due.items():
                pane = self.panes[sid]
                if pane.guid not in shared:
                    continue
                source = json.dumps(shared[pane.guid], sort_keys=True)
                if pane.mode == mode and (mode == fausti.DEFAULT or pane.source == source):
                    continue
                layout = painted(shared[pane.guid], mode)
                if pane.mode == fausti.DEFAULT and same(layout, shared[pane.guid]):
                    continue  # no item to paint: looked at again each pass, in case the profile gets one
                try:
                    await self.write(sid, layout)
                except Exception as error:
                    errors.append(f"status bar colour: writing pane {sid} failed: {type(error).__name__}: {error}")
                    continue
                key = (wanted[sid][0], mode)
                written[key] = written.get(key, 0) + 1
                self.panes[sid] = Pane(pane.guid, mode, source)
            for (window_id, mode), count in written.items():
                self.log(f"{window_id}: status bar in {mode}'s colours on {count} pane{'s' * (count != 1)}")
        for text in errors:
            if text not in self.errors:
                self.log(text)
        self.errors = set(errors)


def rpc_painter(connection, log=print) -> Painter:
    """A Painter that reads and writes through iTerm2's profile RPCs on `connection` (iterm2 loads at the first call)."""

    async def read_pane(session_id):
        from iterm2 import api_pb2, rpc

        answer = (await rpc.async_get_profile(connection, session_id,
                                              ["Guid", "Original Guid", LAYOUT_KEY])).get_profile_property_response
        if answer.status != api_pb2.GetProfilePropertyResponse.Status.Value("OK"):
            raise RuntimeError(api_pb2.GetProfilePropertyResponse.Status.Name(answer.status))
        values = {p.key: json.loads(p.json_value) for p in answer.properties if p.json_value}
        return values.get("Original Guid") or values.get("Guid"), values.get(LAYOUT_KEY)

    async def read_shared(guids):
        import iterm2

        profiles = await iterm2.PartialProfile.async_query(connection, guids=sorted(guids),
                                                           properties=["Guid", LAYOUT_KEY])
        return {profile.guid: profile.all_properties.get(LAYOUT_KEY) for profile in profiles}

    async def write(session_id, layout):
        from iterm2 import api_pb2, rpc

        status = (await rpc.async_set_profile_property(connection, session_id, LAYOUT_KEY, layout)
                  ).set_profile_property_response.status
        if status != api_pb2.SetProfilePropertyResponse.Status.Value("OK"):
            raise RuntimeError(api_pb2.SetProfilePropertyResponse.Status.Name(status))

    return Painter(read_pane, read_shared, write, log)
