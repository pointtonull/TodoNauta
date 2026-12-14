"""FaustiMode's status bar component (`todonauta.fausti_bar`, ADR-046): the text and the cycle are pure functions,
a click runs on fakes, and the registration runs through the real iterm2 library down to the message it would send."""

import asyncio
import base64
import json
import subprocess
import sys

import pytest

from todonauta import fausti, fausti_bar
from todonauta.fausti_bar import async_cycle, label, next_mode

# ---- what a click sets and what the bar shows -------------------------------------------------------------------


@pytest.mark.parametrize(("value", "after"), [("off", "manual"), ("manual", "auto"), ("auto", "off")])
def test_a_click_sets_the_next_mode_and_auto_goes_back_to_off(value, after):
    assert next_mode(value) == after


@pytest.mark.parametrize("value", [None, "", "on", "Semi", 1])
def test_a_window_nobody_flagged_reads_off_so_a_click_sets_manual(value):
    assert next_mode(value) == "manual"


def test_a_window_still_flagged_with_the_old_name_shows_manual_and_a_click_sets_auto():
    assert label("semi") == ["FaustiMode manual", "manual"]
    assert next_mode("semi") == "auto"


def test_three_clicks_come_back_to_the_mode_they_started_from():
    mode = "off"
    for _ in fausti.MODES:
        mode = next_mode(mode)
    assert mode == "off"


@pytest.mark.parametrize(("value", "mode"), [("manual", "manual"), ("auto", "auto"), (None, "off"), ("on", "off")])
def test_the_bar_shows_the_mode_as_mode_of_reads_it_longest_text_first(value, mode):
    texts = label(value)
    assert texts == sorted(texts, key=len, reverse=True)
    assert texts == [f"FaustiMode {mode}", mode]


def test_the_text_carries_no_mark_the_colour_is_the_mode():
    assert label("manual") == ["FaustiMode manual", "manual"]
    assert fausti_bar.EXEMPLAR == "FaustiMode manual"


# ---- the colours: what a mode paints and how the item is found ------------------------------------------------------


def luminance(color):
    """WCAG relative luminance of an iTerm2 colour dictionary."""
    def channel(value):
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4
    red, green, blue = (channel(color[f"{c} Component"]) for c in ("Red", "Green", "Blue"))
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def test_every_mode_has_a_background_of_its_own_red_yellow_green_and_text_that_reads_on_it():
    assert set(fausti_bar.COLORS) == set(fausti.MODES)
    backgrounds = {mode: knobs[fausti_bar.BACKGROUND_KNOB] for mode, knobs in fausti_bar.COLORS.items()}
    off, manual, auto =(tuple(backgrounds[m][f"{c} Component"] for c in ("Red", "Green", "Blue"))
                       for m in ("off", "manual", "auto"))
    assert off[0] > 3 * max(off[1:]) and max(off) <= 0.6, "a dark red"
    assert min(manual[:2]) > 0.8 > 0.3 > manual[2], "yellow"
    assert auto[1] > 2 * max(auto[0], auto[2]), "green"
    for mode, knobs in fausti_bar.COLORS.items():
        dark, light = sorted((luminance(knobs[fausti_bar.TEXT_KNOB]), luminance(knobs[fausti_bar.BACKGROUND_KNOB])))
        assert (light + 0.05) / (dark + 0.05) >= 4.5, f"{mode}: contrast (WCAG AA)"


def counter_item():
    """The tab counter as the iTerm2 project's layout holds it: a script component too, with its own registration."""
    return {"class": fausti_bar.LAYOUT_CLASS,
            "configuration": {"knobs": {"shared background color": fausti_bar._color(0.1, 0.36, 0.8)},
                              fausti_bar.REGISTRATION_KEY: base64.b64encode(b"com.example.tab-counter").decode()}}


@pytest.fixture
def layout(monkeypatch):
    """A profile's layout as the iTerm2 project writes it: a text item, the FaustiMode item in off's colours, the counter."""
    monkeypatch.setattr(fausti_bar, "registration_request", lambda: FakeRequest(b"..todonauta.faustimode.."))
    item = fausti_bar.layout_entry({"base: priority": 5, **fausti_bar.COLORS["off"]})
    return {"components": [{"class": "iTermStatusBarSwiftyStringComponent", "configuration": {"knobs": {}}},
                           item, counter_item()],
            "advanced configuration": {"font": "Menlo-Bold 14"}}


class FakeRequest:
    def __init__(self, data):
        self.data = data

    def SerializeToString(self):
        return self.data


def test_the_item_is_found_by_its_identifier_not_its_class(layout):
    found = [fausti_bar.is_item(item) for item in layout["components"]]
    assert found == [False, True, False], "the counter is a script component too"
    assert not fausti_bar.is_item({"class": fausti_bar.LAYOUT_CLASS, "configuration": {"registration request v2": "%%"}})
    assert not fausti_bar.is_item(None)


@pytest.mark.parametrize("mode", ["manual", "auto"])
def test_a_flagged_mode_paints_the_items_two_colours_and_nothing_else(layout, mode):
    before = json.loads(json.dumps(layout))
    after = fausti_bar.painted(layout, mode)
    assert layout == before, "the layout handed in is not changed"
    assert after["components"][1]["configuration"]["knobs"] == {"base: priority": 5, **fausti_bar.COLORS[mode]}
    after["components"][1] = layout["components"][1]
    assert after == layout


def test_off_is_the_profiles_layout_as_it_is_whatever_its_colours(layout):
    layout["components"][1]["configuration"]["knobs"] = {"shared text color": fausti_bar.WHITE}
    assert fausti_bar.painted(layout, "off") == layout


def test_a_layout_without_the_item_is_painted_as_it_is():
    layout = {"components": [counter_item()]}
    assert fausti_bar.painted(layout, "manual") == layout


def test_what_a_layout_shows_is_read_with_the_float_noise_iterm2_hands_back(layout):
    assert fausti_bar.shown(layout) == "off"
    noisy = fausti_bar.painted(layout, "auto")
    noisy["components"][1]["configuration"]["knobs"]["shared background color"]["Green Component"] += 1e-9
    assert fausti_bar.shown(noisy) == "auto"
    assert fausti_bar.shown({"components": [counter_item()]}) == "off"
    assert fausti_bar.shown(None) == "off"


# ---- the painter, on fakes of the profile calls ---------------------------------------------------------------------


class Pane:
    def __init__(self, session_id):
        self.session_id = session_id


class Tab:
    def __init__(self, *session_ids):
        self.sessions = [Pane(sid) for sid in session_ids]
        self.minimized_sessions = []  # what iTerm2 hides from `sessions` while another pane is maximized

    @property
    def all_sessions(self):
        return self.sessions + self.minimized_sessions

    def maximize(self, session_id):
        """iTerm2's "Maximize Active Pane": only that pane is listed in `sessions`, the others are minimized."""
        panes = self.all_sessions
        self.minimized_sessions = [p for p in panes if p.session_id != session_id]
        self.sessions = [p for p in panes if p.session_id == session_id]


class Win:
    def __init__(self, window_id, *tabs):
        self.window_id, self.tabs = window_id, list(tabs)


class Profiles:
    """iTerm2's profiles as the painter reaches them: each pane's guid and own layout, each profile's layout."""

    def __init__(self, shared, guids):
        self.shared = shared  # guid: layout
        self.guids = guids  # session id: guid
        self.own: dict = {}  # session id: a layout of its own
        self.reads, self.shared_reads, self.writes = [], 0, []
        self.fail_write = None

    async def read_pane(self, sid):
        self.reads.append(sid)
        return self.guids[sid], self.own.get(sid, self.shared[self.guids[sid]])

    async def read_shared(self, guids):
        self.shared_reads += 1
        return {guid: json.loads(json.dumps(self.shared[guid])) for guid in guids if guid in self.shared}

    async def write(self, sid, layout):
        if self.fail_write:
            raise self.fail_write
        self.writes.append(sid)
        if layout == self.shared[self.guids[sid]]:
            self.own.pop(sid, None)  # iTerm2 drops a local value equal to the profile's
        else:
            self.own[sid] = layout

    def mode(self, sid):
        return fausti_bar.shown(self.own.get(sid, self.shared[self.guids[sid]]))


@pytest.fixture
def scene(layout):
    """Two windows: w1 (tabs a, and b split in b1 b2) and w2 (tab c), all on one profile, and a painter on them."""
    profiles = Profiles({"G": layout}, {"a": "G", "b1": "G", "b2": "G", "c": "G"})
    w1, w2 = Win("w1", Tab("a"), Tab("b1", "b2")), Win("w2", Tab("c"))
    logged = []
    painter = fausti_bar.Painter(profiles.read_pane, profiles.read_shared, profiles.write, logged.append)
    return profiles, painter, w1, w2, logged


def paint(painter, *windows):
    asyncio.run(painter.async_paint(list(windows)))


def test_every_pane_of_a_flagged_window_is_painted_and_no_other(scene):
    profiles, painter, w1, w2, logged = scene
    paint(painter, (w1, "manual"), (w2, "off"))
    assert sorted(profiles.writes) == ["a", "b1", "b2"]
    assert [profiles.mode(sid) for sid in ("a", "b1", "b2", "c")] == ["manual", "manual", "manual", "off"]
    assert logged == ["w1: status bar in manual's colours on 3 panes"]


def test_nothing_is_read_or_written_again_while_nothing_changes(scene):
    profiles, painter, w1, w2, logged = scene
    paint(painter, (w1, "manual"), (w2, "off"))
    reads, writes = list(profiles.reads), list(profiles.writes)
    paint(painter, (w1, "manual"), (w2, "off"))
    assert (profiles.reads, profiles.writes) == (reads, writes)
    assert sorted(reads) == ["a", "b1", "b2", "c"], "each pane is read once"
    assert len(logged) == 1


def test_with_every_window_off_and_nothing_painted_the_profiles_are_not_read(scene):
    profiles, painter, w1, w2, _ = scene
    paint(painter, (w1, "off"), (w2, "off"))
    paint(painter, (w1, "off"), (w2, "off"))
    assert profiles.shared_reads == 0 and profiles.writes == []


def test_a_window_turned_off_gets_its_profiles_layout_back(scene):
    profiles, painter, w1, w2, logged = scene
    paint(painter, (w1, "auto"), (w2, "off"))
    paint(painter, (w1, "off"), (w2, "off"))
    assert profiles.own == {}
    assert logged[-1] == "w1: status bar in off's colours on 3 panes"


def test_a_change_of_mode_paints_the_new_colours(scene):
    profiles, painter, w1, w2, _ = scene
    paint(painter, (w1, "manual"), (w2, "off"))
    paint(painter, (w1, "auto"), (w2, "off"))
    assert [profiles.mode(sid) for sid in ("a", "b1", "b2")] == ["auto"] * 3


def test_a_new_pane_of_a_flagged_window_is_painted(scene):
    profiles, painter, w1, w2, _ = scene
    paint(painter, (w1, "manual"), (w2, "off"))
    w1.tabs.append(Tab("d"))
    profiles.guids["d"] = "G"
    paint(painter, (w1, "manual"), (w2, "off"))
    assert profiles.writes[-1:] == ["d"] and profiles.mode("d") == "manual"


def test_a_tab_dragged_to_an_off_window_goes_back_and_one_dragged_in_is_painted(scene):
    profiles, painter, w1, w2, _ = scene
    paint(painter, (w1, "manual"), (w2, "off"))
    w2.tabs.append(w1.tabs.pop(0))  # a: w1 to w2
    paint(painter, (w1, "manual"), (w2, "off"))
    assert profiles.mode("a") == "off" and "a" not in profiles.own
    w1.tabs.append(w2.tabs.pop(0))  # c: w2 to w1
    paint(painter, (w1, "manual"), (w2, "off"))
    assert profiles.mode("c") == "manual"


def test_a_changed_profile_layout_is_painted_again(scene):
    profiles, painter, w1, w2, logged = scene
    paint(painter, (w1, "manual"), (w2, "off"))
    counter = profiles.shared["G"]["components"][2]["configuration"]["knobs"]
    counter["shared background color"] = fausti_bar._color(0.8, 0.1, 0.1)  # the memory colour changed
    paint(painter, (w1, "manual"), (w2, "off"))
    for sid in ("a", "b1", "b2"):
        assert profiles.own[sid]["components"][2]["configuration"]["knobs"] == counter
        assert profiles.mode(sid) == "manual"
    assert "c" not in profiles.own, "an off pane follows its profile by itself"


def test_a_pane_left_painted_by_an_earlier_watcher_is_found_and_put_back(scene, layout):
    profiles, painter, w1, w2, logged = scene
    profiles.own["c"] = fausti_bar.painted(layout, "auto")
    profiles.own["a"] = fausti_bar.painted(layout, "manual")
    paint(painter, (w1, "manual"), (w2, "off"))
    assert profiles.mode("c") == "off" and "c" not in profiles.own
    assert profiles.mode("a") == "manual"
    assert "w2: status bar in off's colours on 1 pane" in logged


def test_a_profile_without_the_item_is_never_written(scene):
    profiles, painter, w1, w2, _ = scene
    profiles.shared["G"] = {"components": [counter_item()]}
    paint(painter, (w1, "manual"), (w2, "off"))
    paint(painter, (w1, "off"), (w2, "off"))
    assert profiles.writes == []


def test_a_failed_write_is_logged_once_while_it_repeats_and_done_on_a_later_pass(scene):
    profiles, painter, w1, w2, logged = scene
    w1.tabs = w1.tabs[:1]
    profiles.fail_write = RuntimeError("SESSION_NOT_FOUND")
    paint(painter, (w1, "manual"), (w2, "off"))
    paint(painter, (w1, "manual"), (w2, "off"))
    assert logged == ["status bar colour: writing pane a failed: RuntimeError: SESSION_NOT_FOUND"]
    profiles.fail_write = None
    paint(painter, (w1, "manual"), (w2, "off"))
    assert profiles.mode("a") == "manual"


def test_a_pane_that_cannot_be_read_is_skipped_and_the_rest_painted(scene):
    profiles, painter, w1, w2, logged = scene
    del profiles.guids["b2"]
    paint(painter, (w1, "manual"), (w2, "off"))
    assert sorted(profiles.writes) == ["a", "b1"]
    assert logged == ["w1: status bar in manual's colours on 2 panes",
                      "status bar colour: reading pane b2 failed: KeyError: 'b2'"]


def test_closed_panes_are_forgotten(scene):
    _, painter, w1, w2, _ = scene
    paint(painter, (w1, "manual"), (w2, "off"))
    w1.tabs = w1.tabs[:1]
    paint(painter, (w1, "manual"))
    assert set(painter.panes) == {"a"}


def test_a_pane_minimized_by_a_maximized_one_is_kept_and_not_painted_again(scene):
    """iTerm2 leaves a minimized pane out of `tab.sessions` (docs/fausti-tab-after-answer.md): it was forgotten and
    read and painted again when the maximized pane closed."""
    profiles, painter, w1, w2, _ = scene
    paint(painter, (w1, "auto"), (w2, "off"))
    reads, writes = list(profiles.reads), list(profiles.writes)
    w1.tabs[1].maximize("b2")  # b1 is minimized
    paint(painter, (w1, "auto"), (w2, "off"))
    assert set(painter.panes) == {"a", "b1", "b2", "c"}
    w1.tabs[1].sessions, w1.tabs[1].minimized_sessions = w1.tabs[1].all_sessions, []  # restored
    paint(painter, (w1, "auto"), (w2, "off"))
    assert (profiles.reads, profiles.writes) == (reads, writes)


# ---- a click, on fakes of the iTerm2 objects --------------------------------------------------------------------


class FakeWindow:
    def __init__(self, window_id, mode=None):
        self.window_id = window_id
        self.variables = {} if mode is None else {fausti.VARIABLE: mode}
        self.sets = []

    async def async_get_variable(self, name):
        return self.variables.get(name)

    async def async_set_variable(self, name, value):
        self.sets.append((name, value))
        self.variables[name] = value


class FakeApp:
    """{session id: window}; `get_window_and_tab_for_session` answers (window, tab) as the library does."""

    def __init__(self, panes):
        self.panes = panes

    def get_session_by_id(self, session_id):
        return session_id if session_id in self.panes else None

    def get_window_and_tab_for_session(self, session):
        return self.panes.get(session), None


def click(app, session_id):
    logged = []
    return asyncio.run(async_cycle(app, session_id, logged.append)), logged


def test_a_click_cycles_the_window_that_holds_the_clicked_pane_and_no_other():
    mine, other = FakeWindow("w1", "manual"), FakeWindow("w2", "manual")
    app = FakeApp({"p1": mine, "p2": mine, "p3": other})
    assert click(app, "p2") == ("auto", ["w1: status bar click: manual to auto"])
    assert mine.sets == [(fausti.VARIABLE, "auto")] and other.sets == []


def test_a_click_on_a_window_nobody_flagged_writes_manual():
    window = FakeWindow("w1")
    assert click(FakeApp({"p1": window}), "p1") == ("manual", ["w1: status bar click: off to manual"])
    assert window.variables == {fausti.VARIABLE: "manual"}


def test_a_click_from_a_pane_the_app_does_not_know_sets_nothing_and_says_so():
    window = FakeWindow("w1", "manual")
    assert click(FakeApp({"p1": window}), "gone") == (None, ["status bar click: no window holds the pane gone"])
    assert window.sets == []


def test_a_pane_in_no_window_sets_nothing():
    app = FakeApp({"p1": None})
    assert click(app, "p1") == (None, ["status bar click: no window holds the pane p1"])


# ---- the registration, through the real library -----------------------------------------------------------------


def patch_rpc_call(monkeypatch, name, replacement, *callers):
    """Replace the `iterm2.rpc` function `name`, where the library looks it up, which depends on its version: from 2.29
    a caller module imports the name (`from .rpc import async_send_rpc_result`), so its own copy is the one called;
    before 2.29 it calls `iterm2.rpc.<name>` and the module has no such name. Patch `rpc` always and each of
    `callers` that holds the name."""
    import iterm2.rpc

    monkeypatch.setattr(iterm2.rpc, name, replacement)
    for module in callers:
        if hasattr(module, name):
            monkeypatch.setattr(module, name, replacement)


class Captured:
    """What the library would send iTerm2: each subscription's registration request and callback; and each RPC
    result it would send back."""

    def __init__(self, monkeypatch):
        import iterm2.notifications
        import iterm2.registration

        self.requests, self.callbacks, self.results = [], [], []

        async def subscribe(connection, subscribe, notification_type, callback, rpc_registration_request=None, **_):
            self.requests.append(rpc_registration_request)
            self.callbacks.append(callback)

        async def send_result(connection, request_id, is_exception, value):
            self.results.append((request_id, is_exception, value))

        monkeypatch.setattr(iterm2.notifications, "_async_subscribe", subscribe)
        patch_rpc_call(monkeypatch, "async_send_rpc_result", send_result, iterm2.registration)

    def call(self, index, request_id, **arguments):
        """iTerm2 invoking the `index`th registered RPC with these arguments (JSON values, None as no value)."""
        from iterm2 import api_pb2

        notification = api_pb2.Notification()
        rpc = notification.server_originated_rpc_notification
        rpc.request_id = request_id
        rpc.rpc.name = self.requests[index].name
        for name, value in arguments.items():
            argument = rpc.rpc.arguments.add()
            argument.name = name
            if value is not None:
                argument.json_value = json.dumps(value)
        asyncio.run(self.callbacks[index](None, notification))


@pytest.fixture
def registered(monkeypatch):
    pytest.importorskip("iterm2")
    captured = Captured(monkeypatch)
    window = FakeWindow("w1", "manual")
    logged = []
    asyncio.run(fausti_bar.async_register(object(), FakeApp({"p1": window}), logged.append))
    return captured, window, logged


def test_it_registers_the_component_and_a_click_handler_iterm2_finds_by_the_ids_name(registered):
    captured, _, _ = registered
    bar, click_rpc = captured.requests
    attributes = bar.status_bar_component_attributes
    assert (bar.name, [a.name for a in bar.arguments]) == (fausti_bar.FUNCTION, ["knobs", "mode"])
    assert [(d.name, d.path) for d in bar.defaults] == [("mode", "tab.window.user.faustiMode?")]
    assert (attributes.unique_identifier, attributes.short_description) == ("todonauta.faustimode", "FaustiMode")
    assert not attributes.HasField("update_cadence"), "redrawn when the variable changes, not polled"
    # iTerm2 calls `__<id with . and - as _>__on_click(session_id: ...)` (iTermStatusBarRPCProvidedTextComponent.m)
    assert click_rpc.name == "__todonauta_faustimode__on_click"
    assert [a.name for a in click_rpc.arguments] == ["session_id"]


def test_the_layout_entry_holds_the_request_the_library_sends(registered):
    captured, _, _ = registered
    entry = fausti_bar.layout_entry({"base: priority": 5})
    assert entry["class"] == "iTermStatusBarRPCProvidedTextComponent"
    assert entry["configuration"]["knobs"] == {"base: priority": 5}
    saved = base64.b64decode(entry["configuration"]["registration request v2"])
    assert saved == captured.requests[0].SerializeToString()


def test_the_bar_answers_with_the_text_for_the_value_iterm2_passes(registered):
    captured, _, _ = registered
    captured.call(0, "r1", knobs="{}", mode="auto")
    captured.call(0, "r2", knobs="{}", mode=None)  # the `?`: a window nobody flagged passes null
    assert captured.results == [("r1", False, label("auto")), ("r2", False, label(None))]


def test_a_click_iterm2_sends_cycles_that_panes_window(registered):
    captured, window, logged = registered
    captured.call(1, "c1", session_id="p1")
    assert window.variables[fausti.VARIABLE] == "auto"
    assert logged == ["w1: status bar click: manual to auto"]
    assert captured.results == [("c1", False, None)]


def test_a_click_that_fails_is_logged_here_not_only_in_iterm2s_script_history(registered):
    captured, window, logged = registered

    async def refused(name, value):
        raise RuntimeError("no API")

    window.async_set_variable = refused
    captured.call(1, "c1", session_id="p1")
    assert logged == ["status bar click on p1 failed: RuntimeError: no API"]
    assert captured.results == [("c1", False, None)]


# ---- the module -------------------------------------------------------------------------------------------------


def test_importing_the_module_does_not_load_iterm2():
    done = subprocess.run([sys.executable, "-c", "import sys, todonauta.fausti_bar; print('iterm2' in sys.modules)"],
                          capture_output=True, text=True, timeout=60)
    assert done.stdout == "False\n", done.stderr


def test_every_call_the_fakes_stand_for_exists_in_iterm2():
    iterm2 = pytest.importorskip("iterm2")
    rpc = pytest.importorskip("iterm2.rpc")
    from iterm2 import api_pb2

    for cls, names in ((iterm2.App, ("get_session_by_id", "get_window_and_tab_for_session")),
                       (iterm2.Window, ("async_get_variable", "async_set_variable")),
                       (iterm2.PartialProfile, ("async_query",)),
                       (rpc, ("async_get_profile", "async_set_profile_property"))):
        for name in names:
            assert callable(getattr(cls, name)), f"{cls.__name__}.{name}"
    assert isinstance(iterm2.Window.window_id, property)
    for cls in (iterm2.Window, iterm2.Tab):
        assert isinstance(getattr(cls, "tabs" if cls is iterm2.Window else "all_sessions"), property)
    assert isinstance(iterm2.Tab.minimized_sessions, property)
    assert isinstance(iterm2.PartialProfile.guid, property) and isinstance(iterm2.PartialProfile.all_properties, property)
    assert {field.name for field in api_pb2.ProfileProperty.DESCRIPTOR.fields} == {"key", "json_value"}
    for response in (api_pb2.GetProfilePropertyResponse, api_pb2.SetProfilePropertyResponse):
        assert response.Status.Value("OK") == 0


# ---- the painter's iTerm2 calls, on a fake connection ---------------------------------------------------------------


class Replies:
    """The library's `_async_call`: the request each call sends, answered by `answer(request)`."""

    def __init__(self, monkeypatch, answer):
        import iterm2.rpc

        self.sent = []

        async def call(connection, request):
            self.sent.append(request)
            return answer(request)

        monkeypatch.setattr(iterm2.rpc, "_async_call", call)


def test_a_pane_is_read_with_its_profiles_guid_and_its_own_layout(monkeypatch):
    pytest.importorskip("iterm2")
    from iterm2 import api_pb2

    def answer(request):
        message = api_pb2.ServerOriginatedMessage()
        reply = message.get_profile_property_response
        for key, value in (("Guid", "copy"), ("Original Guid", "G"), ("Status Bar Layout", {"components": []})):
            reply.properties.add(key=key, json_value=json.dumps(value))
        return message

    replies = Replies(monkeypatch, answer)
    painter = fausti_bar.rpc_painter(object())
    assert asyncio.run(painter.read_pane("s1")) == ("G", {"components": []})
    sent = replies.sent[0].get_profile_property_request
    assert (sent.session, list(sent.keys)) == ("s1", ["Guid", "Original Guid", "Status Bar Layout"])


def test_a_pane_whose_profile_is_not_a_copy_reads_its_own_guid(monkeypatch):
    pytest.importorskip("iterm2")
    from iterm2 import api_pb2

    def answer(request):
        message = api_pb2.ServerOriginatedMessage()
        message.get_profile_property_response.properties.add(key="Guid", json_value='"G"')
        return message

    Replies(monkeypatch, answer)
    assert asyncio.run(fausti_bar.rpc_painter(object()).read_pane("s1")) == ("G", None)


def test_a_write_sets_the_panes_own_layout_and_a_refusal_raises(monkeypatch):
    pytest.importorskip("iterm2")
    from iterm2 import api_pb2

    statuses = iter(["OK", "SESSION_NOT_FOUND"])

    def answer(request):
        message = api_pb2.ServerOriginatedMessage()
        message.set_profile_property_response.status = api_pb2.SetProfilePropertyResponse.Status.Value(next(statuses))
        return message

    replies = Replies(monkeypatch, answer)
    painter = fausti_bar.rpc_painter(object())
    asyncio.run(painter.write("s1", {"components": []}))
    sent = replies.sent[0].set_profile_property_request
    assert (sent.session, sent.key, json.loads(sent.json_value)) == ("s1", "Status Bar Layout", {"components": []})
    assert not sent.HasField("guid_list"), "the pane's own value, never the profile's"
    with pytest.raises(RuntimeError, match="SESSION_NOT_FOUND"):
        asyncio.run(painter.write("s1", {}))


def test_the_profiles_are_read_by_guid_with_their_layouts(monkeypatch):
    pytest.importorskip("iterm2")
    from iterm2 import api_pb2

    def answer(request):
        message = api_pb2.ServerOriginatedMessage()
        profile = message.list_profiles_response.profiles.add()
        profile.properties.add(key="Guid", json_value='"G"')
        profile.properties.add(key="Status Bar Layout", json_value='{"components": [1]}')
        return message

    replies = Replies(monkeypatch, answer)
    assert asyncio.run(fausti_bar.rpc_painter(object()).read_shared({"G"})) == {"G": {"components": [1]}}
    sent = replies.sent[0].list_profiles_request
    assert (list(sent.guids), list(sent.properties)) == (["G"], ["Guid", "Status Bar Layout"])
