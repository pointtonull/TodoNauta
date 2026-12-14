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
-- `tn todo sort --check`, asked before any step (ADR-074's lock, for a sort from a shell): not a step, so it is kept apart from
-- `calls` and answers "free" unless a case sets `lock_answer`
local probes, lock_answer = {}, nil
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
  probes, lock_answer = {}, nil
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
    if cmd[#cmd] == "--check" then
      table.insert(probes, { cmd = cmd, cwd = opts.cwd })
      local res = lock_answer or { code = 0, stdout = "no sort of /x/TODO.md is running", stderr = "" }
      return {
        wait = function()
          if res.raise then
            error(res.raise)
          end
          return res
        end,
      }
    end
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
  eq(calls[1].cmd, { PY, "-m", "todonauta", "todo", "sort", "--check" }, "the lock is asked first, with the same command")
  eq(calls[2].cmd, { PY, "-m", "todonauta", "todo", "import" })
  eq(calls[6].cmd, { PY, "-m", "todonauta", "todo", "fmt" })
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

test("a sort started outside nvim holds `tn`'s lock: `,mtt` asks it first and, refused, saves nothing and runs no step", function()
  fake()
  local dir, file = project(LIST)
  local text = vim.fn.readfile(file)
  vim.api.nvim_buf_set_lines(0, -1, -1, false, { "- [ ] z: typed, not saved" })
  lock_answer = {
    code = 1,
    stdout = "",
    stderr = "tn todo: another sort of /x/TODO.md is running (pid 777); nothing was written (wait for it, or stop it)",
  }
  eq(today.today(), false)
  eq(probes, { { cmd = { "tn", "todo", "sort", "--check" }, cwd = dir } })
  eq(calls, {}, "no step ran")
  eq(vim.fn.readfile(file), text, "the buffer was not saved")
  eq(vim.bo.modified, true, "and keeps the edit")
  eq(#notes, 1)
  eq(notes[1].level, vim.log.levels.WARN)
  eq(notes[1].msg, ",mtt did nothing: another sort of /x/TODO.md is running (pid 777); nothing was written (wait for it, or stop it)")
  eq(today.sorting, nil)
  eq(lock_names(), {}, "and no pid file of its own is left")
end)

test("a lock that cannot be taken refuses `,mtt` too, the answer is one line of the note", function()
  fake()
  project(LIST)
  lock_answer = { code = 1, stdout = "", stderr = "tn todo: cannot take the sort lock (Not a directory); nothing was written\nmore" }
  eq(today.today(), false)
  eq(calls, {})
  eq(notes[1].msg, ",mtt did nothing: cannot take the sort lock (Not a directory); nothing was written")
end)

test("a `tn` that cannot answer the lock question does not stop `,mtt`: the sort's own lock still guards the write", function()
  for _, answer in ipairs({
    { code = 2, stdout = "", stderr = "tn todo: error: unrecognized arguments: --check" }, -- a `tn` from before `--check`
    { raise = "ENOENT: no such file or directory" }, -- cannot start: the first step says so
  }) do
    fake()
    project(LIST)
    lock_answer = answer
    eq(today.today(), true, vim.inspect(answer))
    eq(#probes, 1)
    eq(#calls, 6, "the five steps and the sort ran")
    finish_sort({ code = 0, stdout = "", stderr = "" })
  end
end)

test("the lock is asked once per `,mtt`, before the pid files of this and another nvim are read", function()
  fake()
  local dir = project(LIST)
  vim.fn.mkdir(today.lock_dir, "p")
  vim.fn.writefile({ "777" }, today.lock_file(dir))
  today.sort_alive = function(pid)
    return pid == 777
  end
  eq(today.today(), false)
  eq(#probes, 0, "another nvim's sort is named by its pid file, with no process started")
  today.sorting = {}
  eq(today.today(), false)
  eq(#probes, 0, "and this nvim's own sort too")
  today.sorting = nil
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

-- ---- the sorter's [e] edit, with unsaved edits in the buffer --------------------------------------------------------------

-- The sorter's `[e]` key lets the user drop, reword or add the options while comparing them, and `sort` writes that: the sorted
-- file holds tasks that are changed, not only reordered. The buffer's unsaved edits win over the order, but must not wipe the
-- `[e]` edit (the tasks it dropped would come back and the ones it added be gone): it is merged into the buffer, three-way,
-- from the text the sort started from. The sort writes only when the file is what it read, so the sorted file is that text plus
-- the `[e]` changes, in a new order.
local function backlog(...)
  return vim.list_extend({ "# Current", "", "- [-] doing", "", "# Backlog", "" }, { ... })
end
local E_BASE = backlog("- [ ] alpha", "- [ ] beta", "- [ ] gamma", "- [ ] delta")

local function set_task(line, text)
  vim.api.nvim_buf_set_lines(0, line - 1, line, false, { "- [ ] " .. text })
end

local function at_width(columns, fn)
  return function()
    local before = vim.o.columns
    vim.o.columns = columns
    local ok, err = pcall(fn)
    vim.o.columns = before
    if not ok then
      error(err, 0)
    end
  end
end

--- `,mtt` on `base` (E_BASE by default), then `edit()` in the buffer, unsaved, and the sort has written `sorted` when it ends.
--- Returns the file.
local function e_edit_during_sort(base, edit, sorted)
  fake()
  local _, file = project(base or E_BASE)
  today.today()
  notes = {}
  edit()
  vim.fn.writefile(sorted, file)
  return file
end

--- The first sort has ended: the buffer `b` holds `expected` (its edits and the `[e]` edit, no duplicate), saved, on disk; one
--- note says the sort runs again and holds every one of `parts`; the second sort is running. Then it ends, the file as it is.
local function assert_e_kept(b, file, expected, parts)
  eq(#notes, 1, vim.inspect(notes))
  eq(notes[1].level, vim.log.levels.INFO)
  assert(notes[1].msg:find("sorting again", 1, true), notes[1].msg)
  for _, part in ipairs(parts) do
    assert(notes[1].msg:find(part, 1, true), ("%q is not in: %s"):format(part, notes[1].msg))
  end
  assert(not notes[1].msg:find("\n", 1, true), "one line")
  eq(vim.api.nvim_buf_get_lines(b, 0, -1, false), expected)
  eq(vim.bo[b].modified, false)
  eq(vim.fn.readfile(file), expected)
  eq(#calls, 7, "a second sort")
  eq(today.sorting ~= nil, true, "the second sort is running")
  finish_sort({ code = 0, stdout = "", stderr = "" })
  eq(today.sorting, nil)
end

-- beta dropped and epsilon added with [e], the order changed, and gamma edited in the buffer meanwhile
local E1_SORTED = backlog("- [ ] delta", "- [ ] epsilon", "- [ ] alpha", "- [ ] gamma")
-- the added task takes the place of the dropped one: where the sort's order put it means nothing to the next sort
local E1_EXPECTED = backlog("- [ ] alpha", "- [ ] epsilon", "- [ ] gamma, edited", "- [ ] delta")
local E1_PARTS = { "kept [e]: 1 removed, 1 added", "| removed: beta | added: epsilon" }

local function e1()
  return e_edit_during_sort(nil, function()
    set_task(9, "gamma, edited")
  end, E1_SORTED)
end

test("unsaved edits and the sorter's [e] edit: both are kept, the order is dropped", at_width(200, function()
  local file = e1()
  finish_sort({ code = 0, stdout = "sorted /x\n", stderr = "" })
  assert_e_kept(0, file, E1_EXPECTED, E1_PARTS)
end))

test("the [e] edit is read from the sorted file, not from what the sort printed", at_width(200, function()
  local file = e1()
  -- a report that says nothing of the edit the file shows (or one the file does not show): the file is the record
  finish_sort({ code = 0, stdout = "options edited with [e] (Backlog): 9 removed, 9 added\n", stderr = "" })
  assert_e_kept(0, file, E1_EXPECTED, E1_PARTS)
end))

test("edits only (no [e] edit): the note is the one it always was, with nothing about [e]", at_width(200, function()
  local file = e_edit_during_sort(nil, function()
    vim.api.nvim_buf_set_lines(0, 10, 10, false, { "- [ ] typed meanwhile" })
  end, backlog("- [ ] delta", "- [ ] gamma", "- [ ] beta", "- [ ] alpha"))
  -- a report the file does not show
  finish_sort({ code = 0, stdout = "options edited with [e] (Backlog): 2 removed, 1 added\n  removed: - [ ] x\n", stderr = "" })
  eq(notes[1].msg, "Backlog: edits made while it was sorted, sorting again (the comparisons are cached)")
  eq(vim.fn.readfile(file), backlog("- [ ] alpha", "- [ ] beta", "- [ ] gamma", "- [ ] delta", "- [ ] typed meanwhile"))
  finish_sort({ code = 0, stdout = "", stderr = "" })
end))

-- `u` is the sorted file, the [e] edit in it; redo is the merge
local function assert_undo_redo(b)
  vim.cmd("buffer " .. b)
  vim.cmd("silent undo")
  eq(vim.api.nvim_buf_get_lines(b, 0, -1, false), E1_SORTED, "u takes back the edits and the merge, not the reload too")
  vim.cmd("silent redo")
  eq(vim.api.nvim_buf_get_lines(b, 0, -1, false), E1_EXPECTED)
  vim.cmd("silent update")
end

test("u after the [e] edit was kept gives the sorted file, redo the merge", at_width(200, function()
  local file = e1()
  finish_sort({ code = 0, stdout = "", stderr = "" })
  local b = vim.api.nvim_get_current_buf()
  eq(buf(), E1_EXPECTED)
  vim.cmd("silent undo")
  eq(buf(), E1_SORTED)
  vim.cmd("silent redo")
  eq(buf(), E1_EXPECTED)
  vim.cmd("silent update")
  assert_e_kept(b, file, E1_EXPECTED, E1_PARTS)
end))

test("the [e] edit is kept, and u and redo work, while another window was current", at_width(200, function()
  local file = e1()
  local b = vim.api.nvim_get_current_buf()
  vim.cmd("vsplit | enew")
  finish_sort({ code = 0, stdout = "", stderr = "" })
  eq(vim.api.nvim_buf_get_lines(b, 0, -1, false), E1_EXPECTED)
  assert_undo_redo(b)
  assert_e_kept(b, file, E1_EXPECTED, E1_PARTS)
  pcall(vim.cmd, "only")
end))

test("the [e] edit is kept, and u and redo work, while the buffer was hidden", at_width(200, function()
  local hidden = vim.o.hidden
  vim.o.hidden = true
  local ok, err = pcall(function()
    local file = e1()
    local b = vim.api.nvim_get_current_buf()
    vim.cmd("enew")
    eq(#vim.fn.win_findbuf(b), 0)
    finish_sort({ code = 0, stdout = "", stderr = "" })
    eq(vim.api.nvim_buf_get_lines(b, 0, -1, false), E1_EXPECTED)
    assert_undo_redo(b)
    assert_e_kept(b, file, E1_EXPECTED, E1_PARTS)
  end)
  vim.o.hidden = hidden
  if not ok then
    error(err, 0)
  end
end))

test("an [e] reword of a task the buffer did not touch lands in place, next to the buffer's own edit", at_width(200, function()
  local file = e_edit_during_sort(nil, function()
    set_task(7, "alpha, edited")
  end, backlog("- [ ] gamma", "- [ ] beta two", "- [ ] delta", "- [ ] alpha"))
  finish_sort({ code = 0, stdout = "", stderr = "" })
  assert_e_kept(0, file, backlog("- [ ] alpha, edited", "- [ ] beta two", "- [ ] gamma", "- [ ] delta"), {
    "kept [e]: 1 removed, 1 added",
    "| removed: beta | added: beta two",
  })
end))

test("the buffer reworded a task the way [e] did: one copy, no warning about it", at_width(200, function()
  local file = e_edit_during_sort(nil, function()
    set_task(8, "beta two")
  end, backlog("- [ ] gamma", "- [ ] beta two", "- [ ] delta", "- [ ] alpha"))
  finish_sort({ code = 0, stdout = "", stderr = "" })
  assert(not notes[1].msg:find("clash", 1, true), "the same text on both sides is no clash: " .. notes[1].msg)
  assert_e_kept(0, file, backlog("- [ ] alpha", "- [ ] beta two", "- [ ] gamma", "- [ ] delta"), {
    "kept [e]: 1 removed, 1 added;",
    "| removed: beta | added: beta two",
  })
end))

-- the same task changed on both sides: the merge keeps both texts (the buffer's first) and the note says to look
test("the buffer and [e] reworded the same task differently: both stay, and the note says to check", at_width(200, function()
  local file = e_edit_during_sort(nil, function()
    set_task(8, "beta, edited")
  end, backlog("- [ ] gamma", "- [ ] beta two", "- [ ] delta", "- [ ] alpha"))
  finish_sort({ code = 0, stdout = "", stderr = "" })
  assert_e_kept(0, file, backlog("- [ ] alpha", "- [ ] beta, edited", "- [ ] beta two", "- [ ] gamma", "- [ ] delta"), {
    "kept [e]: 1 removed, 1 added (1 clash: check)",
    "| removed: beta | added: beta two",
  })
end))

test("[e] dropped a task the buffer edited: the buffer's edit stays, and the note says to check", at_width(200, function()
  local file = e_edit_during_sort(nil, function()
    set_task(8, "beta, edited")
  end, backlog("- [ ] delta", "- [ ] alpha", "- [ ] gamma"))
  finish_sort({ code = 0, stdout = "", stderr = "" })
  assert_e_kept(0, file, backlog("- [ ] alpha", "- [ ] beta, edited", "- [ ] gamma", "- [ ] delta"), {
    "kept [e]: 1 removed, 0 added (1 clash: check)",
    "| removed: beta",
  })
end))

test("a task [e] added is not doubled when the buffer already has it", at_width(200, function()
  local file = e_edit_during_sort(nil, function()
    vim.api.nvim_buf_set_lines(0, 10, 10, false, { "- [ ] epsilon" }) -- typed at the end of the Backlog
  end, backlog("- [ ] delta", "- [ ] epsilon", "- [ ] alpha", "- [ ] beta", "- [ ] gamma"))
  finish_sort({ code = 0, stdout = "", stderr = "" })
  assert_e_kept(0, file, backlog("- [ ] alpha", "- [ ] beta", "- [ ] gamma", "- [ ] delta", "- [ ] epsilon"), {
    "kept [e]: 0 removed, 1 added",
    "| added: epsilon",
  })
end))

test("the [e] edit left fewer than two open tasks: it is kept, unsaved, and the sort does not run again", at_width(200, function()
  e_edit_during_sort(backlog("- [ ] alpha", "- [ ] beta"), function()
    set_task(7, "alpha, edited")
  end, backlog("- [ ] alpha"))
  finish_sort({ code = 0, stdout = "", stderr = "" })
  eq(#calls, 6, "no second sort")
  eq(today.sorting, nil)
  eq(#notes, 1, vim.inspect(notes))
  eq(notes[1].level, vim.log.levels.INFO)
  assert(notes[1].msg:find("nothing to sort again", 1, true), notes[1].msg)
  assert(notes[1].msg:find("kept [e]: 1 removed, 0 added", 1, true), notes[1].msg)
  assert(notes[1].msg:find("| removed: beta", 1, true), notes[1].msg)
  eq(buf(), backlog("- [ ] alpha, edited"))
  eq(vim.bo.modified, true, "the edits are kept in the buffer, not saved: nothing waits on them")
end))

-- A note is cut at the screen width (`one_line`), and the warning about a clash is what must not be cut: the kept counts and the
-- warning come first, the task texts last. 80 columns is a headless nvim's, 120 a small terminal's.
for _, columns in ipairs({ 80, 120 }) do
  test(("the clash warning of a kept [e] edit is in the note on a screen %d columns wide (second sort)"):format(columns), at_width(columns, function()
    e_edit_during_sort(nil, function()
      set_task(8, "beta, edited")
    end, backlog("- [ ] delta", "- [ ] alpha", "- [ ] gamma"))
    finish_sort({ code = 0, stdout = "", stderr = "" })
    eq(#notes, 1, vim.inspect(notes))
    assert(vim.startswith(notes[1].msg, "Backlog: kept [e]: 1 removed, 0 added (1 clash: check)"), notes[1].msg)
    assert(vim.fn.strchars(notes[1].msg) <= columns - 12, "cut to the screen: " .. notes[1].msg)
    finish_sort({ code = 0, stdout = "", stderr = "" })
  end))

  -- the buffer marks alpha done, [e] drops alpha: the merge keeps the buffer's line, so one open task is left
  test(("the same on a screen %d columns wide when there is nothing to sort again"):format(columns), at_width(columns, function()
    e_edit_during_sort(backlog("- [ ] alpha", "- [ ] beta"), function()
      vim.api.nvim_buf_set_lines(0, 6, 7, false, { "- [x] alpha" })
    end, backlog("- [ ] beta"))
    finish_sort({ code = 0, stdout = "", stderr = "" })
    eq(#calls, 6, "no second sort")
    eq(#notes, 1, vim.inspect(notes))
    assert(vim.startswith(notes[1].msg, "Backlog: kept [e]: 1 removed, 0 added (1 clash: check)"), notes[1].msg)
    assert(vim.fn.strchars(notes[1].msg) <= columns - 12, "cut to the screen: " .. notes[1].msg)
    eq(buf(), backlog("- [x] alpha", "- [ ] beta"))
    eq(vim.bo.modified, true)
  end))
end

test("the [e] edit kept but the buffer cannot be saved: one warning that holds it, and the buffer keeps both", at_width(200, function()
  e1()
  local group = vim.api.nvim_create_augroup("TodonautaTodaySpecFailingSave", { clear = true })
  vim.api.nvim_create_autocmd("BufWritePre", {
    group = group,
    buffer = 0,
    callback = function()
      error("disk full")
    end,
  })
  finish_sort({ code = 0, stdout = "", stderr = "" })
  vim.api.nvim_del_augroup_by_id(group)
  eq(#calls, 6, "no second sort")
  eq(#notes, 1, vim.inspect(notes))
  eq(notes[1].level, vim.log.levels.WARN)
  assert(notes[1].msg:find("not saved, no second sort", 1, true), notes[1].msg)
  assert(notes[1].msg:find("removed: beta | added: epsilon", 1, true), notes[1].msg)
  eq(buf(), E1_EXPECTED)
  eq(vim.bo.modified, true)
end))

test("a task the [e] edit dropped above the cursor does not move the cursor off its task", at_width(200, function()
  e_edit_during_sort(nil, function()
    set_task(9, "gamma, edited")
    vim.api.nvim_win_set_cursor(0, { 9, 4 })
  end, backlog("- [ ] delta", "- [ ] beta", "- [ ] gamma")) -- alpha, above the cursor, dropped
  finish_sort({ code = 0, stdout = "", stderr = "" })
  eq(vim.list_slice(buf(), 7, 9), { "- [ ] beta", "- [ ] gamma, edited", "- [ ] delta" })
  eq(vim.api.nvim_win_get_cursor(0), { 8, 4 }, "still on gamma, edited")
  finish_sort({ code = 0, stdout = "", stderr = "" })
end))

-- A task the [e] edit of a comparison of Current added goes back into Current, not into the Backlog, when the buffer has edits
-- of its own: the added tasks go at the end of their section's open tasks, or in the place of the one they replace.
local function current_with(...)
  return vim.list_extend({ "# Current", "", "- [-] doing" }, vim.list_extend({ ... }, { "", "# Backlog", "", "- [ ] later" }))
end

test("a task [e] added to Current while the buffer has edits lands in Current", at_width(200, function()
  local file = e_edit_during_sort(current_with("- [ ] alpha", "- [ ] beta"), function()
    vim.api.nvim_buf_set_lines(0, 8, 9, false, { "- [ ] later, edited" }) -- the Backlog's task
  end, current_with("- [ ] beta", "- [ ] alpha", "- [ ] gamma"))
  finish_sort({ code = 0, stdout = "", stderr = "" })
  eq(buf(), { "# Current", "", "- [-] doing", "- [ ] alpha", "- [ ] beta", "- [ ] gamma", "", "# Backlog", "", "- [ ] later, edited" })
  eq(vim.fn.readfile(file), buf())
  assert(notes[1].msg:find("kept [e]: 0 removed, 1 added", 1, true), notes[1].msg)
  assert(vim.startswith(notes[1].msg, "Current: kept [e]"), notes[1].msg)
  eq(calls[#calls].cmd, { "tn", "todo", "sort", "Current" })
  finish_sort({ code = 0, stdout = "", stderr = "" })
end))

test("[e] edits of Current and of the Backlog each stay in their own section", at_width(200, function()
  local base = { "# Current", "", "- [-] doing", "- [ ] one", "- [ ] two", "", "# Backlog", "", "- [ ] three", "- [ ] four" }
  local sorted =
    { "# Current", "", "- [-] doing", "- [ ] two", "- [ ] one", "- [ ] one b", "", "# Backlog", "", "- [ ] four", "- [ ] three", "- [ ] three b" }
  e_edit_during_sort(base, function()
    vim.api.nvim_buf_set_lines(0, 2, 3, false, { "- [-] doing, edited" })
  end, sorted)
  finish_sort({ code = 0, stdout = "", stderr = "" })
  eq(buf(), {
    "# Current", "", "- [-] doing, edited", "- [ ] one", "- [ ] two", "- [ ] one b", "",
    "# Backlog", "", "- [ ] three", "- [ ] four", "- [ ] three b",
  })
  finish_sort({ code = 0, stdout = "", stderr = "" })
end))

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

-- ---- the three-way merge itself ---------------------------------------------------------------------------------------------

local merge = require("todonauta_merge")

test("merge3: changes that share no line are all applied", function()
  local base = { "a", "b", "c", "d" }
  eq({ merge.merge3(base, { "a", "B", "c", "d" }, { "a", "b", "c", "D" }) }, { { "a", "B", "c", "D" }, 0 })
  -- neighbours are not a clash: two adjacent tasks changed, one on each side
  eq({ merge.merge3(base, { "a", "B", "c", "d" }, { "a", "b", "C", "d" }) }, { { "a", "B", "C", "d" }, 0 })
end)

test("merge3: one side unchanged, or both the same, gives the other", function()
  local base = { "a", "b" }
  eq({ merge.merge3(base, base, { "a", "x" }) }, { { "a", "x" }, 0 })
  eq({ merge.merge3(base, { "a", "x" }, base) }, { { "a", "x" }, 0 })
  eq({ merge.merge3(base, { "a", "x" }, { "a", "x" }) }, { { "a", "x" }, 0 })
end)

test("merge3: the same lines changed on both sides keep both versions, ours first, and count one clash", function()
  eq({ merge.merge3({ "a", "b", "c" }, { "a", "mine", "c" }, { "a", "theirs", "c" }) }, { { "a", "mine", "theirs", "c" }, 1 })
  -- one side drops what the other edits: the edit stays, so nothing is lost
  eq({ merge.merge3({ "a", "b", "c" }, { "a", "b2", "c" }, { "a", "c" }) }, { { "a", "b2", "c" }, 1 })
end)

test("merge3: two insertions at the same place are both kept and are no clash; equal ones are one", function()
  eq({ merge.merge3({ "a", "b" }, { "a", "x", "b" }, { "a", "y", "b" }) }, { { "a", "x", "y", "b" }, 0 })
  eq({ merge.merge3({ "a", "b" }, { "a", "x", "b" }, { "a", "x", "b" }) }, { { "a", "x", "b" }, 0 })
end)

test("map_row: a row moves with the changes above it, and a changed row goes to the start of its replacement", function()
  eq(merge.map_row({ "a", "b", "c" }, { "a", "c" }, 3), 2, "a line above was dropped")
  eq(merge.map_row({ "a", "b", "c" }, { "x", "a", "b", "c" }, 2), 3, "a line above was added")
  eq(merge.map_row({ "a", "b", "c" }, { "a", "b1", "b2", "c" }, 2), 2, "its own line was changed")
  eq(merge.map_row({ "a" }, {}, 1), 1, "never below the first row")
end)

-- ---- the real `tn todo` -------------------------------------------------------------------------------------------------

-- A sorter that reverses what it is given and logs how it was called; the waiting one holds until `go` exists, the user still
-- comparing pairs. The editing one is the `[e]` key used: it drops `b: one` and adds `e: new` (once: it runs twice).
local HOME = assert(os.getenv("HOME"))
local function make_sorter(name, waits, edits)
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
    edits and "lines = [line for line in lines if 'b: one' not in line]" or "pass",
    edits and "lines += [] if '- [ ] e: new' in lines else ['- [ ] e: new']" or "pass",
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

test("real tn todo: a configured sorter ranks Current as well as the Backlog, each in its own section", function()
  real()
  local sorter = make_sorter("my-sorter", false)
  configure(sorter)
  local _, file = project({
    "# Current", "", "- [ ] f: first", "- [ ] g: second", "", "# Backlog", "", "- [ ] b: one", "- [ ] c: two", "",
  })
  eq(today.sections_to_sort(0), { "Current", "Backlog" })
  eq(today.today(), true)
  wait_for(function()
    return sorted_notes() ~= nil
  end, "the sort to end")
  eq(sorted_notes().msg, "Current and Backlog sorted")
  local lines = vim.fn.readfile(file)
  eq(vim.list_slice(lines, 3, 4), { "- [ ] g: second", "- [ ] f: first" }, "Current was ranked")
  eq(vim.list_slice(lines, 8, 9), { "- [ ] c: two", "- [ ] b: one" }, "the Backlog was ranked")
  eq(lines[1] .. lines[6], "# Current# Backlog", "no task crossed a heading")
  eq(vim.list_slice(buf(), 3, 4), { "- [ ] g: second", "- [ ] f: first" }, "the buffer was reloaded")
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

test("real tn todo: a sort started from a shell stops `,mtt` before it saves or imports, and the list is free when that sort ends", function()
  real()
  local sorter = make_sorter("shell-sorter", true)
  configure(sorter)
  vim.fn.delete(HOME .. "/go")
  vim.fn.delete(sorter .. ".log")
  local dir, file = project({ "# Backlog", "", "- [ ] b: one", "- [ ] c: two", "" })
  -- started outside this nvim: it leaves no pid file of the plugin's, only `tn`'s own lock
  local sort = vim.system({ PY, "-m", "todonauta", "todo", "sort" }, { cwd = dir, text = true })
  wait_for(function()
    return vim.uv.fs_stat(sorter .. ".log") ~= nil
  end, "the sorter to start")
  eq(vim.fn.glob(today.lock_dir .. "/*", false, true), {}, "the plugin's pid file knows nothing of it")
  vim.fn.mkdir(dir .. "/todo.d", "p")
  vim.fn.writefile({ "- [ ] e: queued meanwhile" }, dir .. "/todo.d/queue.md")
  vim.api.nvim_buf_set_lines(0, -1, -1, false, { "- [ ] f: typed, not saved" })
  local before = vim.fn.readfile(file)
  notes = {}
  eq(today.today(), false)
  eq(#notes, 1, vim.inspect(messages()))
  eq(notes[1].level, vim.log.levels.WARN)
  assert(notes[1].msg:find(("is running (pid %d)"):format(sort.pid), 1, true), notes[1].msg)
  assert(notes[1].msg:find("^,mtt did nothing: another sort of .*TODO%.md is running"), notes[1].msg)
  eq(vim.fn.readfile(file), before, "nothing was saved")
  eq(vim.bo.modified, true, "the edit stays in the buffer")
  eq(vim.fn.filereadable(dir .. "/todo.d/queue.md"), 1, "the inbox was not imported")
  -- the sort ends: the lock goes with it, and `,mtt` runs
  vim.fn.writefile({}, HOME .. "/go")
  local done = sort:wait(30000)
  eq(done.code, 0, done.stderr)
  vim.cmd("silent edit!")
  notes = {}
  eq(today.today(), true, vim.inspect(messages()))
  assert(notes[1].msg:find("imported 1 task(s) from todo.d/", 1, true), notes[1].msg)
  wait_for(function()
    return sorted_notes() ~= nil
  end, "the sort of `,mtt` to end")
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

test("real tn todo: the sorter's [e] edit and the unsaved edits both land, and the sort runs again on them", function()
  real()
  local sorter = make_sorter("editing-sorter", true, true)
  configure(sorter)
  vim.fn.delete(HOME .. "/go")
  vim.fn.delete(sorter .. ".log")
  local _, file = project({ "# Backlog", "", "- [ ] b: one", "- [ ] c: two", "- [ ] d: three", "" })
  eq(today.today(), true)
  wait_for(function()
    return vim.uv.fs_stat(sorter .. ".log") ~= nil
  end, "the sorter to start")
  set_task(4, "c: two, edited") -- unsaved, while the user compares
  vim.fn.writefile({}, HOME .. "/go")
  wait_for(function()
    return sorted_notes() ~= nil and sorted_notes().msg == "Backlog sorted"
  end, "the second sort to end")
  local kept = vim.iter(notes):find(function(n)
    return n.msg:find("kept [e]:", 1, true)
  end)
  assert(kept, vim.inspect(messages()))
  eq(
    kept.msg,
    "Backlog: kept [e]: 1 removed, 1 added; edits made while it was sorted, sorting again (the comparisons are cached) | removed: b: one | added: e: new"
  )
  -- what the second sort ranked: the list with the [e] edit and the buffer's edit in it, reversed
  eq(vim.list_slice(vim.fn.readfile(file), 3, 5), { "- [ ] d: three", "- [ ] c: two, edited", "- [ ] e: new" })
  eq(#vim.fn.readfile(sorter .. ".log"), 2, "the sorter ran twice")
  eq(buf(), vim.fn.readfile(file))
  eq(vim.bo.modified, false)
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
