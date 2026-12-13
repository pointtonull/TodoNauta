-- `,mtt` of the nvim plugin (`todonauta_today`, ADR-068), driven for real on a project's TODO.md.
--
-- Two kinds of case. The first answers `tn todo` through the module's `system` seam, so each step, note and refusal is read
-- without a process: the steps and their order, the note, the dedupe, the sort lock, how a sort ends (written, refused, no
-- sorter, edits made meanwhile). The second runs the real `tn todo` (python -m todonauta todo) in a throwaway HOME with a
-- sorter of its own, so the phrases the note reads are the ones the verbs print, and a waiting sorter shows the lock and the
-- edits-win rerun with a real process.
--
-- Run by tests/test_nvim_today.py, which sets TN_NVIM_DIR, TN_PYTHON, HOME, PYTHONPATH and PTODO_*; by hand, from the root:
--   TN_NVIM_DIR=$PWD/src/todonauta/nvim TN_PYTHON=$(which python3) PYTHONPATH=$PWD/src nvim --headless --clean -l tests/nvim_todo_today_spec.lua
--
-- Safety: only files in a temp folder are touched; the user's config.toml is never read (HOME is a temp folder).

local passed, failed = 0, {}
local function test(name, fn)
  local ok, err = pcall(fn)
  if ok then
    passed = passed + 1
  else
    table.insert(failed, name .. "\n    " .. tostring(err))
  end
end

local function eq(actual, expected, what)
  if not vim.deep_equal(actual, expected) then
    error(("%s\n    expected: %s\n    actual:   %s"):format(what or "not equal", vim.inspect(expected), vim.inspect(actual)), 2)
  end
end

local NVIM_DIR = assert(os.getenv("TN_NVIM_DIR"), "TN_NVIM_DIR names src/todonauta/nvim")
local PY = assert(os.getenv("TN_PYTHON"), "TN_PYTHON names a python that can run `python -m todonauta`")
vim.opt.rtp:append(NVIM_DIR)
vim.cmd("filetype plugin on")

local today = require("todonauta_today")
local keys = require("todonauta_keys")
local real_system = today.system
local real_sort_alive = today.sort_alive
local real_discard_typeahead, real_discard_pastes = today.discard_typeahead, today.discard_pastes
local default_command = vim.deepcopy(today.config.command)

-- what the user would have been told
local notes = {}
vim.notify = function(msg, level)
  table.insert(notes, { msg = msg, level = level })
end

local root = vim.fn.tempname()
vim.fn.mkdir(root, "p")
root = vim.uv.fs_realpath(root) -- nvim names a buffer by the real path: /var is /private/var here
vim.o.columns = 500 -- a note is cut at the screen width: the cases read it whole (one case reads the cut)
today.lock_dir = root .. "/locks"
local seq = 0

--- A TODO.md in a folder of its own, opened in the current window. Returns the folder and the file.
local function project(lines, name)
  seq = seq + 1
  local dir = ("%s/p%d"):format(root, seq)
  vim.fn.mkdir(dir, "p")
  local file = dir .. "/" .. (name or "TODO.md")
  vim.fn.writefile(lines, file)
  vim.cmd("silent! %bwipeout!")
  vim.cmd("edit " .. vim.fn.fnameescape(file))
  return dir, file
end

local function buf()
  return vim.api.nvim_buf_get_lines(0, 0, -1, false)
end

local function messages()
  return vim.tbl_map(function(n)
    return n.msg
  end, notes)
end

-- ---- stand-ins ------------------------------------------------------------------------------------------------------

local calls, pending, typeahead, pastes = {}, nil, 0, 0
local ANSWERS = {
  import = { code = 0, stdout = "nothing to import from todo.d/\nproj: 0 in progress", stderr = "" },
  delegate = { code = 0, stdout = "nothing to delegate to other projects", stderr = "" },
  archive = { code = 0, stdout = "nothing to archive", stderr = "" },
  rotate = { code = 0, stdout = "nothing to rotate", stderr = "" },
  fmt = { code = 0, stdout = "formatted /x/TODO.md", stderr = "" },
}

--- `tn todo` answered by `answer(verb, cmd, opts)` (a table with code, stdout, stderr; nil is the quiet answer of that verb in
--- ANSWERS). An asynchronous call (the sort) is left in `pending`: the case ends it with `finish_sort`.
local function fake(answer)
  calls, pending, typeahead, pastes = {}, nil, 0, 0
  notes = {}
  vim.fn.delete(today.lock_dir, "rf")
  today.sorting = nil
  today.config.command = vim.deepcopy(default_command)
  today.sort_alive = real_sort_alive
  today.discard_typeahead = function()
    typeahead = typeahead + 1
  end
  today.discard_pastes = function()
    pastes = pastes + 1
  end
  today.system = function(cmd, opts, on_exit)
    local verb = cmd[#default_command + 1]
    local res = (answer and answer(verb, cmd, opts)) or ANSWERS[verb] or { code = 0, stdout = "", stderr = "" }
    table.insert(calls, { cmd = cmd, cwd = opts.cwd, async = on_exit ~= nil })
    if on_exit then
      if res.raise then
        error(res.raise)
      end
      pending = { on_exit = on_exit, res = res }
      return {
        pid = 4242,
        wait = function()
          return res
        end,
      }
    end
    return {
      wait = function()
        return res
      end,
    }
  end
end

local function restore()
  today.system, today.sort_alive = real_system, real_sort_alive
  today.discard_typeahead, today.discard_pastes = real_discard_typeahead, real_discard_pastes
  today.config.command = vim.deepcopy(default_command)
  today.sorting = nil
end

--- The sort ends with `res`: the callback runs, then the note it schedules is waited for.
local function finish_sort(res)
  local sort = assert(pending, "no sort is waiting")
  pending = nil
  local before = #notes
  sort.on_exit(res)
  vim.wait(2000, function()
    return #notes > before
  end)
  assert(#notes > before, "the sort's end said nothing")
end

local function verbs()
  return vim.tbl_map(function(c)
    return table.concat(vim.list_slice(c.cmd, #default_command + 1), " ")
  end, calls)
end

local function lock_names()
  return vim.fn.glob(today.lock_dir .. "/*", false, true)
end

local LIST = {
  "# Current", "", "- [-] a: doing", "", "# Backlog", "", "- [ ] b: one", "- [ ] c: two", "- [ ] d: three", "",
}
-- the open tasks of Current and Backlog, under the dated section that copies them
local WITH_DATED = {
  "# Current", "", "- [-] a: doing", "", "# Backlog", "", "- [ ] b: one", "- [ ] c: two", "", "# Thu 10 Dec 2026", "", "- [-] a: doing", "- [-] a: doing", "",
}

-- ---- a list that is not a project's ---------------------------------------------------------------------------------

test("a buffer that is not a TODO.md is refused, with no step run", function()
  fake()
  project({ "# Current" }, "notes.md")
  eq(today.today(), false)
  eq(calls, {})
  eq(notes, { { msg = "not a project TODO.md", level = vim.log.levels.WARN } })
end)

-- ---- the steps ----------------------------------------------------------------------------------------------------------

test("the five verbs run in order, in the folder of the list, through the command", function()
  fake()
  local dir = project(LIST)
  eq(today.today(), true)
  eq(verbs()[1], "import")
  eq(vim.list_slice(verbs(), 1, 5), { "import", "delegate", "archive", "rotate", "fmt" })
  for i = 1, 5 do
    eq(calls[i].cmd[1], "tn")
    eq(calls[i].cmd[2], "todo")
    eq(calls[i].cwd, dir)
    eq(calls[i].async, false)
  end
end)

test("`command` is how the verbs start", function()
  fake()
  today.config.command = { PY, "-m", "todonauta", "todo" }
  project(LIST)
  today.system = (function(inner)
    return function(cmd, opts, on_exit)
      table.insert(calls, { cmd = cmd })
      return { wait = function() return { code = 0, stdout = "", stderr = "" } end }
    end
  end)()
  today.today()
  eq(calls[1].cmd, { PY, "-m", "todonauta", "todo", "import" })
  eq(calls[5].cmd, { PY, "-m", "todonauta", "todo", "fmt" })
end)

test("one note says what the steps did, in one line", function()
  fake(function(verb)
    if verb == "import" then
      return { code = 0, stdout = "imported 2 task(s) from todo.d/\nproj: 1 in progress", stderr = "" }
    elseif verb == "delegate" then
      return { code = 0, stdout = "delegated 1 task(s) to other projects: Money 1", stderr = "" }
    elseif verb == "archive" then
      return { code = 0, stdout = "archived 3 done, dropped or moved task(s) under a dated section: a | b | c", stderr = "" }
    elseif verb == "rotate" then
      return { code = 0, stdout = "rotated 1 dated section(s) older than 30 days into todo.archive/: Mon 02 Nov 2026", stderr = "" }
    end
  end)
  project({ "# Current", "", "- [-] a: doing", "" })
  eq(today.today(), true)
  eq(#notes, 1)
  eq(notes[1].msg, "imported 2 task(s) from todo.d/ | delegated 1 task(s) to other projects: Money 1 | archived 3 done | rotated 1 old section(s)")
  eq(notes[1].level, vim.log.levels.INFO)
end)

test("the note is cut at the screen width, so it never raises a hit-enter prompt", function()
  fake(function(verb)
    if verb == "import" then
      return { code = 0, stdout = "imported 12 task(s) from todo.d/", stderr = "" }
    end
  end)
  project({ "# Current", "", "- [-] a: doing", "" })
  vim.o.columns = 32
  today.today()
  vim.o.columns = 500
  eq(notes[1].msg, "imported 12 task(s)…")
  eq(vim.fn.strchars(notes[1].msg), 20)
end)

test("steps with nothing to say say nothing", function()
  fake()
  project({ "# Current", "", "- [-] a: doing", "" })
  eq(today.today(), true)
  -- "nothing to import from todo.d/" is the import's whole line, and it is a note: the other three are silent
  eq(messages(), { "nothing to import from todo.d/" })
end)

test("a task the delegate could not queue is a warning, first in the note", function()
  fake(function(verb)
    if verb == "delegate" then
      return { code = 0, stdout = "delegated 1 task(s) to other projects: Money 1", stderr = "tn todo: Zed: no folder; the task stays\nmore" }
    end
  end)
  project({ "# Current", "", "- [-] a: doing", "" })
  today.today()
  eq(notes[1].level, vim.log.levels.WARN)
  eq(notes[1].msg, "tn todo: Zed: no folder; the task stays | nothing to import from todo.d/ | delegated 1 task(s) to other projects: Money 1")
end)

test("a failing step stops the rest, says why as an error, and the buffer is still reloaded", function()
  local file
  fake(function(verb)
    if verb == "import" then
      vim.fn.writefile({ "# Current", "", "- [-] a: doing", "- [ ] z: written by the import" }, file)
    elseif verb == "archive" then
      return { code = 1, stdout = "", stderr = "tn todo: boom" }
    end
  end)
  _, file = project({ "# Current", "", "- [-] a: doing" })
  eq(today.today(), false)
  eq(verbs(), { "import", "delegate", "archive" })
  eq(#notes, 1)
  eq(notes[1], { msg = "tn todo archive: tn todo: boom", level = vim.log.levels.ERROR })
  eq(buf()[4], "- [ ] z: written by the import", "the buffer shows what the steps wrote before it failed")
  eq(typeahead, 1, "what was typed meanwhile is thrown away, also after a failure")
end)

test("the buffer is saved before the steps, so they work on what is on the screen", function()
  local file, seen
  fake(function(verb)
    if verb == "import" then
      seen = vim.fn.readfile(file)
    end
  end)
  _, file = project(LIST)
  vim.api.nvim_buf_set_lines(0, 2, 3, false, { "- [-] a: edited, not saved" })
  today.today()
  eq(seen[3], "- [-] a: edited, not saved")
  eq(vim.bo.modified, false)
end)

test("a buffer that cannot be saved stops everything: no step, an error", function()
  fake()
  local _, file = project(LIST)
  vim.api.nvim_buf_set_lines(0, 2, 3, false, { "- [-] a: edited" })
  vim.fn.setfperm(file, "r--r--r--")
  local ok = today.today()
  vim.fn.setfperm(file, "rw-r--r--")
  eq(ok, false)
  eq(calls, {})
  eq(notes[1].level, vim.log.levels.ERROR)
  assert(notes[1].msg:find("TODO.md not saved, nothing done", 1, true), notes[1].msg)
  vim.bo.modified = false
end)

test("after the steps the buffer is reloaded, on its first task, and the typeahead and pastes are thrown away", function()
  fake()
  project(LIST)
  vim.fn.cursor(8, 1)
  today.today()
  eq(vim.fn.line("."), 3, "the first task")
  eq({ typeahead, pastes }, { 1, 1 })
  fake()
  project({ "# Current" }, "notes.md")
  today.today() -- refused: nothing waited
  eq({ typeahead, pastes }, { 0, 0 })
end)

-- ---- the dedupe -----------------------------------------------------------------------------------------------------------

test("a repeated task of Current or Backlog goes, the first stays; the dated sections, blanks and headings are never looked at", function()
  local _, file = project({
    "---", "project: p", "---", "# Current", "", "- [-] a: doing", "- [ ] b: one", "", "# Backlog", "", "- [ ] b: one", "- [ ] c: two",
    "- [ ] c: two", "- [x] c: two", "", "# Thu 10 Dec 2026", "", "- [-] a: doing", "- [-] a: doing", "", "# Backlog", "- [ ] c: two",
  })
  eq(today.drop_repeated_tasks(file), 2)
  eq(vim.fn.readfile(file), {
    "---", "project: p", "---", "# Current", "", "- [-] a: doing", "- [ ] b: one", "", "# Backlog", "", "- [ ] c: two",
    "- [x] c: two", "", "# Thu 10 Dec 2026", "", "- [-] a: doing", "- [-] a: doing", "", "# Backlog", "- [ ] c: two",
  })
end)

test("a list with no repeated task is not written", function()
  local _, file = project(LIST)
  vim.fn.setfperm(file, "r--r--r--") -- a write would fail: the answer shows none was tried
  local dropped, why = today.drop_repeated_tasks(file)
  vim.fn.setfperm(file, "rw-r--r--")
  eq({ dropped, why }, { 0, nil })
end)

test("a list that cannot be read or written is a warning, never a guess", function()
  local _, file = project({ "# Current", "", "- [ ] a: x", "- [ ] a: x" })
  vim.fn.setfperm(file, "r--r--r--")
  local dropped, why = today.drop_repeated_tasks(file)
  vim.fn.setfperm(file, "rw-r--r--")
  eq(dropped, nil)
  assert(why:find("duplicates not removed", 1, true), why)
  eq(vim.fn.readfile(file)[4], "- [ ] a: x", "the list is as it was")
  local gone, why2 = today.drop_repeated_tasks(root .. "/missing/TODO.md")
  eq(gone, nil)
  assert(why2:find("duplicates not checked", 1, true), why2)
end)

test("`,mtt` drops the repeats right after the import, and the note says how many", function()
  fake()
  project(WITH_DATED)
  vim.api.nvim_buf_set_lines(0, 7, 8, false, { "- [ ] b: one" }) -- the same as the first Backlog task
  today.today()
  eq(buf(), {
    "# Current", "", "- [-] a: doing", "", "# Backlog", "", "- [ ] b: one", "", "# Thu 10 Dec 2026", "", "- [-] a: doing", "- [-] a: doing", "",
  })
  eq(notes[1].msg, "nothing to import from todo.d/ | removed 1 repeated task(s)")
end)

test("a dedupe that cannot run is a warning in the note, and the steps go on", function()
  local file
  fake(function(verb)
    if verb == "import" then
      vim.fn.setfperm(file, "r--r--r--")
    end
  end)
  _, file = project({ "# Current", "", "- [-] a: x", "- [-] a: x", "" })
  today.today()
  vim.fn.setfperm(file, "rw-r--r--")
  eq(#calls, 5, "all the steps ran")
  eq(notes[1].level, vim.log.levels.WARN)
  assert(notes[1].msg:find("^duplicates not removed"), notes[1].msg)
end)

-- ---- which sections are ranked --------------------------------------------------------------------------------------------

test("a section with two open tasks is ranked, the others not; a dated copy of a section does not count", function()
  project({ "# Current", "", "- [-] a", "- [ ] b", "", "# Backlog", "", "- [ ] c", "- [x] d", "", "# Thu 10 Dec 2026", "", "# Backlog", "- [ ] e", "- [ ] f" })
  eq(today.sections_to_sort(0), {})
  project({ "# Current", "", "- [ ] a", "- [ ] b", "", "# Backlog", "", "- [ ] c", "- [ ] d" })
  eq(today.sections_to_sort(0), { "Current", "Backlog" })
  project({ "# Backlog", "", "- [ ] c", "- [ ] d", "- [ ] e" })
  eq(today.sections_to_sort(0), { "Backlog" })
end)

test("the sort is told the section when only one has something to rank, nothing when both have", function()
  fake()
  local dir = project(LIST)
  today.today()
  eq(calls[6].cmd, { "tn", "todo", "sort", "Backlog" })
  eq(calls[6].async, true)
  eq(calls[6].cwd, dir)
  eq(notes[1].msg, "nothing to import from todo.d/ | sorting Backlog")
  finish_sort({ code = 0, stdout = "sorted /x\n", stderr = "" })

  fake()
  project({ "# Current", "", "- [ ] a", "- [ ] b", "", "# Backlog", "", "- [ ] c", "- [ ] d" })
  today.today()
  eq(calls[6].cmd, { "tn", "todo", "sort" })
  eq(notes[1].msg, "nothing to import from todo.d/ | sorting Current and Backlog")
  finish_sort({ code = 0, stdout = "", stderr = "" })

  fake()
  project({ "# Current", "", "- [ ] a", "- [ ] b", "- [-] x", "", "# Backlog", "", "- [ ] c" })
  today.today()
  eq(calls[6].cmd, { "tn", "todo", "sort", "Current" })
  finish_sort({ code = 0, stdout = "", stderr = "" })

  fake()
  project({ "# Current", "", "- [-] a", "", "# Backlog", "", "- [ ] c", "- [x] d" })
  today.today()
  eq(#calls, 5, "nothing to rank, no sort")
  eq(today.sorting, nil)
end)

-- ---- the sort lock --------------------------------------------------------------------------------------------------------

test("while this nvim's sort runs, `,mtt` is refused and touches nothing", function()
  fake()
  project(LIST)
  today.today()
  local started = #calls
  notes = {}
  eq(today.today(), false)
  eq(#calls, started)
  eq(#notes, 1)
  eq(notes[1].level, vim.log.levels.WARN)
  assert(notes[1].msg:find("still being sorted", 1, true), notes[1].msg)
  finish_sort({ code = 0, stdout = "", stderr = "" })
end)

test("the sort's pid is kept in a file per list folder while it runs, and removed when it ends", function()
  fake()
  project(LIST)
  today.today()
  local names = lock_names()
  eq(#names, 1)
  eq(vim.fn.readfile(names[1]), { "4242" })
  finish_sort({ code = 0, stdout = "", stderr = "" })
  eq(lock_names(), {})
  eq(today.sorting, nil)
end)

test("a sort of this list that another nvim started is respected, a stale lock is removed", function()
  fake()
  local dir = project(LIST)
  vim.fn.mkdir(today.lock_dir, "p")
  vim.fn.writefile({ "777" }, today.lock_file(dir))
  today.sort_alive = function(pid)
    return pid == 777
  end
  eq(today.today(), false)
  eq(calls, {})
  assert(notes[1].msg:find("already running (pid 777", 1, true), notes[1].msg)

  notes = {}
  today.sort_alive = function()
    return false
  end
  eq(today.today(), true)
  eq(#calls, 6, "the stale lock did not stop it")
  eq(vim.fn.readfile(today.lock_file(dir)), { "4242" }, "and its own sort is the lock now")
  finish_sort({ code = 0, stdout = "", stderr = "" })
end)

test("a sort that ends late does not remove the lock of a newer one", function()
  fake()
  local dir = project(LIST)
  today.today()
  vim.fn.writefile({ "9999" }, today.lock_file(dir)) -- another nvim's sort took the lock over
  finish_sort({ code = 0, stdout = "", stderr = "" })
  eq(vim.fn.readfile(today.lock_file(dir)), { "9999" })
  vim.fn.delete(today.lock_file(dir))
end)

-- ---- how a sort ends ------------------------------------------------------------------------------------------------------

test("a sort that wrote its ranking reloads the buffer and says so", function()
  local file
  fake()
  _, file = project(LIST)
  today.today()
  vim.fn.writefile({ "# Current", "", "- [-] a: doing", "", "# Backlog", "", "- [ ] d: three", "- [ ] c: two", "- [ ] b: one", "" }, file)
  finish_sort({ code = 0, stdout = "sorted /x/TODO.md\nproj: 1 in progress", stderr = "" })
  eq(buf()[7], "- [ ] d: three")
  eq(notes[#notes], { msg = "Backlog sorted", level = vim.log.levels.INFO })
  eq(vim.bo.modified, false)
end)

test("what the options edited with [e] changed is in the note, removed first", function()
  fake()
  project(LIST)
  today.today()
  local stdout = table.concat({
    "options edited with [e] (Backlog): 1 removed, 2 added", "  removed: - [ ] b: one", "  added:   - [ ] e: new", "  added:   - [ ] f: newer",
    "sorted /x/TODO.md", "proj: 1 in progress",
  }, "\n")
  finish_sort({ code = 0, stdout = stdout, stderr = "" })
  eq(notes[#notes].msg, "Backlog sorted; [e]: 1 removed, 2 added | removed: b: one | added: e: new | added: f: newer")
  eq(today.edit_report("sorted /x\n"), nil)
end)

test("a refused sort is an error, and the [e] edits it had come first: they are lost with it", function()
  fake()
  project(LIST)
  today.today()
  finish_sort({
    code = 1,
    stdout = "options edited with [e] (Backlog): 1 removed, 0 added\n  removed: - [ ] b: one\n",
    stderr = "tn todo: TODO.md changed while you were sorting; nothing was written",
  })
  eq(notes[#notes].level, vim.log.levels.ERROR)
  eq(
    notes[#notes].msg,
    "tn todo sort: [e]: 1 removed, 0 added | removed: b: one | tn todo: TODO.md changed while you were sorting; nothing was written"
  )
  eq(today.sorting, nil)
  eq(lock_names(), {})
end)

test("a list with no sorter set is not ranked: said as information, not as an error", function()
  fake()
  project(LIST)
  today.today()
  finish_sort({ code = 1, stdout = "", stderr = "tn todo: no sorter: set `sorter` in ~/.config/todonauta/config.toml to the command" })
  eq(notes[#notes].level, vim.log.levels.INFO)
  assert(notes[#notes].msg:find("^Backlog not ranked: tn todo: no sorter:"), notes[#notes].msg)
end)

test("a sort that cannot be started is an error and the rest of the note stands", function()
  fake(function(verb, cmd)
    if verb == "sort" then
      return { raise = "ENOENT: no such file or directory" }
    end
  end)
  project(LIST)
  eq(today.today(), true)
  eq(#notes, 2)
  eq(notes[1].msg:find("tn todo sort: ", 1, true), 1)
  eq(notes[1].level, vim.log.levels.ERROR)
  eq(notes[2].msg, "nothing to import from todo.d/")
  eq(today.sorting, nil)
  eq(lock_names(), {})
end)

test("a sort that ends after its buffer is gone says so and fails nothing", function()
  fake()
  project(LIST)
  today.today()
  vim.cmd("enew")
  vim.cmd("silent! bwipeout! #")
  finish_sort({ code = 0, stdout = "", stderr = "" })
  eq(notes[#notes], { msg = "Backlog sorted", level = vim.log.levels.INFO })
end)

-- ---- edits made while the sort ran win ----------------------------------------------------------------------------------

test("edits made while it was sorted win: the sorted file is dropped, the buffer saved, the sort run again", function()
  local file
  fake()
  _, file = project(LIST)
  today.today()
  vim.api.nvim_buf_set_lines(0, 9, 9, false, { "- [ ] e: typed meanwhile" })
  vim.fn.cursor(7, 1)
  vim.fn.writefile({ "# Current", "", "- [-] a: doing", "", "# Backlog", "", "- [ ] d: three", "- [ ] c: two", "- [ ] b: one", "" }, file)
  finish_sort({ code = 0, stdout = "sorted /x\n", stderr = "" })
  local mine = { "# Current", "", "- [-] a: doing", "", "# Backlog", "", "- [ ] b: one", "- [ ] c: two", "- [ ] d: three", "- [ ] e: typed meanwhile", "" }
  eq(buf(), mine, "the buffer kept its text")
  eq(vim.fn.readfile(file), mine, "and it is on disk")
  eq(vim.bo.modified, false)
  eq(vim.fn.line("."), 7, "the cursor stayed on its task")
  eq(notes[#notes].msg, "Backlog: edits made while it was sorted, sorting again (the comparisons are cached)")
  eq(calls[#calls].cmd, { "tn", "todo", "sort", "Backlog" })
  eq(#calls, 7, "a second sort")
  assert(pending, "it is waiting")
  eq(today.sorting ~= nil, true)
  finish_sort({ code = 0, stdout = "", stderr = "" })
  eq(notes[#notes].msg, "Backlog sorted")
  eq(today.sorting, nil)
  eq(lock_names(), {})
end)

test("the edits that the sorter's [e] key made are named in the note, to redo", function()
  fake()
  project(LIST)
  today.today()
  vim.api.nvim_buf_set_lines(0, 9, 9, false, { "- [ ] e: typed meanwhile" })
  finish_sort({
    code = 0,
    stdout = "options edited with [e] (Backlog): 1 removed, 0 added\n  removed: - [ ] b: one\nsorted /x\n",
    stderr = "",
  })
  eq(
    notes[#notes].msg,
    "Backlog: edits made while it was sorted, sorting again (the comparisons are cached) ([e]: 1 removed, 0 added | removed: b: one not kept: redo)"
  )
  finish_sort({ code = 0, stdout = "", stderr = "" })
end)

test("edits that leave fewer than two open tasks to rank start no second sort", function()
  local file
  fake()
  _, file = project({ "# Backlog", "", "- [ ] b", "- [ ] c" })
  today.today()
  vim.api.nvim_buf_set_lines(0, 3, 4, false, {})
  finish_sort({ code = 0, stdout = "", stderr = "" })
  eq(#calls, 6, "no second sort")
  eq(today.sorting, nil)
  eq(buf(), { "# Backlog", "", "- [ ] b" })
  assert(notes[#notes].msg:find("fewer than two open tasks to rank", 1, true), notes[#notes].msg)
  eq(vim.bo.modified, true, "the edits are kept in the buffer, not saved: nothing waits on them")
end)

test("the edits are one undo step on top of the sorted file", function()
  local file
  fake()
  _, file = project(LIST)
  today.today()
  vim.api.nvim_buf_set_lines(0, 9, 9, false, { "- [ ] e: typed meanwhile" })
  local sorted = { "# Current", "", "- [-] a: doing", "", "# Backlog", "", "- [ ] d: three", "- [ ] c: two", "- [ ] b: one", "" }
  vim.fn.writefile(sorted, file)
  finish_sort({ code = 0, stdout = "", stderr = "" })
  vim.cmd("silent undo")
  eq(buf(), sorted, "`u` takes back the edits, not the reload too")
  finish_sort({ code = 0, stdout = "", stderr = "" })
end)

-- ---- what nvim is told to forget ---------------------------------------------------------------------------------------

test("the pastes made while nvim waited are dropped, the ones after it land", function()
  local paste = vim.paste
  today.discard_pastes = real_discard_pastes
  today.discard_pastes()
  today.discard_pastes()
  eq(vim.paste({ "x" }, -1), false, "a paste queued meanwhile is cancelled")
  vim.wait(500, function()
    return vim.paste == paste
  end)
  eq(vim.paste == paste, true, "restored once both windows closed")
end)

test("the keys typed while nvim waited are thrown away", function()
  vim.fn.feedkeys("dd", "t")
  real_discard_typeahead()
  eq(vim.fn.getchar(1), 0, "nothing is waiting")
end)

-- ---- the key --------------------------------------------------------------------------------------------------------------

local function stub_today()
  local ran = {}
  local original = package.loaded["todonauta_today"]
  package.loaded["todonauta_today"] = {
    config = {},
    today = function()
      table.insert(ran, true)
      return true
    end,
  }
  return ran, function()
    package.loaded["todonauta_today"] = original
  end
end

test("`,mtt` runs it with the command that setup was given, under any prefix; no other key starts it", function()
  local ran, undo = stub_today()
  keys.setup({ command = { "x", "y" } })
  project(LIST)
  vim.cmd("normal ,mtt")
  eq(#ran, 1)
  eq(package.loaded["todonauta_today"].config.command, { "x", "y" })
  vim.cmd("normal ,mtn") -- a key that makes a task
  eq(#ran, 1)
  keys.setup({ prefix = ";t" })
  project(LIST)
  vim.cmd("normal ;tt")
  eq(#ran, 2)
  eq(package.loaded["todonauta_today"].config.command, { "tn", "todo" }, "the default command")
  vim.cmd("normal ,mtt")
  eq(#ran, 2, "the default prefix is not mapped any more")
  keys.setup()
  undo()
end)

test("`,mtt` in a response form does nothing and says why", function()
  local ran, undo = stub_today()
  keys.setup()
  project({ "## 1. Where? (one)", "- ( ) a", "- (x) b" }, "form.md")
  notes = {}
  vim.cmd("normal ,mtt")
  eq(#ran, 0)
  eq(#notes >= 1, true)
  undo()
end)

-- ---- the real `tn todo` -------------------------------------------------------------------------------------------------

-- A sorter that reverses what it is given and logs how it was called; the waiting one holds until `go` exists, the user still
-- comparing pairs.
local HOME = assert(os.getenv("HOME"))
local function make_sorter(name, waits)
  local path = HOME .. "/" .. name
  vim.fn.writefile({
    "#!" .. PY,
    "import os, sys, time",
    "args = sys.argv[1:]",
    "with open(sys.argv[0] + '.log', 'a') as log:",
    "    log.write(' '.join(args) + '\\n')",
    "if args[0] == '--record':",
    "    sys.exit(0)",
    waits and "while not os.path.exists(os.path.join(os.path.dirname(sys.argv[0]), 'go')):" or "pass",
    waits and "    time.sleep(0.05)" or "pass",
    "src, dst = args[-1], args[args.index('-o') + 1]",
    "lines = open(src).read().splitlines()",
    "open(dst, 'w').write('\\n'.join(reversed(lines)) + '\\n')",
  }, path)
  vim.fn.setfperm(path, "rwxr-xr-x")
  return path
end

local function configure(sorter)
  vim.fn.mkdir(HOME .. "/.config/todonauta", "p")
  vim.fn.writefile(sorter and { ('sorter = "%s"'):format(sorter) } or {}, HOME .. "/.config/todonauta/config.toml")
end

local function real()
  restore()
  today.config.command = { PY, "-m", "todonauta", "todo" }
  today.lock_dir = root .. "/real-locks"
  vim.fn.delete(today.lock_dir, "rf")
  notes = {}
end

--- Wait for `fn` while nvim's event loop runs, so the sort's callbacks do.
local function wait_for(fn, what)
  local ok = vim.wait(30000, fn, 20)
  assert(ok, "timed out waiting for " .. what .. "; notes: " .. vim.inspect(messages()))
end

local function sorted_notes()
  for _, n in ipairs(notes) do
    if n.msg:find("Backlog sorted", 1, true) or n.msg:find("not ranked", 1, true) or n.msg:find("tn todo sort", 1, true) then
      return n
    end
  end
end

test("real tn todo: the steps, the dedupe and the note, with no sorter set", function()
  real()
  configure(nil)
  local dir, file = project({
    "# Current", "", "- [-] a: doing", "- [x] a: finished", "", "# Backlog", "", "- [ ] b: one", "- [ ] b: one", "- [ ] c: two", "- [ ] d: three", "",
  })
  vim.fn.mkdir(dir .. "/todo.d", "p")
  vim.fn.writefile({ "- [ ] e: queued by another tool" }, dir .. "/todo.d/queue.md")
  eq(today.today(), true)
  eq(notes[1].level, vim.log.levels.INFO)
  eq(notes[1].msg, "imported 1 task(s) from todo.d/ | removed 1 repeated task(s) | archived 1 done | sorting Backlog")
  local text = table.concat(vim.fn.readfile(file), "\n")
  assert(text:find("- [ ] e: queued by another tool", 1, true), "imported")
  eq(select(2, text:gsub("%- %[ %] b: one", "")), 1, "one b: one in the list")
  assert(text:find("# %a%a%a %d%d %a%a%a %d%d%d%d\n\n%- %[%-%] a: doing\n%- %[x%] a: finished"), "the dated section is below the list:\n" .. text)
  eq(vim.fn.line("."), 3, "on the first task")
  wait_for(function()
    return sorted_notes() ~= nil
  end, "the sort to end")
  eq(sorted_notes().level, vim.log.levels.INFO, "no sorter is not an error")
  assert(sorted_notes().msg:find("^Backlog not ranked: tn todo: no sorter:"), sorted_notes().msg)
  eq(today.sorting, nil)
  eq(vim.fn.glob(today.lock_dir .. "/*", false, true), {})
end)

test("real tn todo: a configured sorter ranks the Backlog in the background and the buffer follows", function()
  real()
  local sorter = make_sorter("my-sorter", false)
  configure(sorter)
  local _, file = project({ "# Backlog", "", "- [ ] b: one", "- [ ] c: two", "- [ ] d: three", "" })
  eq(today.today(), true)
  eq(today.sorting ~= nil, true, "the sort runs behind")
  wait_for(function()
    return sorted_notes() ~= nil
  end, "the sort to end")
  eq(sorted_notes().msg, "Backlog sorted")
  eq(vim.list_slice(vim.fn.readfile(file), 3, 5), { "- [ ] d: three", "- [ ] c: two", "- [ ] b: one" })
  eq(vim.list_slice(buf(), 3, 5), { "- [ ] d: three", "- [ ] c: two", "- [ ] b: one" }, "the buffer was reloaded")
  eq(vim.bo.modified, false)
  eq(today.sorting, nil)
  eq(vim.fn.glob(today.lock_dir .. "/*", false, true), {})
end)

test("real tn todo: a real sort process is a sort to `sort_alive`, anything else is not", function()
  real()
  local sorter = make_sorter("waiting-sorter", true)
  configure(sorter)
  vim.fn.delete(HOME .. "/go")
  vim.fn.delete(sorter .. ".log")
  local dir = project({ "# Backlog", "", "- [ ] b: one", "- [ ] c: two", "" })
  local sort = vim.system({ PY, "-m", "todonauta", "todo", "sort" }, { cwd = dir, text = true })
  wait_for(function()
    return vim.uv.fs_stat(sorter .. ".log") ~= nil
  end, "the sorter to start")
  eq(real_sort_alive(sort.pid), true, "tn todo sort, as ps prints it")
  local other = vim.system({ "sleep", "30" })
  eq(real_sort_alive(other.pid), false, "a process that is not a sort")
  other:kill(15)
  other:wait()
  eq(real_sort_alive(other.pid), false, "a process that is gone")
  -- and `,mtt` is refused by the lock file naming it, from another nvim's point of view
  vim.fn.mkdir(today.lock_dir, "p")
  vim.fn.writefile({ tostring(sort.pid) }, today.lock_file(dir))
  notes = {}
  eq(today.today(), false)
  assert(notes[1].msg:find(("(pid %d,"):format(sort.pid), 1, true), notes[1].msg)
  vim.fn.writefile({}, HOME .. "/go")
  local done = sort:wait(30000)
  eq(done.code, 0, done.stderr)
  eq(real_sort_alive(sort.pid), false, "the sort that ended")
  vim.fn.delete(today.lock_file(dir))
  vim.fn.delete(HOME .. "/go")
end)

test("real tn todo: edits made while a real sort waits win, and the sort runs again on them", function()
  real()
  local sorter = make_sorter("waiting-sorter", true)
  configure(sorter)
  vim.fn.delete(HOME .. "/go")
  vim.fn.delete(sorter .. ".log")
  local _, file = project({ "# Backlog", "", "- [ ] b: one", "- [ ] c: two", "- [ ] d: three", "" })
  eq(today.today(), true)
  wait_for(function()
    return vim.uv.fs_stat(sorter .. ".log") ~= nil
  end, "the sorter to start")
  vim.api.nvim_buf_set_lines(0, 5, 5, false, { "- [ ] e: typed meanwhile" })
  vim.fn.writefile({}, HOME .. "/go") -- the user is done comparing; the second run passes at once too
  wait_for(function()
    return sorted_notes() ~= nil and sorted_notes().msg == "Backlog sorted"
  end, "the second sort to end")
  local lines = vim.fn.readfile(file)
  assert(vim.tbl_contains(lines, "- [ ] e: typed meanwhile"), "the edit is in the file: " .. vim.inspect(lines))
  eq(#vim.fn.readfile(sorter .. ".log"), 2, "the sorter ran twice")
  assert(
    vim.iter(notes):any(function(n)
      return n.msg:find("edits made while it was sorted, sorting again", 1, true)
    end),
    vim.inspect(messages())
  )
  eq(vim.bo.modified, false)
  eq(buf(), lines)
  eq(today.sorting, nil)
  vim.fn.delete(HOME .. "/go")
end)

-- ---- report -----------------------------------------------------------------------------------------------------------------

restore()
print(("%d passed, %d failed"):format(passed, #failed))
for _, message in ipairs(failed) do
  print("FAILED: " .. message)
end
vim.cmd("silent! %bwipeout!")
os.exit(#failed == 0 and 0 or 1)
