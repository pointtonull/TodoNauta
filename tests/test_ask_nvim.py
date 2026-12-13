"""The form's nvim side (ADR-013, ADR-040): the ftplugin toggles a mark in place, one per `( )` group, and `:wq` leaves a form
the parser reads.

Headless `nvim --clean`. What is tested is the toggle function, the keys it is mapped to (pressed with `:normal`, so no
mapping timeout is involved) and what is left in the file. Skipped without nvim.
"""

import json
import os
import shutil
import subprocess

import pytest

from todonauta.ask import form as formlib
from todonauta.ask import session

pytestmark = pytest.mark.skipif(shutil.which("nvim") is None, reason="needs nvim")

SPEC = {
    "questions": [
        {"question": "Where?", "header": "Home", "multiSelect": False,
         "options": [{"label": "Here (Recommended)", "description": "close"}, {"label": "There", "description": "far"},
                     {"label": "Elsewhere", "description": ""}]},
        {"question": "Which?", "header": "Tasks", "multiSelect": True,
         "options": [{"label": "first", "description": ""}, {"label": "second", "description": ""},
                     {"label": "third", "description": ""}]},
        {"question": "And where else?", "header": "Other", "multiSelect": False,
         "options": [{"label": "north", "description": ""}, {"label": "south", "description": ""}]},
    ]
}

DRIVER = """\
local report = {}
local keys = vim.env.TN_TEST_KEYS or ""
for _, key in ipairs(vim.split(vim.env.TN_TEST_MAPS or "", " ", { trimempty = true })) do
  report[key] = vim.fn.maparg(key, "n", false, true).buffer or 0
end
report.filetype = vim.bo.filetype
local function size_autocmds()
  local ok, found = pcall(vim.api.nvim_get_autocmds, { group = "todonauta_ask_size", event = "TermResponse" })
  return ok and #found or -1
end
report.size_autocmds = size_autocmds()
if vim.env.TN_TEST_TERMRESPONSE then
  vim.api.nvim_exec_autocmds("TermResponse", { data = { sequence = "\27]11;rgb:0000/0000/0000" } })
  report.size_autocmds_after = size_autocmds()
end
if keys ~= "" then
  vim.cmd("normal " .. keys)
end
vim.fn.writefile({ vim.json.encode(report) }, vim.env.TN_TEST_REPORT)
vim.cmd("write")
vim.cmd("qa!")
"""


def line_of(text, start):
    return next(n for n, line in enumerate(text.split("\n"), 1) if line.startswith(start))


@pytest.fixture
def form_file(tmp_path):
    path = tmp_path / "form.md"
    path.write_text(formlib.render(SPEC))
    return path


def edit(form_path, tmp_path, keys="", maps=(), extra_env=None):
    """Open the form in headless nvim the way `tn ask` does, press `keys` with :normal, save; the report of the driver."""
    driver = tmp_path / "driver.lua"
    driver.write_text(DRIVER)
    report = tmp_path / "report.json"
    base = session.editor_argv(form_path, 1, {"PATH": os.environ["PATH"]})
    assert base[0].endswith("nvim")
    argv = [base[0], "--headless", "--clean", *base[1:-1], "-c", f"luafile {driver}", base[-1]]
    env = {k: v for k, v in os.environ.items() if k != "TN_ASK_KEYS"}  # the user's own setting must not leak in
    env.update({"TN_TEST_KEYS": keys, "TN_TEST_MAPS": " ".join(maps), "TN_TEST_REPORT": str(report), **(extra_env or {})})
    done = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=60, stdin=subprocess.DEVNULL)
    assert done.returncode == 0, done.stderr
    return json.loads(report.read_text())


def answers(form_path):
    return {q["number"]: q["selected"] for q in formlib.parse(form_path.read_text(), SPEC)["questions"]}


def test_the_form_gets_its_own_filetype_and_enter_is_mapped_in_that_buffer_only(form_file, tmp_path):
    report = edit(form_file, tmp_path, maps=["<CR>"])
    assert report["filetype"] == "markdown.todonauta_ask"
    assert report["<CR>"] == 1  # buffer-local: no other buffer's Enter changes


def test_the_form_sends_nvims_pending_resize_request_on_the_first_terminal_reply(form_file, tmp_path):
    # in a tab behind, nvim's CSI ?2048h waits for a screen update while it already ignores SIGWINCH, so a maximize
    # was lost (ADR-052); the timing itself was checked against a fake terminal, headless nvim has no terminal
    report = edit(form_file, tmp_path, extra_env={"TN_TEST_TERMRESPONSE": "1"})
    assert report["size_autocmds"] == 1
    assert report["size_autocmds_after"] == 0  # it ran, once, without an error


def test_enter_marks_the_line_under_the_cursor_in_place(form_file, tmp_path):
    before = form_file.read_text().split("\n")
    where = line_of(form_file.read_text(), "- ( ) There")
    edit(form_file, tmp_path, keys=f"{where}G\r")
    after = form_file.read_text().split("\n")
    assert after[where - 1].startswith("- (x) There")
    assert [a for a, b in zip(after, before) if a != b] == [after[where - 1]]  # one line changed, none moved
    assert answers(form_file)[1] == ["There"]


def test_marking_another_unmarks_the_first_in_a_one_group_and_only_there(form_file, tmp_path):
    text = form_file.read_text()
    here, there, north = (line_of(text, s) for s in ("- ( ) ★ Here", "- ( ) There", "- ( ) north"))
    edit(form_file, tmp_path, keys=f"{here}G\r{north}G\r{there}G\r")
    assert answers(form_file) == {1: ["There"], 2: [], 3: ["north"]}  # question 3's mark stays: a group is a question


def test_enter_on_a_marked_line_takes_the_mark_off(form_file, tmp_path):
    text = form_file.read_text()
    there = line_of(text, "- ( ) There")
    edit(form_file, tmp_path, keys=f"{there}G\r\r")
    assert answers(form_file)[1] == []


def test_any_group_flips_each_line_on_its_own(form_file, tmp_path):
    text = form_file.read_text()
    first, third = line_of(text, "- [ ] first"), line_of(text, "- [ ] third")
    edit(form_file, tmp_path, keys=f"{first}G\r{third}G\r")
    assert answers(form_file)[2] == ["first", "third"]
    edit(form_file, tmp_path, keys=f"{first}G\r")
    assert answers(form_file)[2] == ["third"]


def test_the_recommended_star_and_the_description_survive_a_toggle(form_file, tmp_path):
    here = line_of(form_file.read_text(), "- ( ) ★ Here")
    edit(form_file, tmp_path, keys=f"{here}G\r")
    assert form_file.read_text().split("\n")[here - 1] == "- (x) ★ Here — close"
    assert answers(form_file)[1] == ["Here (Recommended)"]


def test_enter_off_an_option_does_what_enter_does_elsewhere(form_file, tmp_path):
    text = form_file.read_text()
    heading = line_of(text, "## 1.")
    edit(form_file, tmp_path, keys=f"{heading}G\r")
    assert form_file.read_text() == text  # moved the cursor down a line, changed nothing


def test_a_line_in_the_notes_is_never_an_option(form_file, tmp_path):
    text = form_file.read_text().replace("Notes:\n", "Notes:\n- ( ) a thought of mine\n", 1)
    form_file.write_text(text)
    where = line_of(text, "- ( ) a thought")
    edit(form_file, tmp_path, keys=f"{where}G\r")
    assert "- ( ) a thought of mine" in form_file.read_text()


def test_the_users_own_keys_toggle_too(form_file, tmp_path):
    text = form_file.read_text()
    second = line_of(text, "- [ ] second")
    report = edit(form_file, tmp_path, keys=f"{second}G,mtx", maps=[",mtx", "<CR>"], extra_env={"TN_ASK_KEYS": ",mtx ,mtf"})
    assert report[",mtx"] == 1
    assert answers(form_file)[2] == ["second"]


def test_a_form_sent_after_toggles_has_no_stray_changes(form_file, tmp_path):
    text = form_file.read_text()
    there, second = line_of(text, "- ( ) There"), line_of(text, "- [ ] second")
    edit(form_file, tmp_path, keys=f"{there}G\r{second}G\r{there}G\r{there}G\r")
    result = formlib.parse(form_file.read_text(), SPEC)
    assert [q["selected"] for q in result["questions"]] == [["There"], ["second"], []]
    assert not form_file.read_text().startswith("<!-- tn ask: this form has problems")
