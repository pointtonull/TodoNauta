-- The mark and move keys of `todonauta_keys` (ADR-068), driven for real on a project's TODO.md: every key on the shapes the
-- project lists come in (tasks of every status, only done tasks, nothing at all, nothing after "# Backlog", dated snapshots
-- below the list, tasks with and without a "label: " prefix, the front matter `tn todo init` writes).
--
-- Run by tests/test_nvim_keys.py, which names the folders below; by hand, from the repo root:
--   TN_NVIM_DIR=$PWD/src/todonauta/nvim nvim --headless --clean -l tests/nvim_todo_keys_spec.lua
--
-- Safety: only files in a temp folder are touched. vim-repeat is replaced by a stand-in that records what `repeat#set` was
-- given and replays it as vim-repeat does (only while the buffer's changedtick is the one it saw), and `todo_merge`, the
-- module the plugin asks to sync a list with its file (optional), by a fake that treats the file as the truth. Starting a
-- process while a key runs is an error: the keys start none.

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
vim.opt.rtp:append(NVIM_DIR)
vim.cmd("filetype plugin on")

-- ---- stand-ins ------------------------------------------------------------------------------------------------------

-- vim-repeat's contract: `repeat#set(seq)` remembers the keys and the buffer's tick; `.` replays them only at that tick. An
-- autoload function must live in a file of its own name, so the stand-in is autoload/repeat.vim of a folder on the rtp.
local stub_rtp = vim.fn.tempname()
local function define_repeat()
  vim.fn.mkdir(stub_rtp .. "/autoload", "p")
  vim.fn.writefile({
    "function! repeat#set(seq, ...)",
    "  let g:repeat_seq = a:seq",
    "  let g:repeat_tick = b:changedtick",
    "endfunction",
  }, stub_rtp .. "/autoload/repeat.vim")
  vim.opt.rtp:append(stub_rtp)
  -- sourced by hand: vim loads an autoload script once, and not again after `delfunction`
  vim.cmd("source " .. vim.fn.fnameescape(stub_rtp .. "/autoload/repeat.vim"))
end
local function remove_repeat()
  if vim.fn.exists("*repeat#set") == 1 then
    vim.cmd("delfunction repeat#set")
  end
  vim.opt.rtp:remove(stub_rtp)
  vim.fn.delete(stub_rtp, "rf")
end
define_repeat()

--- `.` as vim-repeat's own mapping does it.
local function dot()
  if vim.g.repeat_seq and vim.g.repeat_tick == vim.b.changedtick then
    vim.cmd("normal " .. vim.g.repeat_seq)
  else
    vim.cmd("normal! .")
  end
end

-- what the user would have been told
local notes = {}
vim.notify = function(msg, level)
  table.insert(notes, { msg = msg, level = level })
end

-- no process while a key runs
local spawned, armed = {}, false
local function trap(owner, name)
  local original = owner[name]
  owner[name] = function(...)
    if armed then
      table.insert(spawned, name)
    end
    return original(...)
  end
end
trap(vim, "system")
trap(vim.fn, "system")
trap(vim.fn, "jobstart")
trap(vim.uv, "spawn")
trap(io, "popen")
trap(os, "execute")

local keys = require("todonauta_keys")
keys.setup()

local root = vim.fn.tempname()
vim.fn.mkdir(root, "p")

-- ---- shapes ---------------------------------------------------------------------------------------------------------

local SHAPES = {
  -- every status, [f] among the done, a task in progress first
  mixed = {
    "# Current", "",
    "- [-] doing", "- [ ] open one", "- [ ] open two", "- [f] dropped", "- [x] done",
    "", "# Backlog", "",
    "- [ ] later one", "- [ ] later two", "- [f] never",
  },
  -- Current holds only done tasks
  only_done = {
    "# Current", "", "- [x] done one", "- [x] done two", "", "# Backlog", "", "- [ ] assure format",
  },
  -- the list ends at the "# Backlog" heading
  nothing_after_backlog = {
    "# Current", "", "- [ ] one", "- [ ] two", "- [x] done", "", "# Backlog",
  },
  -- nothing at all
  empty = { "# Current", "", "# Backlog" },
  -- dated sections from the old archive
  snapshots = {
    "# Current", "", "- [-] now", "- [ ] next", "- [x] done", "",
    "# Backlog", "", "- [ ] later", "",
    "# Tue 24 Nov 2026 23:08:37 GMT", "", "- [x] old one", "- [ ] stale copy",
  },
  -- the label path convention, next to tasks without any
  labels = {
    "# Current", "", "- [ ] A: B: C: text", "- [ ] A: text", "- [ ] plain text", "", "# Backlog", "", "- [ ] x",
  },
}

-- The same lists opening with the front matter `tn todo init` writes (ADR-003): the keys that address lines must keep it as
-- the first lines and the tasks below it.
local FRONT = { "---", "project: Nauta", "---", "" }
for _, name in ipairs({ "mixed", "snapshots", "only_done" }) do
  SHAPES["fronted_" .. name] = vim.list_extend(vim.deepcopy(FRONT), SHAPES[name])
end

local seq = 0
--- A fresh folder holding `lines` as TODO.md (or `name`), opened in the current window.
local function project(lines, name)
  seq = seq + 1
  local dir = ("%s/p%d"):format(root, seq)
  vim.fn.mkdir(dir, "p")
  local file = dir .. "/" .. (name or "TODO.md")
  vim.fn.writefile(lines, file)
  vim.cmd("silent! %bwipeout!")
  vim.cmd("edit " .. vim.fn.fnameescape(file))
  if file:match("%.md$") then
    assert(vim.bo.filetype:find("markdown", 1, true), "not a markdown buffer: " .. vim.bo.filetype)
  end
  return dir, file
end

local function buf()
  return vim.api.nvim_buf_get_lines(0, 0, -1, false)
end

--- Press `keys` with the cursor on `lnum` (`.` is vim-repeat's); nvim's own error messages are collected.
local function press(lnum, key)
  vim.fn.cursor(lnum, 1)
  -- :messages, not v:errmsg: that one also records the errors of `silent!` calls inside plugins which nobody sees
  vim.cmd("messages clear")
  notes = {}
  armed = true
  local ok, err = pcall(function()
    if key == "." then
      dot()
    else
      vim.cmd("normal " .. key)
    end
  end)
  armed = false
  if not ok then
    error(("%s raised: %s"):format(key, err), 2)
  end
  local shown = vim.api.nvim_exec2("messages", { output = true }).output
  local emsg = shown:match("E%d+:[^\n]*")
  if emsg then
    error(("%s showed an error: %s"):format(key, emsg), 2)
  end
end

--- Space Space with the cursor on `lnum`. `:normal` cannot type it (E471: its argument cannot start with a space), so it
--- goes in as typed keys, through the buffer's map.
local function press_space_space(lnum)
  vim.fn.cursor(lnum, 1)
  vim.cmd("messages clear")
  notes = {}
  armed = true
  vim.api.nvim_feedkeys(vim.keycode("<Space><Space>"), "mx", false)
  armed = false
  local emsg = vim.api.nvim_exec2("messages", { output = true }).output:match("E%d+:[^\n]*")
  if emsg then
    error("<Space><Space> showed an error: " .. emsg, 2)
  end
end

local function tasks(lines)
  local out, section = {}, nil
  for _, line in ipairs(lines) do
    section = line:match("^# (.*)") or section
    local status, text = line:match("^%- %[(.)%] (.*)$")
    if status then
      table.insert(out, { section = section, status = status, text = text })
    end
  end
  return out
end

local function count(list, fn)
  local seen = {}
  for _, item in ipairs(list) do
    local key = fn(item)
    seen[key] = (seen[key] or 0) + 1
  end
  return seen
end

-- ---- the keys that mark a task or move it, on every shape --------------------------------------------------------------

-- key -> status the task ends with (nil: unchanged), section it ends in ("same" or a name)
local MOVERS = {
  -- a marking key takes a Backlog task to Current (every shape has one; ADR-062), the new key does not
  { ",mt-", "-", "Current" },
  { ",mt ", " ", "same" }, -- a real space: `normal` does not read <space>
  { ",mtx", "x", "Current" },
  { ",mtf", "f", "Current" },
  { ",mtw", "w", "Current" },
  { ",mtk", nil, "same" },
  { ",mtj", nil, "same" },
  { ",mtd", nil, "Current" },
  { ",mtb", "b", "Current" },
  { ",mtl", nil, "Backlog" },
}

for shape, lines in pairs(SHAPES) do
  -- the first and the last task of each section
  local picks, seen = {}, {}
  local section
  local first, last = {}, {}
  for i, line in ipairs(lines) do
    section = line:match("^# (.*)") or section
    if line:match("^%- %[.%] ") and section and not section:match("GMT$") then
      first[section] = first[section] or i
      last[section] = i
    end
  end
  for _, s in ipairs({ "Current", "Backlog" }) do
    for _, i in ipairs({ first[s], last[s] }) do
      if i and not seen[i] then
        seen[i] = true
        table.insert(picks, i)
      end
    end
  end

  for _, lnum in ipairs(picks) do
    for _, mover in ipairs(MOVERS) do
      local key, status, section_after = mover[1], mover[2], mover[3]
      test(("%s: %s on line %d (%s)"):format(shape, key, lnum, lines[lnum]), function()
        project(lines)
        local before = buf()
        local was = tasks(before)
        local target = before[lnum]:match("^%- %[.%] (.*)$")
        local was_section
        for _, t in ipairs(was) do
          if t.text == target then
            was_section = t.section
          end
        end
        press(lnum, key)
        local after = buf()
        eq(#after, #before, "line count")
        if before[1] == "---" then
          eq(vim.list_slice(after, 1, #FRONT), FRONT, "the front matter stays the first lines")
        end
        eq(count(tasks(after), function(t) return t.text end), count(was, function(t) return t.text end), "task texts")
        for _, heading in ipairs(before) do
          if heading:match("^# ") then
            eq(vim.tbl_contains(after, heading), true, "heading " .. heading)
          end
        end
        local mine
        for _, t in ipairs(tasks(after)) do
          if t.text == target then
            mine = t
          end
        end
        assert(mine, "the task is gone")
        if status then
          eq(mine.status, status, "status")
        end
        eq(mine.section, section_after == "same" and was_section or section_after, "section")
      end)
    end
  end
end

-- ---- the marks are saved; the file is the list --------------------------------------------------------------------------

for _, case in ipairs({ { ",mtx", "x" }, { ",mtf", "f" }, { ",mtw", "w" }, { ",mt-", "-" }, { ",mtb", "b" }, { ",mt ", " " } }) do
  test(("%s saves the mark where the task is, and starts no process"):format(case[1]), function()
    local _, file = project(SHAPES.mixed)
    press(4, case[1]) -- "- [ ] open one"
    eq(vim.tbl_contains(vim.fn.readfile(file), ("- [%s] open one"):format(case[2])), true, "saved")
    eq(spawned, {}, "no process")
  end)
end

test(",mt<space> turns a line that is no task into one, and the box of any status into a new one", function()
  project({ "# Current", "", "plain words", "- [x] done", "- [f] dropped" })
  press(3, ",mt ")
  press(4, ",mt ")
  press(5, ",mt ")
  eq(buf(), { "# Current", "", "- [ ] plain words", "- [ ] done", "- [ ] dropped" })
end)

test(",mtb marks the task [b] where it is, saves the list", function()
  local _, file = project(SHAPES.mixed)
  press(4, ",mtb") -- "- [ ] open one"
  local want = vim.deepcopy(SHAPES.mixed)
  want[4] = "- [b] open one"
  eq(buf(), want)
  eq(vim.fn.readfile(file), want, "saved")
  eq(vim.api.nvim_get_current_line(), "- [b] open one")
end)

test(",mtb blocks a task in progress, and dot repeats it on another one", function()
  project(SHAPES.mixed)
  press(3, ",mtb") -- "- [-] doing"
  press(5, ".") -- "- [ ] open two"
  eq(vim.list_slice(buf(), 3, 5), { "- [b] doing", "- [ ] open one", "- [b] open two" })
end)

test(",mtl moves a task below the Backlog heading, keeping its status, and dot repeats it", function()
  project({ "# Current", "", "- [b] stuck", "- [ ] open", "- [x] done", "", "# Backlog", "", "- [ ] later" })
  press(3, ",mtl")
  eq(buf(), { "# Current", "", "- [ ] open", "- [x] done", "", "# Backlog", "", "- [b] stuck", "- [ ] later" })
  eq(vim.api.nvim_get_current_line(), "- [ ] open", "the cursor stays for the next one")
  press(vim.fn.line("."), ".")
  eq(buf(), { "# Current", "", "- [x] done", "", "# Backlog", "", "- [ ] open", "- [b] stuck", "- [ ] later" })
end)

test(",mtk and ,mtj send a task to the top and the bottom of its paragraph, and dot repeats them", function()
  project({ "# Current", "", "- [ ] a", "- [ ] b", "- [ ] c", "", "# Backlog" })
  press(4, ",mtk")
  eq(vim.list_slice(buf(), 3, 5), { "- [ ] b", "- [ ] a", "- [ ] c" })
  press(3, ",mtj")
  eq(vim.list_slice(buf(), 3, 5), { "- [ ] a", "- [ ] c", "- [ ] b" })
  press(3, ".")
  eq(vim.list_slice(buf(), 3, 5), { "- [ ] c", "- [ ] b", "- [ ] a" })
end)

-- ---- ,mtd: the task goes to the bottom of Current --------------------------------------------------------------------------

-- The bottom is after the last unfinished task: the finished ones ([x] [f] [m] [w]) sink below it, as the marking keys leave
-- them and `tn todo add --current` places a new task.

test(",mtd puts a Backlog task last among the unfinished of Current, the cursor on the next Backlog task", function()
  project(SHAPES.mixed)
  press(11, ",mtd") -- "- [ ] later one"
  eq(buf(), {
    "# Current", "",
    "- [-] doing", "- [ ] open one", "- [ ] open two", "- [ ] later one", "- [f] dropped", "- [x] done",
    "", "# Backlog", "",
    "- [ ] later two", "- [f] never",
  })
  eq(vim.api.nvim_get_current_line(), "- [ ] later two", "the next Backlog task")
end)

test(",mtd on a task inside Current sends it to the bottom, and the cursor stays on the task that followed", function()
  project(SHAPES.mixed)
  press(4, ",mtd") -- "- [ ] open one"
  eq(vim.list_slice(buf(), 1, 8), {
    "# Current", "", "- [-] doing", "- [ ] open two", "- [ ] open one", "- [f] dropped", "- [x] done", "",
  })
  eq(vim.api.nvim_get_current_line(), "- [ ] open two", "no task is skipped")
end)

test(",mtd on the last unfinished task of Current changes nothing", function()
  project(SHAPES.mixed)
  local before = buf()
  press(5, ",mtd") -- "- [ ] open two"
  eq(buf(), before)
end)

test(",mtd with dot repeat queues Backlog tasks in the order they were picked", function()
  project(SHAPES.mixed)
  press(11, ",mtd")
  press(vim.fn.line("."), ".") -- the cursor is on "- [ ] later two"
  eq(vim.list_slice(buf(), 3, 9), {
    "- [-] doing", "- [ ] open one", "- [ ] open two", "- [ ] later one", "- [ ] later two", "- [f] dropped", "- [x] done",
  })
  eq(vim.list_slice(buf(), 10, 13), { "", "# Backlog", "", "- [f] never" })
end)

test(",mtd repeated with `.` rotates the open tasks, the cursor following", function()
  project({ "# Current", "", "- [ ] a", "- [ ] b", "- [ ] c", "- [ ] d", "", "# Backlog" })
  press(3, ",mtd") -- "a" goes last, the cursor is on "b"
  press(vim.fn.line("."), ".")
  eq(vim.list_slice(buf(), 3, 6), { "- [ ] c", "- [ ] d", "- [ ] a", "- [ ] b" })
  eq(vim.fn.getline("."), "- [ ] c")
end)

test(",mtd with no task in Current puts it under the blank line below the heading, a blank line above Backlog", function()
  project({ "# Current", "", "# Backlog", "", "- [ ] later", "- [ ] later two" })
  press(5, ",mtd")
  eq(buf(), { "# Current", "", "- [ ] later", "", "# Backlog", "", "- [ ] later two" })
  eq(vim.api.nvim_get_current_line(), "- [ ] later two", "the next Backlog task, one line further for the blank")
end)

test(",mtd puts back the blank line a Current whose last task touches # Backlog was missing", function()
  project({ "# Current", "", "- [ ] a", "# Backlog", "", "- [ ] b", "- [ ] c" })
  press(6, ",mtd")
  eq(buf(), { "# Current", "", "- [ ] a", "- [ ] b", "", "# Backlog", "", "- [ ] c" })
  eq(vim.api.nvim_get_current_line(), "- [ ] c", "the next Backlog task")
end)

test(",mtd puts the blank line under the last task of Current, a finished one sunk below the moved task", function()
  project({ "# Current", "", "- [ ] a", "- [x] done", "# Backlog", "", "- [ ] b" })
  press(7, ",mtd")
  eq(buf(), { "# Current", "", "- [ ] a", "- [ ] b", "- [x] done", "", "# Backlog", "" })
end)

test(",mtd inside a Current that touches # Backlog adds the blank line, the cursor on the task that followed", function()
  project({ "# Current", "", "- [ ] a", "- [ ] b", "# Backlog" })
  press(3, ",mtd")
  eq(buf(), { "# Current", "", "- [ ] b", "- [ ] a", "", "# Backlog" })
  eq(vim.fn.line("."), 3, "the cursor stays on the task that followed")
end)

test(",mtd adds no blank line when Current ends the file, and leaves the other sections' spacing alone", function()
  project({ "# Backlog", "", "- [ ] b", "", "# Current", "", "- [ ] a" })
  press(3, ",mtd")
  eq(buf(), { "# Backlog", "", "", "# Current", "", "- [ ] a", "- [ ] b" })
  project({ "# Current", "", "- [ ] a", "", "# Backlog", "", "- [ ] b", "# Sat 05 Dec 2026", "", "- [x] old" })
  press(7, ",mtd")
  eq(buf(), { "# Current", "", "- [ ] a", "- [ ] b", "", "# Backlog", "", "# Sat 05 Dec 2026", "", "- [x] old" })
end)

test(",mtd: one u undoes the move and the blank line together", function()
  local before = { "# Current", "", "# Backlog", "", "- [ ] later", "- [ ] later two" }
  project(before)
  press(5, ",mtd")
  eq(#buf(), #before + 1, "the blank line went in")
  press(vim.fn.line("."), "u")
  eq(buf(), before)
end)

test(",mtd with a blank line added still repeats with `.`", function()
  project({ "# Current", "", "# Backlog", "", "- [ ] later", "- [ ] later two" })
  press(5, ",mtd")
  press(vim.fn.line("."), ".") -- the cursor is on "- [ ] later two"
  eq(buf(), { "# Current", "", "- [ ] later", "- [ ] later two", "", "# Backlog", "" })
end)

test(",mtd with only finished tasks in Current puts it above them", function()
  project({ "# Current", "", "- [x] done one", "- [f] dropped", "", "# Backlog", "", "- [ ] later" })
  press(8, ",mtd")
  eq(buf(), { "# Current", "", "- [ ] later", "- [x] done one", "- [f] dropped", "", "# Backlog", "" })
end)

test(",mtd stays above the dated snapshots and finds Current when it is not the first heading", function()
  project(SHAPES.snapshots)
  press(9, ",mtd") -- "- [ ] later"
  eq(vim.list_slice(buf(), 3, 7), { "- [-] now", "- [ ] next", "- [ ] later", "- [x] done", "" })
  eq(buf()[#buf()], "- [ ] stale copy")
  project({ "intro", "", "# Current", "", "- [ ] a", "", "# Backlog", "", "- [ ] b" })
  press(9, ",mtd")
  eq(buf(), { "intro", "", "# Current", "", "- [ ] a", "- [ ] b", "", "# Backlog", "" })
end)

test(",mtd goes above a won't-do task, which sinks with the finished ones", function()
  project({ "# Current", "", "- [ ] open", "- [w] never", "- [x] done", "", "# Backlog", "", "- [ ] later" })
  press(9, ",mtd")
  eq(buf(), { "# Current", "", "- [ ] open", "- [ ] later", "- [w] never", "- [x] done", "", "# Backlog", "" })
  -- and a Current with nothing but a won't-do task: under the heading's blank line, above it
  project({ "# Current", "", "- [w] never", "", "# Backlog", "", "- [ ] later" })
  press(7, ",mtd")
  eq(buf(), { "# Current", "", "- [ ] later", "- [w] never", "", "# Backlog", "" })
end)

test(",mtd counts a blocked [b] task as open, and a moved [m] stub as finished", function()
  project({ "# Current", "", "- [b] stuck", "- [ ] open", "- [m] stub", "- [x] done", "", "# Backlog", "", "- [ ] later" })
  press(4, ",mtd") -- the last open task already
  eq(vim.list_slice(buf(), 3, 6), { "- [b] stuck", "- [ ] open", "- [m] stub", "- [x] done" })
  press(3, ",mtd")
  eq(vim.list_slice(buf(), 3, 6), { "- [ ] open", "- [b] stuck", "- [m] stub", "- [x] done" })
end)

test(",mtd on a file with no `# Current` heading warns and moves nothing", function()
  project({ "# Notes", "", "- [ ] one", "- [ ] two" }, "notes.md")
  local before = buf()
  press(3, ",mtd")
  eq(buf(), before)
  eq(#notes, 1, "it says why")
  assert(notes[1].msg:find("# Current", 1, true), notes[1].msg)
end)

-- Every task of the live list, on every shape (plain and fronted), from Current or from Backlog: it ends in Current with no
-- open task below it (so it is the last open task when it is one itself).
local function current_section(lines)
  local out, inside = {}, false
  for _, line in ipairs(lines) do
    if line:match("^# ") then
      inside = line == "# Current"
    elseif inside then
      table.insert(out, line)
    end
  end
  return out
end

for shape, lines in pairs(SHAPES) do
  local section
  for lnum, line in ipairs(lines) do
    section = line:match("^# (.*)") or section
    if line:match("^%- %[.%] ") and (section == "Current" or section == "Backlog") then
      test(("%s: ,mtd on line %d (%s) leaves no open task of Current below it"):format(shape, lnum, line), function()
        project(lines)
        press(lnum, ",mtd")
        local current = current_section(buf())
        local at = vim.fn.index(current, line)
        assert(at >= 0, "the task is not in Current")
        for i = at + 2, #current do
          assert(not current[i]:match("^%- %[[ %-b]%] "), "an open task is below it: " .. current[i])
        end
      end)
    end
  end
end

-- what `tn todo fmt` would write is what ,mtd leaves: a task of Current, a task of Backlog; a task into an empty Current and
-- into one that touches # Backlog, where fmt puts the blank line above the heading that ,mtd must have put there too
if os.getenv("TN_TODO") then
  test(",mtd leaves the list as the real `tn todo fmt` would write it", function()
    for _, case in ipairs({
      { SHAPES.mixed, 4 },
      { SHAPES.mixed, 11 },
      { { "# Current", "", "# Backlog", "", "- [ ] later", "- [ ] later two" }, 5 },
      { { "# Current", "", "- [ ] a", "# Backlog", "", "- [ ] b", "- [ ] c" }, 6 },
    }) do
      local lines, lnum = case[1], case[2]
      local dir, file = project(lines)
      press(lnum, ",mtd")
      vim.cmd("silent write")
      local written = vim.fn.readfile(file)
      local out = vim.fn.system("cd " .. vim.fn.shellescape(dir) .. " && " .. os.getenv("TN_TODO") .. " fmt 2>&1")
      eq(vim.v.shell_error, 0, "tn todo fmt: " .. out)
      eq(vim.fn.readfile(file), written, ("fmt changed something after ,mtd on line %d of %s"):format(lnum, lines[3]))
    end
  end)
end

-- ---- the pure functions that read a list ---------------------------------------------------------------------------------

-- ---- Visual ,mtd: the selected tasks go to the bottom of Current, in their order ------------------------------------------------

test("Visual ,mtd sends the selected Backlog tasks below the last open task of Current, in order, the cursor on the next one", function()
  project(SHAPES.mixed)
  press(11, "Vj,mtd") -- "- [ ] later one", "- [ ] later two"
  eq(buf(), {
    "# Current", "",
    "- [-] doing", "- [ ] open one", "- [ ] open two", "- [ ] later one", "- [ ] later two", "- [f] dropped", "- [x] done",
    "", "# Backlog", "",
    "- [f] never",
  })
  eq(vim.api.nvim_get_current_line(), "- [f] never", "the line that followed the selection")
  eq(vim.fn.mode(), "n", "Visual mode is left")
  eq(spawned, {}, "no process")
end)

test("Visual ,mtd is one change: a single u takes every task back", function()
  local _, file = project(SHAPES.mixed)
  press(11, "Vj,mtd")
  eq(vim.fn.readfile(file), SHAPES.mixed, "nothing was saved")
  vim.cmd("normal! u")
  eq(buf(), SHAPES.mixed)
end)

test("Visual ,mtd moves only the tasks of the selection: its blank lines and headings stay, and so do the finished tasks of Current", function()
  project(SHAPES.mixed)
  press(5, "V6j,mtd") -- from "- [ ] open two" down to "- [ ] later one": [f] dropped, [x] done, a blank line and # Backlog among them
  eq(buf(), {
    "# Current", "",
    "- [-] doing", "- [ ] open one", "- [ ] open two", "- [ ] later one", "- [f] dropped", "- [x] done",
    "", "# Backlog", "",
    "- [ ] later two", "- [f] never",
  })
  eq(vim.api.nvim_get_current_line(), "- [ ] later two")
end)

test("Visual ,mtd puts a finished task of Backlog below the last task of Current, after the open ones that came with it", function()
  project(SHAPES.mixed)
  press(12, "Vj,mtd") -- "- [ ] later two", "- [f] never": the last lines of the file
  eq(vim.list_slice(buf(), 3, 9), {
    "- [-] doing", "- [ ] open one", "- [ ] open two", "- [ ] later two", "- [f] dropped", "- [x] done", "- [f] never",
  })
  eq(vim.api.nvim_get_current_line(), "- [f] never", "nothing followed the selection: the last task moved")
end)

test("Visual ,mtd takes the selected tasks of Current to the bottom too, as the Normal key does", function()
  project(SHAPES.mixed)
  press(3, "Vj,mtd") -- "- [-] doing", "- [ ] open one"
  eq(vim.list_slice(buf(), 3, 8), { "- [ ] open two", "- [-] doing", "- [ ] open one", "- [f] dropped", "- [x] done", "" })
  eq(vim.api.nvim_get_current_line(), "- [ ] open two", "the line that followed the selection")
end)

test("Visual ,mtd on tasks that are the last open ones of Current already changes nothing", function()
  project(SHAPES.mixed)
  local before = buf()
  press(4, "Vj,mtd") -- "- [ ] open one", "- [ ] open two"
  eq(buf(), before)
  eq(vim.bo.modified, false)
end)

test("Visual ,mtd with no task in the selection says so and moves nothing", function()
  project(SHAPES.mixed)
  press(8, "Vj,mtd") -- the blank line and "# Backlog"
  eq(buf(), SHAPES.mixed)
  eq(notes, { { msg = "no task of the list in the selection", level = vim.log.levels.INFO } })
end)

test("Visual ,mtd leaves the tasks of a dated snapshot where they are", function()
  project(SHAPES.snapshots)
  press(9, "V4j,mtd") -- "- [ ] later", the blank line, the snapshot heading, its blank line, "- [x] old one"
  eq(vim.list_slice(buf(), 3, 6), { "- [-] now", "- [ ] next", "- [ ] later", "- [x] done" })
  eq(vim.list_slice(buf(), 11, 15), { "# Tue 24 Nov 2026 23:08:37 GMT", "", "- [x] old one", "- [ ] stale copy" }, "the snapshot is untouched")
end)

test("Visual ,mtd in a file with no `# Current` heading warns and moves nothing", function()
  project({ "# Notes", "", "- [ ] one", "- [ ] two" }, "notes.md")
  press(3, "Vj,mtd")
  eq(buf(), { "# Notes", "", "- [ ] one", "- [ ] two" })
  eq(notes, { { msg = "no `# Current` heading in this file", level = vim.log.levels.WARN } })
end)

test("Visual ,mtd puts the blank line above # Backlog back, as the Normal key does, and the cursor follows the line that followed", function()
  project({ "# Current", "- [ ] a", "# Backlog", "", "- [ ] b", "- [ ] c", "- [ ] d" })
  press(5, "Vj,mtd") -- b and c into a Current that touches # Backlog
  eq(buf(), { "# Current", "- [ ] a", "- [ ] b", "- [ ] c", "", "# Backlog", "", "- [ ] d" })
  eq(vim.api.nvim_get_current_line(), "- [ ] d")
end)

test("Visual ,mtd into an empty Current puts the tasks under its blank line", function()
  project(SHAPES.empty)
  vim.api.nvim_buf_set_lines(0, 3, 3, false, { "", "- [ ] one", "- [ ] two" })
  press(5, "Vj,mtd")
  eq(buf(), { "# Current", "", "- [ ] one", "- [ ] two", "", "# Backlog", "" })
end)

test("Visual ,mtd selected from the bottom up (or by characters, or by block) takes the same lines", function()
  for _, select in ipairs({ "Vk", "vk", vim.keycode("<C-v>") .. "k" }) do
    project(SHAPES.mixed)
    vim.fn.cursor(12, 1)
    vim.cmd("normal " .. select .. ",mtd") -- lines 11 and 12, "later one" and "later two"
    eq(vim.list_slice(buf(), 6, 7), { "- [ ] later one", "- [ ] later two" }, vim.inspect(select))
  end
end)

test("Visual ,mtd in a response form refuses and moves nothing", function()
  local form = { "# Questions", "", "## 1. Which? (any)", "", "- [ ] a", "- [ ] b", "", "# Current", "", "- [ ] c" }
  project(form, "form.md")
  press(5, "Vj,mtd")
  eq(buf(), form)
  assert(notes[1] and notes[1].msg:find("a response form", 1, true), vim.inspect(notes))
end)

test("Visual ,mtd sets no repeat, so `.` replays nothing of it", function()
  project(SHAPES.mixed)
  vim.g.repeat_seq = "before"
  press(11, "Vj,mtd")
  eq(vim.g.repeat_seq, "before")
end)

test("send_to_current", function()
  local send = keys.send_to_current
  local list = { "# Current", "", "- [ ] a", "- [x] z", "", "# Backlog", "", "- [ ] b", "- [ ] c", "- [ ] d" }
  local out, cursor, n = send(list, 8, 9)
  eq(out, { "# Current", "", "- [ ] a", "- [ ] b", "- [ ] c", "- [x] z", "", "# Backlog", "", "- [ ] d" })
  eq({ cursor, n }, { 10, 2 })
  out, cursor, n = send(list, 9, 10)
  eq(out, { "# Current", "", "- [ ] a", "- [ ] c", "- [ ] d", "- [x] z", "", "# Backlog", "", "- [ ] b" })
  eq({ cursor, n }, { 5, 2 }, "nothing followed the selection: the cursor goes to the last task moved")
  out, cursor, n = send(list, 5, 7)
  eq({ out, n }, { list, 0 }, "no task in it: the same lines")
  eq(send({ "# Backlog", "- [ ] b" }, 2, 2), nil, "no # Current")
  out = send(list, 3, 3)
  eq(out, list, "the last open task of Current already")
  -- a finished task of Backlog goes below Current's last task, after the open ones; one of Current stays
  local mixed = { "# Current", "", "- [ ] a", "- [x] z", "", "# Backlog", "", "- [x] w", "- [ ] b", "- [f] f" }
  out, cursor, n = send(mixed, 4, 10)
  eq(out, { "# Current", "", "- [ ] a", "- [ ] b", "- [x] z", "- [x] w", "- [f] f", "", "# Backlog", "" })
  eq({ cursor, n }, { 7, 3 }, "z stays: three tasks of Backlog moved, nothing followed, the last one moved")
end)

test("current_unspaced_end", function()
  local unspaced = keys.current_unspaced_end
  eq(unspaced({ "# Current", "", "- [ ] a", "# Backlog" }), 3)
  eq(unspaced({ "# Current", "", "- [ ] a", "- [x] b", "# Backlog" }), 4, "a finished task can be the last line")
  eq(unspaced({ "# Current", "", "- [ ] a", "", "# Backlog" }), nil, "the blank is there")
  eq(unspaced({ "# Current", "", "# Backlog" }), nil, "an empty Current")
  eq(unspaced({ "# Current", "# Backlog" }), nil, "nothing under the heading")
  eq(unspaced({ "# Backlog", "- [ ] b", "# Current", "", "- [ ] a" }), nil, "Current ends the file")
  eq(unspaced({ "# Backlog", "- [ ] b", "# Sat 05 Dec 2026" }), nil, "no # Current")
  eq(unspaced({ "intro", "", "# Current", "- [ ] a", "# Backlog", "- [ ] b", "# Sat" }), 4, "only Current's end")
end)

test("current_bottom", function()
  local bottom = keys.current_bottom
  eq(bottom({ "# Current", "", "- [ ] a", "", "# Backlog" }), 3)
  eq(bottom({ "# Current", "- [ ] a", "- [ ] b", "# Backlog" }), 3)
  eq(bottom({ "# Current", "", "# Backlog" }), 2)
  eq(bottom({ "# Current" }), 1)
  eq(bottom({ "# Current", "", "", "# Backlog" }), 2)
  eq(bottom({ "# Current", "", "- [ ] a", "", "" }), 3, "the blank lines that end the file are not the bottom")
  eq(bottom({ "# Current", "", "- [ ] a", "- [x] b", "- [f] c", "- [m] d", "" }), 3, "finished tasks sink below it")
  eq(bottom({ "# Current", "", "- [x] a", "- [ ] b" }), 4, "a finished task above an unfinished one")
  eq(bottom({ "# Current", "", "- [ ] a", "- [b] b", "- [x] c" }), 4, "a blocked task is unfinished")
  eq(bottom({ "# Current", "", "- [ ] a", "- [-] b", "- [w] c" }), 4, "a won't-do task is finished")
  eq(bottom({ "# Current", "", "- [w] a", "" }), 2, "only a won't-do task: under the heading's blank line")
  eq(bottom({ "# Current", "", "- [x] a", "" }), 2, "no unfinished task: under the heading's blank line")
  eq(bottom({ "# Backlog", "- [ ] a" }), nil)
  -- finished: where a finished task goes, below every task of Current
  eq(bottom({ "# Current", "", "- [ ] a", "- [x] b", "- [w] c", "", "# Backlog", "- [ ] d" }, true), 5)
  eq(bottom({ "# Current", "", "- [x] a", "- [ ] b", "" }, true), 4, "the last task, whatever its status")
  eq(bottom({ "# Current", "", "# Backlog", "- [ ] d" }, true), 2, "no task: under the heading's blank line")
  eq(bottom({ "# Backlog", "- [ ] a" }, true), nil)
end)

test("current_top", function()
  local top = keys.current_top
  eq(top({ "# Current", "", "- [ ] a", "", "# Backlog" }), 2, "the blank line under the heading")
  eq(top({ "# Current", "- [ ] a", "# Backlog" }), 1, "no blank line: the heading")
  eq(top({ "# Current" }), 1, "the heading ends the file")
  eq(top({ "---", "project: X", "---", "", "# Current", "", "# Backlog" }), 6, "below the front matter")
  eq(top({ "# Backlog", "- [ ] b", "", "# Current", "", "- [ ] a" }), 5, "Current below Backlog")
  eq(top({ "# Backlog", "- [ ] a" }), nil, "no # Current")
end)

test("live_section", function()
  local live_section = keys.live_section
  local lines = {
    "---", "project: X", "---", "", "# Current", "", "- [ ] a", "", "# Backlog  ", "- [ ] b",
    "# Sat 05 Dec 2026", "- [x] c", "# Backlog", "- [ ] d",
  }
  eq(live_section(lines, 2), nil, "above the first heading")
  eq(live_section(lines, 7), "Current")
  eq(live_section(lines, 9), "Backlog", "a heading is its own section, trailing blanks dropped")
  eq(live_section(lines, 10), "Backlog")
  eq(live_section(lines, 12), nil, "a dated section is not the list")
  eq(live_section(lines, 14), nil, "nor a # Backlog under a dated heading")
  eq(live_section({ "# Backlog", "- [ ] b", "# Current", "- [ ] a" }, 2), "Backlog", "Backlog above Current")
end)

-- ---- ,mtw ,mtx ,mtf ,mt- ,mtb on a Backlog task: into Current (ADR-062) ----------------------------------------------------

-- [x] [f] and [w] go below the last task of Current, with the finished ones; [-] on top of Current, where `tn todo start`
-- puts it; [b] below the last unfinished task, where ,mtd puts one. `L` stands for the task's line.
local BACKLOG_MARKS = {
  {
    key = ",mtx", mark = "x",
    mixed = { "- [-] doing", "- [ ] open one", "- [ ] open two", "- [f] dropped", "- [x] done", "L" },
    repeated = { "- [-] doing", "- [ ] open one", "- [ ] open two", "- [f] dropped", "- [x] done", "- [x] later one", "- [x] later two" },
    touching = { "- [ ] a", "- [x] done", "L" },
    above = { "- [ ] a", "L" },
    no_current = { "- [ ] a", "- [x] c", "L" }, -- sunk in its paragraph
    snapshot = { "- [ ] older", "L" },
  },
  {
    key = ",mtf", mark = "f",
    mixed = { "- [-] doing", "- [ ] open one", "- [ ] open two", "- [f] dropped", "- [x] done", "L" },
    repeated = { "- [-] doing", "- [ ] open one", "- [ ] open two", "- [f] dropped", "- [x] done", "- [f] later one", "- [f] later two" },
    touching = { "- [ ] a", "- [x] done", "L" },
    above = { "- [ ] a", "L" },
    no_current = { "- [ ] a", "- [x] c", "L" },
    snapshot = { "- [ ] older", "L" },
  },
  {
    key = ",mtw", mark = "w",
    mixed = { "- [-] doing", "- [ ] open one", "- [ ] open two", "- [f] dropped", "- [x] done", "L" },
    repeated = { "- [-] doing", "- [ ] open one", "- [ ] open two", "- [f] dropped", "- [x] done", "- [w] later one", "- [w] later two" },
    touching = { "- [ ] a", "- [x] done", "L" },
    above = { "- [ ] a", "L" },
    no_current = { "- [ ] a", "- [x] c", "L" },
    snapshot = { "- [ ] older", "L" },
  },
  {
    key = ",mt-", mark = "-",
    mixed = { "L", "- [-] doing", "- [ ] open one", "- [ ] open two", "- [f] dropped", "- [x] done" },
    -- the last one picked on top, as repeated `tn todo start` calls leave them
    repeated = { "- [-] later two", "- [-] later one", "- [-] doing", "- [ ] open one", "- [ ] open two", "- [f] dropped", "- [x] done" },
    touching = { "L", "- [ ] a", "- [x] done" },
    above = { "L", "- [ ] a" },
    no_current = { "L", "- [ ] a", "- [x] c" }, -- on top of its paragraph
    snapshot = { "L", "- [ ] older" },
  },
  {
    key = ",mtb", mark = "b",
    mixed = { "- [-] doing", "- [ ] open one", "- [ ] open two", "L", "- [f] dropped", "- [x] done" },
    repeated = { "- [-] doing", "- [ ] open one", "- [ ] open two", "- [b] later one", "- [b] later two", "- [f] dropped", "- [x] done" },
    touching = { "- [ ] a", "L", "- [x] done" },
    above = { "- [ ] a", "L" },
    no_current = { "- [ ] a", "L", "- [x] c" }, -- in place
    snapshot = { "L", "- [ ] older" },
  },
}

--- `lines` with each "L" replaced by `- [<mark>] <text>`.
local function with_task(lines, mark, text)
  return vim.tbl_map(function(l)
    return l == "L" and ("- [%s] %s"):format(mark, text) or l
  end, lines)
end

for _, c in ipairs(BACKLOG_MARKS) do
  local key, mark = c.key, c.mark

  test(("%s on a Backlog task: [%s] in Current, saved, the cursor on the next Backlog task"):format(key, mark), function()
    local _, file = project(SHAPES.mixed)
    press(11, key) -- "- [ ] later one"
    local want = { "# Current", "" }
    vim.list_extend(want, with_task(c.mixed, mark, "later one"))
    vim.list_extend(want, { "", "# Backlog", "", "- [ ] later two", "- [f] never" })
    eq(buf(), want)
    eq(vim.api.nvim_get_current_line(), "- [ ] later two", "the next Backlog task")
    eq(vim.tbl_contains(vim.fn.readfile(file), ("- [%s] later one"):format(mark)), true, "the mark is saved")
  end)

  test(("%s with dot repeat takes the next Backlog task to Current too"):format(key), function()
    project(SHAPES.mixed)
    press(11, key)
    press(vim.fn.line("."), ".") -- the cursor is on "- [ ] later two"
    local want = { "# Current", "" }
    vim.list_extend(want, c.repeated)
    vim.list_extend(want, { "", "# Backlog", "", "- [f] never" })
    eq(buf(), want)
  end)

  test(("%s on a Backlog task: u undoes the move, the saved mark stays"):format(key), function()
    local before = vim.deepcopy(SHAPES.mixed)
    project(before)
    press(11, key)
    press(vim.fn.line("."), "u")
    before[11] = ("- [%s] later one"):format(mark)
    eq(buf(), before)
  end)

  test(("%s on a Backlog task keeps a blank line above # Backlog"):format(key), function()
    project({ "# Current", "", "- [ ] a", "- [x] done", "# Backlog", "", "- [ ] b", "- [ ] c" })
    press(7, key)
    local want = { "# Current", "" }
    vim.list_extend(want, with_task(c.touching, mark, "b"))
    vim.list_extend(want, { "", "# Backlog", "", "- [ ] c" })
    eq(buf(), want)
    eq(vim.api.nvim_get_current_line(), "- [ ] c", "the next Backlog task")
    project({ "# Current", "", "# Backlog", "", "- [ ] later" })
    press(5, key)
    eq(buf(), { "# Current", "", ("- [%s] later"):format(mark), "", "# Backlog", "" }, "an empty Current")
  end)

  test(("%s on a Backlog task above # Current"):format(key), function()
    project({ "# Backlog", "", "- [ ] b", "- [ ] c", "", "# Current", "", "- [ ] a" })
    press(3, key)
    local want = { "# Backlog", "", "- [ ] c", "", "# Current", "" }
    vim.list_extend(want, with_task(c.above, mark, "b"))
    eq(buf(), want)
    eq(vim.api.nvim_get_current_line(), "- [ ] c", "the task that followed")
  end)

  test(("%s with no # Current, or in a snapshot's # Backlog, stays in its paragraph"):format(key), function()
    project({ "# Backlog", "", "- [ ] a", "- [ ] b", "- [x] c", "" })
    press(4, key) -- "- [ ] b"
    local want = { "# Backlog", "" }
    vim.list_extend(want, with_task(c.no_current, mark, "b"))
    table.insert(want, "")
    eq(buf(), want)
    -- a `# Backlog` an old snapshot holds is not the list's Backlog
    local snapshot = { "# Current", "", "- [ ] a", "", "# Backlog", "", "# Tue 24 Nov 2026", "", "# Backlog", "", "- [ ] old", "- [ ] older", "" }
    project(snapshot)
    press(11, key) -- "- [ ] old"
    eq(vim.list_slice(buf(), 1, 10), vim.list_slice(snapshot, 1, 10), "Current untouched")
    local tail = with_task(c.snapshot, mark, "old")
    table.insert(tail, "")
    eq(vim.list_slice(buf(), 11, 13), tail, "left in the snapshot")
  end)
end

test(",mtw sinks a task below its paragraph, `.` repeats it", function()
  project(SHAPES.mixed)
  press(4, ",mtw") -- "- [ ] open one"
  eq(vim.list_slice(buf(), 3, 7), { "- [-] doing", "- [ ] open two", "- [f] dropped", "- [x] done", "- [w] open one" })
  eq(vim.api.nvim_get_current_line(), "- [ ] open two", "the cursor is on the task that followed")
  press(4, ".")
  eq(vim.list_slice(buf(), 3, 7), { "- [-] doing", "- [f] dropped", "- [x] done", "- [w] open one", "- [w] open two" })
end)

-- ---- the sink when the paragraph ends the file -------------------------------------------------------------------------------
-- `}` stops on the blank line after a paragraph, so `move '}-1` sinks a task to its last line. A paragraph that ends the file
-- with no blank line after it has none: `}` stops on its last task, and `'}-1` put the task one line short, above that last
-- task. A heading on the last line is no task: the task stays above it.

local EOF_LIST = { "# Current", "", "- [ ] now", "", "# Backlog", "", "- [ ] a", "- [ ] b", "- [ ] c" }
-- a Backlog task goes to Current: the sink is seen in a Current that ends the file
local EOF_CURRENT = { "# Backlog", "", "- [ ] later", "", "# Current", "", "- [ ] a", "- [ ] b", "- [ ] c" }
for _, case in ipairs({ { ",mtx", "- [x] a", EOF_CURRENT }, { ",mtf", "- [f] a", EOF_CURRENT }, { ",mtj", "- [ ] a", EOF_LIST } }) do
  local key, want, list = case[1], case[2], case[3]
  test(("%s on the first task of a paragraph that ends the file with no blank line: the task goes last"):format(key), function()
    project(list)
    press(7, key) -- "- [ ] a"
    local expected = vim.list_slice(list, 1, 6)
    vim.list_extend(expected, { "- [ ] b", "- [ ] c", want })
    eq(buf(), expected)
    eq(vim.api.nvim_get_current_line(), "- [ ] b", "the cursor is on the task that followed")
  end)
end

test(",mtw with no # Current, in a paragraph that ends the file with no blank line: the task goes last", function()
  project({ "# Backlog", "", "- [ ] a", "- [ ] b", "- [x] c" })
  press(3, ",mtw")
  eq(buf(), { "# Backlog", "", "- [ ] b", "- [x] c", "- [w] a" })
end)

test(",mtx on the task that ends the file: it stays the last line, no error", function()
  project(EOF_CURRENT)
  press(9, ",mtx") -- "- [ ] c"
  eq(buf(), { "# Backlog", "", "- [ ] later", "", "# Current", "", "- [ ] a", "- [ ] b", "- [x] c" })
end)

test(",mtx in a paragraph that ends the file on a heading: the task stays above the heading", function()
  project({ "# Current", "", "- [ ] a", "- [ ] b", "# Backlog" })
  press(3, ",mtx")
  eq(buf(), { "# Current", "", "- [ ] b", "- [x] a", "# Backlog" })
end)

-- ---- ,mtX: done, and a new sibling ------------------------------------------------------------------------------------------

test(",mtX leaves an open copy and a done one, the done one below its paragraph", function()
  project(SHAPES.mixed)
  press(4, ",mtX")
  local c = count(tasks(buf()), function(t) return t.status .. t.text end)
  eq(c["xopen one"], 1)
  eq(c[" open one"], 1)
  eq(vim.list_slice(buf(), 3, 8), { "- [-] doing", "- [ ] open one", "- [ ] open two", "- [f] dropped", "- [x] done", "- [x] open one" })
end)

test(",mtX keeps the label path of the task for the new sibling: the cursor is at the end of the labels", function()
  project({ "# Current", "", "- [ ] A: B: text", "- [ ] other" })
  press(3, ",mtX")
  eq(buf(), { "# Current", "", "- [ ] A: B: ", "- [ ] other", "- [x] A: B: text" })
end)

test(",mtX on a task of a paragraph that ends the file with no blank line: the done copy goes last", function()
  project(EOF_LIST)
  press(7, ",mtX")
  eq(buf(), { "# Current", "", "- [ ] now", "", "# Backlog", "", "- [ ] a", "- [ ] b", "- [ ] c", "- [x] a" })
end)

test(",mtX starts no process, saves the list and `.` repeats it", function()
  local _, file = project({ "# Current", "", "- [ ] a", "- [ ] b", "- [ ] c" })
  press(3, ",mtX")
  press(4, ".")
  eq(spawned, {}, "no process")
  eq(vim.tbl_contains(vim.fn.readfile(file), "- [ ] a"), true, "saved")
  local c = count(tasks(buf()), function(t) return t.status .. t.text end)
  eq(c["xa"], 1)
  eq(c["xb"], 1)
end)

-- ---- dot repeat -------------------------------------------------------------------------------------------------------------

test("dot repeats ,mt<space>", function()
  project(SHAPES.mixed)
  press(3, ",mt ") -- [-] doing -> [ ]
  eq(buf()[3], "- [ ] doing")
  press(6, ".") -- [f] dropped -> [ ]
  eq(buf()[6], "- [ ] dropped")
end)

test("the repeat is set after the key's last change, so `.` replays it at the tick vim-repeat saw", function()
  project(SHAPES.mixed)
  press(11, ",mtd") -- a move, a blank line added: the key changes the buffer more than once
  eq(vim.g.repeat_tick, vim.b.changedtick)
  eq(vim.g.repeat_seq, vim.keycode("<Plug>(todonauta-current-bottom)"))
end)

test("each key's repeat is the <Plug> mapping of that key, not the keys typed", function()
  local plugs = {
    [",mt-"] = "doing", [",mt "] = "new", [",mtx"] = "done", [",mtf"] = "failed", [",mtw"] = "wontdo",
    [",mtb"] = "blocked", [",mtX"] = "done-and-sibling", [",mtd"] = "current-bottom", [",mtk"] = "top",
    [",mtj"] = "bottom", [",mtl"] = "backlog",
  }
  for key, plug in pairs(plugs) do
    project({ "# Current", "", "- [ ] a", "- [ ] b", "- [ ] c", "", "# Backlog", "", "- [ ] z" })
    vim.g.repeat_seq = nil
    press(4, key)
    eq(vim.g.repeat_seq, vim.keycode("<Plug>(todonauta-" .. plug .. ")"), key)
  end
end)

test("a key that did nothing leaves the repeat as it was", function()
  project({ "# Notes", "", "- [ ] one" }, "notes.md")
  vim.g.repeat_seq = "before"
  press(3, ",mtd") -- no # Current
  eq(vim.g.repeat_seq, "before")
  project({ "# Current", "", "- [ ] a", "", "# Backlog" })
  press(3, ",mtd") -- already the last open task
  eq(vim.g.repeat_seq, "before")
end)

test("without vim-repeat the keys work and say nothing", function()
  remove_repeat()
  local ok, err = pcall(function()
    project(SHAPES.mixed)
    press(4, ",mtx")
    press(3, ",mtd")
    press(4, ",mt-")
  end)
  define_repeat()
  assert(ok, err)
  eq(notes, {}, "nothing said")
end)

-- ---- <Space><Space>: ,mtx, or ,mt<space> on a `- [x]` task ---------------------------------------------------------------------

test("<Space><Space> on an open task acts as ,mtx: marked done and saved, sunk below the finished ones", function()
  local _, file = project(SHAPES.mixed)
  press_space_space(4) -- "- [ ] open one"
  eq(vim.list_slice(buf(), 3, 7), { "- [-] doing", "- [ ] open two", "- [f] dropped", "- [x] done", "- [x] open one" })
  eq(vim.tbl_contains(vim.fn.readfile(file), "- [x] open one"), true, "saved")
  eq(vim.fn.line("."), 5, "the cursor stays on the task that followed (line 4), then moves one line down")
  eq(spawned, {}, "no process")
end)

test("<Space><Space> on a Backlog task acts as ,mtx: into Current, below its last task", function()
  project(SHAPES.mixed)
  press_space_space(11) -- "- [ ] later one"
  eq(vim.list_slice(buf(), 3, 8), { "- [-] doing", "- [ ] open one", "- [ ] open two", "- [f] dropped", "- [x] done", "- [x] later one" })
end)

test("<Space><Space> on a [x] task acts as ,mt<space>: back to new, in place, saved", function()
  local _, file = project(SHAPES.mixed)
  press_space_space(7) -- "- [x] done"
  eq(buf()[7], "- [ ] done")
  eq(vim.tbl_contains(vim.fn.readfile(file), "- [ ] done"), true, "saved")
  eq(vim.fn.line("."), 8, "the cursor moved down one line")
end)

test("<Space><Space> on a [-] or [f] task acts as ,mtx: only [x] goes back to new", function()
  project(SHAPES.mixed)
  press_space_space(3) -- "- [-] doing"
  eq(vim.tbl_contains(buf(), "- [x] doing"), true)
  project(SHAPES.mixed)
  press_space_space(6) -- "- [f] dropped"
  eq(vim.tbl_contains(buf(), "- [x] dropped"), true)
end)

test("dot repeats the key <Space><Space> acted as (,mtx or ,mt<space>), not the toggle", function()
  project(SHAPES.mixed)
  press_space_space(4) -- ,mtx on "open one"; the cursor is on "open two" now (one line further after the toggle's `j`)
  eq(vim.g.repeat_seq, vim.keycode("<Plug>(todonauta-done)"))
  press(4, ".")
  eq(vim.list_slice(buf(), 6, 7), { "- [x] open one", "- [x] open two" }, "`.` ran ,mtx")
  project(SHAPES.mixed)
  press_space_space(7) -- ,mt<space> on "done"
  eq(vim.g.repeat_seq, vim.keycode("<Plug>(todonauta-new)"))
  press(6, ".") -- on "- [f] dropped": the toggle would have marked it done and moved it
  eq(buf()[6], "- [ ] dropped", "`.` ran ,mt<space>")
end)

-- ---- a response form: no task is marked, a box or a choice flips in place (ADR-013, ADR-040) ------------------------------------

local FORM = {
  "## 80/20", -- 1
  "- context line", -- 2
  "", -- 3
  "## 1. Where does it live? (one)", -- 4
  "- ( ) TodoNauta ★", -- 5
  "- (x) Automate", -- 6
  "- ( ) NVim", -- 7
  "Notes: free text", -- 8
  "", -- 9
  "## 2. Which of these? (any)", -- 10
  "- [ ] one", -- 11
  "- [ ] two", -- 12
  "", -- 13
  "## 3. Another one (one)", -- 14
  "- (x) keep", -- 15
  "- ( ) other", -- 16
}

test(",mtx on a `- ( )` choice marks it in place and clears the mark of the others in its group", function()
  local _, file = project(FORM, "form.md")
  press(7, ",mtx")
  local after = buf()
  eq(after[7], "- (x) NVim")
  eq(after[6], "- ( ) Automate", "the mark of the group's other choice is cleared")
  eq(after[15], "- (x) keep", "another question's mark is left alone")
  eq(vim.fn.readfile(file), FORM, "nothing is saved: `:wq` is what sends the form")
  eq(spawned, {}, "no process")
end)

test(",mtx on a choice does not move the line, and one `u` undoes it, the cleared mark with it", function()
  project(FORM, "form.md")
  press(7, ",mtx")
  press(7, "u")
  eq(buf(), FORM)
end)

test(",mtx on the marked choice takes the mark off (one per group, and none is allowed)", function()
  project(FORM, "form.md")
  press(6, ",mtx")
  eq(buf()[6], "- ( ) Automate")
end)

test("dot repeats ,mtx on a choice: the next press marks the other option of its own group", function()
  project(FORM, "form.md")
  press(5, ",mtx")
  press(7, ".")
  eq({ buf()[5], buf()[6], buf()[7] }, { "- ( ) TodoNauta ★", "- ( ) Automate", "- (x) NVim" })
end)

test(",mtx on a `[ ]` box of a form marks it in place, alone, and a second press takes the mark off", function()
  local _, file = project(FORM, "form.md")
  press(11, ",mtx")
  eq({ buf()[11], buf()[12] }, { "- [x] one", "- [ ] two" })
  press(11, ",mtx")
  eq({ buf()[11], buf()[12] }, { "- [ ] one", "- [ ] two" })
  eq(vim.fn.readfile(file), FORM, "nothing is saved")
  eq(vim.fn.line("."), 11, "the line stays where it is")
end)

test(",mtx in a form changes nothing on a line that is no option, or that sits in a question's Notes, and says so", function()
  project(FORM, "form.md")
  for _, lnum in ipairs({ 2, 8 }) do
    press(lnum, ",mtx")
    eq(buf(), FORM, "line " .. lnum)
    eq(#notes, 1, "it says why")
  end
end)

test("the other marking keys change nothing in a form, and say so", function()
  for _, key in ipairs({ ",mt ", ",mtf", ",mtw", ",mtb", ",mt-", ",mtX" }) do
    project(FORM, "form.md")
    press(11, key)
    eq(buf(), FORM, key)
    eq(#notes >= 1, true, key .. " says why")
  end
end)

test("the buffer `tn ask` opened (its filetype) refuses the marks even with no question heading", function()
  local form = { "- [ ] a", "- [ ] b", "" }
  project(form, "form.md")
  vim.bo.filetype = "markdown.todonauta_ask"
  press(1, ",mtX")
  press(2, ",mtf")
  eq(buf(), form)
end)

test(",mtf and ,mtX still mark and move a task under a numbered heading that is no question (no (one|any))", function()
  project({ "## 1. Steps", "- [ ] a", "- [ ] b", "" }, "notes.md")
  press(2, ",mtf")
  eq(buf(), { "## 1. Steps", "- [ ] b", "- [f] a", "" })
  press(2, ",mtX")
  local after = buf()
  eq(#after, 5, "a copy was made")
  eq(vim.tbl_contains(after, "- [x] b"), true, "and marked done")
end)

test("<Space><Space> in a form flips a box and a choice in place, as ,mtx does, a marked one too", function()
  local _, file = project(FORM, "form.md")
  press_space_space(7) -- a choice
  eq(buf()[7], "- (x) NVim")
  press_space_space(11) -- a box
  eq(buf()[11], "- [x] one")
  press_space_space(11) -- the same box again: the mark comes off
  eq(buf()[11], "- [ ] one")
  eq(vim.fn.readfile(file), FORM, "nothing is saved")
end)

-- ---- the list changed elsewhere: the plugin asks `todo_merge`, when there is one ----------------------------------------------------

-- A fake that treats the file as the truth and reloads the buffer from it; `conflicts` is what it reports. The contract the
-- plugin reads: `sync(buf)` returns whether it changed the buffer and how many lines it kept in two versions.
local function with_merge(conflicts, body)
  package.loaded["todo_merge"] = {
    sync = function(b)
      local disk = vim.fn.readfile(vim.api.nvim_buf_get_name(b))
      if vim.deep_equal(disk, vim.api.nvim_buf_get_lines(b, 0, -1, false)) then
        return false, 0
      end
      vim.api.nvim_buf_call(b, function()
        vim.cmd("silent edit!")
      end)
      return true, conflicts
    end,
  }
  local ok, err = pcall(body)
  package.loaded["todo_merge"] = nil
  assert(ok, err)
end

--- Another writer (`tn todo`, a Claude session) adds `line` at `at` of the file the current buffer shows.
local function outside_insert(file, at, line)
  local disk = vim.fn.readfile(file)
  table.insert(disk, at, line)
  vim.fn.writefile(disk, file)
end

for _, case in ipairs({
  { ",mtx", "- [x] open one", 8 }, -- sinks to the end of its paragraph, below the finished ones
  { ",mtf", "- [f] open one", 8 },
  { ",mtw", "- [w] open one", 8 },
  { ",mt-", "- [-] open one", 3 }, -- ... and `,mt-` sends it to the top of its paragraph
  { ",mtb", "- [b] open one", 5 },
  { ",mt ", "- [ ] open one", 5 },
}) do
  local key, want, at = case[1], case[2], case[3]
  test(("%s after another writer added a line above: no error, the right task marked, their line kept"):format(key), function()
    with_merge(0, function()
      local _, file = project(SHAPES.mixed)
      outside_insert(file, 3, "- [ ] from elsewhere") -- above "- [-] doing"; "open one" is on line 5 now
      press(4, key) -- the line "open one" was on when nvim last read the file
      local disk = vim.fn.readfile(file)
      -- the mark is saved where the task is; the key's own `move` (x, f, w, -) is in the buffer only
      eq(buf()[at], want, "the task under the cursor is marked, and moved to where its key puts it")
      eq(vim.tbl_contains(disk, want), true, "the mark is saved")
      eq(vim.tbl_contains(disk, "- [ ] from elsewhere"), true, "the other writer's line survived")
      eq(vim.tbl_contains(disk, "- [-] doing"), true, "the task above it was not touched")
      eq(vim.tbl_contains(disk, "- [ ] open two"), true, "the one below it was not touched")
    end)
  end)
end

test(",mtw on a Backlog task after another writer added a line above it: the right task goes to Current", function()
  with_merge(0, function()
    local _, file = project(SHAPES.mixed)
    outside_insert(file, 3, "- [ ] from elsewhere") -- "later one" is on line 12 of the file now
    press(11, ",mtw") -- the line "later one" was on when nvim last read the file
    eq(buf(), {
      "# Current", "",
      "- [ ] from elsewhere", "- [-] doing", "- [ ] open one", "- [ ] open two", "- [f] dropped", "- [x] done",
      "- [w] later one",
      "", "# Backlog", "",
      "- [ ] later two", "- [f] never",
    })
  end)
end)

test(",mtx: the task was changed elsewhere to another one: nothing is marked, nothing is moved, and it says so", function()
  with_merge(0, function()
    local _, file = project(SHAPES.mixed)
    local disk = vim.fn.readfile(file)
    disk[4] = "- [ ] a different task" -- "open one" is gone from the file
    vim.fn.writefile(disk, file)
    local before = vim.deepcopy(disk)
    press(4, ",mtx")
    eq(vim.fn.readfile(file), before, "the file is as the other writer left it")
    eq(buf(), before, "so is the buffer")
    eq(#notes, 1, "it says why")
  end)
end)

test(",mtw on a Backlog task changed elsewhere to another one: nothing is marked, nothing is moved", function()
  with_merge(0, function()
    local _, file = project(SHAPES.mixed)
    local disk = vim.fn.readfile(file)
    disk[11] = "- [ ] a different task"
    vim.fn.writefile(disk, file)
    press(11, ",mtw")
    eq(vim.fn.readfile(file), disk)
    eq(buf(), disk)
  end)
end)

test("a merge that kept two versions of a line: nothing is marked or saved, and it says so", function()
  with_merge(1, function()
    local _, file = project(SHAPES.mixed)
    outside_insert(file, 3, "- [ ] from elsewhere")
    local disk = vim.fn.readfile(file)
    press(4, ",mtx")
    eq(vim.fn.readfile(file), disk, "nothing was saved")
    eq(vim.tbl_contains(buf(), "- [x] open one"), false, "nothing was marked done")
    eq(#notes, 1, "it says why")
  end)
end)

test("without a merge module the keys mark the line under the cursor, and nothing is said", function()
  project(SHAPES.mixed)
  press(4, ",mtx")
  eq(notes, {})
end)

-- ---- where the keys are, and the prefix ----------------------------------------------------------------------------------------

test("the keys are buffer-local, in markdown buffers only", function()
  project(SHAPES.mixed)
  eq(vim.fn.maparg(",mtx", "n", false, true).buffer, 1)
  eq(vim.fn.maparg("<Space><Space>", "n", false, true).buffer, 1)
  project({ "- [ ] a" }, "notes.txt")
  eq(vim.fn.maparg(",mtx", "n"), "")
  eq(vim.fn.maparg("<Space><Space>", "n"), "")
  press(1, ",mtx") -- nothing mapped: `,` then `m`... nothing marks
  eq(buf(), { "- [ ] a" })
end)

test("every key has a description, for which-key and :map", function()
  project(SHAPES.mixed)
  for _, suffix in ipairs({ "-", "<Space>", "x", "f", "w", "b", "X", "d", "k", "j", "l" }) do
    local map = vim.fn.maparg(",mt" .. suffix, "n", false, true)
    assert(map.desc and map.desc ~= "", suffix .. " has no description")
  end
end)

test("setup after the file is open maps that buffer too", function()
  project(SHAPES.mixed)
  keys.setup() -- a plugin manager that loads it late
  eq(vim.fn.maparg(",mtx", "n", false, true).buffer, 1)
end)

test("the prefix is a setting: the default keys are gone, `<Leader>` is read, and `.` still repeats", function()
  vim.g.mapleader = ";"
  keys.setup({ prefix = "<Leader>t" })
  local ok, err = pcall(function()
    project(SHAPES.mixed)
    eq(vim.fn.maparg(",mtx", "n"), "", "the default prefix is not mapped")
    eq(vim.fn.maparg(";tx", "n", false, true).buffer, 1)
    press(4, ";tx") -- "- [ ] open one"
    eq(vim.list_slice(buf(), 3, 7), { "- [-] doing", "- [ ] open two", "- [f] dropped", "- [x] done", "- [x] open one" })
    press(4, ".")
    eq(vim.list_slice(buf(), 3, 7), { "- [-] doing", "- [f] dropped", "- [x] done", "- [x] open one", "- [x] open two" })
    -- the buffer that was open when the prefix changed loses the old keys too
    keys.setup({ prefix = "<Leader>q" })
    eq(vim.fn.maparg(";tx", "n"), "")
    eq(vim.fn.maparg(";qx", "n", false, true).buffer, 1)
  end)
  keys.setup()
  assert(ok, err)
  eq(vim.fn.maparg(",mtx", "n", false, true).buffer, 1, "back to the default")
end)

test("toggle = false leaves <Space><Space> alone, and the key can be another", function()
  keys.setup({ toggle = false })
  local ok, err = pcall(function()
    project(SHAPES.mixed)
    eq(vim.fn.maparg("<Space><Space>", "n"), "")
    eq(vim.fn.maparg(",mtx", "n", false, true).buffer, 1)
  end)
  keys.setup({ toggle = "<Space>t" })
  local ok2, err2 = pcall(function()
    project(SHAPES.mixed)
    eq(vim.fn.maparg("<Space><Space>", "n"), "")
    eq(vim.fn.maparg("<Space>t", "n", false, true).buffer, 1)
  end)
  keys.setup()
  assert(ok, err)
  assert(ok2, err2)
end)

test("M.mark(status) marks the task under the cursor and saves it, for the keys of the next build to call", function()
  local _, file = project(SHAPES.mixed)
  vim.fn.cursor(4, 1)
  eq(keys.mark("b"), true)
  eq(buf()[4], "- [b] open one")
  eq(vim.fn.readfile(file)[4], "- [b] open one")
  project(FORM, "form.md")
  vim.fn.cursor(11, 1)
  eq(keys.mark("x"), false, "a response form is never marked")
  eq(buf(), FORM)
end)

-- ---- the keys that make a new task ------------------------------------------------------------------------------------------------

-- `:normal` ends an insert the key asked for, so the spec counts the `startinsert!` the empty-task keys run
local inserts = 0
local real_cmd = vim.cmd
vim.cmd = setmetatable({}, {
  __call = function(_, command, ...)
    if command == "startinsert!" then
      inserts = inserts + 1
    end
    return real_cmd(command, ...)
  end,
  __index = real_cmd,
})

local function plain_new(key, lnum, expected_at, expected)
  project(SHAPES.labels)
  local before = buf()
  press(lnum, key)
  local after = buf()
  eq(#after, #before + 1, key .. ": one new line")
  eq(after[expected_at], expected, key .. ": the new task")
end

test("new sibling (after, before) keeps the label path of the task it copies", function()
  plain_new(",mts", 3, 4, "- [ ] A: B: C: ")
  plain_new(",mtS", 3, 3, "- [ ] A: B: C: ")
  plain_new(",mts", 4, 5, "- [ ] A: ")
  plain_new(",mtS", 4, 4, "- [ ] A: ")
end)

test("new sibling of a task with no label is an empty task, not E486 and a copy", function()
  plain_new(",mts", 5, 6, "- [ ] ")
  plain_new(",mtS", 5, 5, "- [ ] ")
end)

test("new parent (after, before) drops the last label", function()
  plain_new(",mtu", 3, 4, "- [ ] A: B: ")
  plain_new(",mtU", 3, 3, "- [ ] A: B: ")
  plain_new(",mtu", 4, 5, "- [ ] ")
  plain_new(",mtU", 4, 4, "- [ ] ")
  plain_new(",mtu", 5, 6, "- [ ] ")
  plain_new(",mtU", 5, 5, "- [ ] ")
end)

test("new child (after, before) appends a label level", function()
  plain_new(",mtc", 4, 5, "- [ ] A: text: ")
  plain_new(",mtC", 4, 4, "- [ ] A: text: ")
  plain_new(",mtc", 5, 6, "- [ ] plain text: ")
end)

test("new child of an empty task is an empty task, not `: `", function()
  project({ "# Current", "", "- [ ] " })
  press(3, ",mtc")
  eq(buf(), { "# Current", "", "- [ ] ", "- [ ] " })
end)

test("new task after and before: an empty task next to the cursor, in insert mode", function()
  inserts = 0
  plain_new(",mtn", 5, 6, "- [ ] ")
  eq(inserts, 1, "insert mode asked for")
  plain_new(",mtN", 5, 5, "- [ ] ")
  eq(inserts, 2)
end)

test("new task before leaves the task under the cursor as it was", function()
  project(SHAPES.mixed)
  press(4, ",mtN")
  eq(buf()[4], "- [ ] ")
  eq(buf()[5], "- [ ] open one")
end)

test("the new task is made from any task, a done one included, and the one it came from keeps its status", function()
  project({ "# Current", "", "- [x] A: B: done", "- [-] A: doing", "" })
  press(3, ",mts")
  press(5, ",mtc") -- "- [-] A: doing", now on line 5
  eq(buf(), { "# Current", "", "- [x] A: B: done", "- [ ] A: B: ", "- [-] A: doing", "- [ ] A: doing: ", "" })
end)

test("a new task is saved cut to its labels, the cursor at the end of its line", function()
  local _, file = project(SHAPES.labels)
  press(3, ",mts")
  eq(vim.fn.readfile(file)[4], "- [ ] A: B: C: ", "the label path is on disk, not a whole copy of the task")
  eq(buf()[4], "- [ ] A: B: C: ", "the buffer holds the label path")
  eq(vim.bo.modified, false, "the buffer is what the file holds")
  eq(vim.api.nvim_win_get_cursor(0), { 4, #"- [ ] A: B: C: " - 1 }, "on the last character")
  press(3, ",mtn")
  eq(vim.fn.readfile(file)[4], "- [ ] ", "the empty task is on disk")
end)

test("a new task made from another one is saved once, cut: no copy of the original text is ever on disk", function()
  local _, file = project(SHAPES.labels)
  local saved = {}
  local group = vim.api.nvim_create_augroup("TodonautaKeysSpecSavedCopies", { clear = true })
  vim.api.nvim_create_autocmd("BufWritePost", {
    group = group,
    callback = function()
      saved[#saved + 1] = vim.fn.readfile(file)
    end,
  })
  press(3, ",mtc")
  vim.api.nvim_del_augroup_by_id(group)
  eq(#saved, 1, "one write")
  eq(saved[1][4], "- [ ] A: B: C: text: ", "and it holds the child's labels")
  eq(vim.tbl_count(vim.tbl_filter(function(line)
    return line == "- [ ] A: B: C: text"
  end, saved[1])), 1, "the task it came from is there once")
end)

test("u after a new task from another one takes the new line away in one step, not the cut too", function()
  local _, file = project(SHAPES.labels)
  local before = vim.api.nvim_buf_get_lines(0, 0, -1, false)
  press(3, ",mts")
  eq(#buf(), #before + 1)
  press(4, "u")
  eq(buf(), before, "one u: the line is gone, not left as the copy it was before the cut")
  -- like any key that saves and an undo after it: the file holds what the key saved until the next save
  eq(vim.fn.readfile(file)[4], "- [ ] A: B: C: ")
  eq(vim.bo.modified, true)
  press(3, "\18") -- CTRL-R
  eq(buf()[4], "- [ ] A: B: C: ", "redo brings the cut line back, not the copy")
  eq(vim.bo.modified, false, "and the buffer is the file again")
end)

test("a new task whose save a guard aborts keeps its cut labels in the buffer and says it is not saved", function()
  local _, file = project(SHAPES.labels)
  local before = vim.fn.readfile(file)
  vim.cmd("augroup TodonautaKeysSpecFailingSave | autocmd! | autocmd BufWritePre <buffer> throw 'disk full' | augroup END")
  press(3, ",mts")
  vim.cmd("augroup TodonautaKeysSpecFailingSave | autocmd! | augroup END")
  eq(buf()[4], "- [ ] A: B: C: ")
  eq(vim.bo.modified, true)
  eq(vim.fn.readfile(file), before, "the file was not written")
  assert(notes[1] and notes[1].msg:find("new task, not saved", 1, true), vim.inspect(notes))
end)

test("the new-task keys make a new task whatever the prefix, and map nothing under the default one", function()
  keys.setup({ prefix = ";t" })
  local ok, err = pcall(function()
    project(SHAPES.labels)
    eq(vim.fn.maparg(",mts", "n"), "")
    press(3, ";ts")
    eq(buf()[4], "- [ ] A: B: C: ")
    press(3, ";tc")
    eq(buf()[4], "- [ ] A: B: C: text: ")
    press(3, ";tn")
    eq(buf()[4], "- [ ] ")
    press(3, ";tg") -- nothing to gather: no error
  end)
  keys.setup()
  assert(ok, err)
end)

test("dot repeats a new-task key: another one next to the cursor", function()
  project(SHAPES.labels)
  press(3, ",mts")
  press(4, ".") -- on the sibling just made, which has the label path only
  eq({ buf()[3], buf()[4], buf()[5] }, { "- [ ] A: B: C: text", "- [ ] A: B: C: ", "- [ ] A: B: C: " })
  press(3, ",mtu")
  eq(vim.g.repeat_seq, vim.keycode("<Plug>(todonauta-parent-after)"))
  press(3, ",mtN")
  eq(vim.g.repeat_seq, vim.keycode("<Plug>(todonauta-task-before)"))
end)

test("the new-task keys in a response form add nothing, save nothing and say so", function()
  for _, key in ipairs({ ",mtn", ",mtN", ",mts", ",mtS", ",mtu", ",mtU", ",mtc", ",mtC", ",mtg" }) do
    local _, file = project(FORM, "form.md")
    press(11, key)
    eq(buf(), FORM, key .. " left the form as it was")
    eq(vim.fn.readfile(file), FORM, key .. " saved nothing")
    eq(#notes >= 1, true, key .. " says why")
  end
end)

test("a new-task key after another writer added a line above: the right task is copied, their line kept", function()
  with_merge(0, function()
    local _, file = project(SHAPES.labels)
    outside_insert(file, 3, "- [ ] from elsewhere") -- "A: B: C: text" is on line 4 of the file now
    press(3, ",mts") -- the line it was on when nvim last read the file
    eq(vim.list_slice(buf(), 3, 6), { "- [ ] from elsewhere", "- [ ] A: B: C: text", "- [ ] A: B: C: ", "- [ ] A: text" })
  end)
end)

test("a new-task key when the merge kept two versions of a line adds nothing, and says so", function()
  with_merge(1, function()
    local _, file = project(SHAPES.labels)
    outside_insert(file, 3, "- [ ] from elsewhere")
    press(3, ",mtn")
    eq(buf(), vim.fn.readfile(file), "no line was added to what the merge left")
    eq(#notes >= 1, true, "it says why")
  end)
end)

-- ---- ,mtg: gather the new tasks of the paragraph that have the word under the cursor ----------------------------------------------

-- `6l` from column 1 is the first letter after `- [ ] `: the word under the cursor
local GATHER = {
  "# Backlog", "", "- [ ] hammerspoon: beta", "- [ ] nvim: one", "- [ ] other", "- [ ] nvim: two", "- [ ] x",
  "- [ ] nvim: three", "- [ ] tail", "", "# Other", "", "- [ ] nvim: elsewhere",
}

test(",mtg gathers the tasks that have the word where the first one is, the rest keep their place and order", function()
  project(GATHER)
  press(8, "6l,mtg")
  eq(buf(), {
    "# Backlog", "", "- [ ] hammerspoon: beta", "- [ ] nvim: one", "- [ ] nvim: two", "- [ ] nvim: three",
    "- [ ] other", "- [ ] x", "- [ ] tail", "", "# Other", "", "- [ ] nvim: elsewhere",
  }, "the other paragraph is untouched, no blank line appeared")
  eq(vim.fn.line("."), 6, "the cursor follows the task it was on")
end)

test(",mtg does not write the file, touch the registers or start anything", function()
  local _, file = project(GATHER)
  vim.fn.setreg("c", "keep")
  vim.fn.setreg('"', "unnamed")
  press(8, "6l,mtg")
  eq(vim.bo.modified, true)
  eq(vim.fn.readfile(file), GATHER, "the file on disk is as it was")
  eq(vim.fn.getreg("c"), "keep")
  eq(vim.fn.getreg('"'), "unnamed")
  eq(spawned, {})
end)

test(",mtg is one undo step", function()
  project(GATHER)
  press(8, "6l,mtg")
  vim.cmd("normal u")
  eq(buf(), GATHER)
end)

test(",mtg with every task of the paragraph matching changes nothing", function()
  local lines = { "# Current", "", "- [-] doing", "", "# Backlog", "", "- [ ] later a", "- [ ] later b", "- [ ] later c" }
  project(lines)
  press(9, "6l,mtg")
  eq(buf(), lines)
  eq(vim.bo.modified, false, "not even touched")
end)

test(",mtg matches the word whole: `art` is not in `start` or `party`", function()
  project({ "- [ ] art one", "- [ ] start two", "- [ ] art three", "- [ ] party four" })
  press(3, "6l,mtg")
  eq(buf(), { "- [ ] art one", "- [ ] art three", "- [ ] start two", "- [ ] party four" })
end)

test(",mtg matches a word that has punctuation around it, like `,mtx` in a task", function()
  project({ "- [ ] a: ,mtx key", "- [ ] b: plain", "- [ ] c: ,mtx again", "- [ ] d: [x] thing" })
  press(1, "10|l,mtg") -- on the `m` of `,mtx`
  eq(buf(), { "- [ ] a: ,mtx key", "- [ ] c: ,mtx again", "- [ ] b: plain", "- [ ] d: [x] thing" })
end)

test(",mtg ignores case, like the labels of a task", function()
  project({ "- [ ] NVim: a", "- [ ] other", "- [ ] nvim: b" })
  press(1, "6l,mtg")
  eq(buf(), { "- [ ] NVim: a", "- [ ] nvim: b", "- [ ] other" })
end)

test(",mtg counts task lines only: a line of prose with the word is not gathered", function()
  project({ "- [ ] nvim a", "see nvim docs", "- [ ] nvim b" })
  press(1, "6l,mtg")
  eq(buf(), { "- [ ] nvim a", "- [ ] nvim b", "see nvim docs" })
end)

test(",mtg with fewer than two tasks that have the word, or no word, changes nothing and says so", function()
  local lines = { "- [ ] only one", "- [ ] other", "", "- [ ] next" }
  project(lines)
  press(1, "6l,mtg")
  eq(#notes, 1, "fewer than two")
  press(3, ",mtg") -- a blank line
  eq(#notes, 1, "no word")
  eq(buf(), lines)
  eq(vim.bo.modified, false)
  eq(keys.gather_word("only", 1), 0)
  eq(keys.gather_word("", 1), nil)
end)

test(",mtg repeats with the dot on another word", function()
  project({ "- [ ] k1 a", "- [ ] z", "- [ ] k1 b", "", "- [ ] y", "- [ ] k2 a", "- [ ] q", "- [ ] k2 b" })
  press(1, "6l,mtg")
  eq(buf()[2], "- [ ] k1 b")
  vim.fn.cursor(6, 7) -- on the word of "- [ ] k2 a", where `6l` leaves it
  dot()
  eq(buf(), { "- [ ] k1 a", "- [ ] k1 b", "- [ ] z", "", "- [ ] y", "- [ ] k2 a", "- [ ] k2 b", "- [ ] q" })
end)

test(",mtg gathers only new tasks: a [-], [x] or [b] task with the word goes below the group, in its order", function()
  project({ "- [ ] nvim: a", "- [-] nvim: doing", "- [ ] other", "- [x] nvim: done", "- [b] nvim: blocked", "- [ ] nvim: b" })
  press(1, "6l,mtg")
  eq(buf(), {
    "- [ ] nvim: a", "- [ ] nvim: b", "- [-] nvim: doing", "- [ ] other", "- [x] nvim: done", "- [b] nvim: blocked",
  })
  eq(vim.fn.line("."), 1)
end)

test(",mtg with one new task and one done task that have the word changes nothing", function()
  local lines = { "- [ ] nvim: a", "- [ ] other", "- [x] nvim: done" }
  project(lines)
  press(1, "6l,mtg")
  eq(buf(), lines)
  eq(vim.bo.modified, false)
  eq(keys.gather_word("nvim", 1), 0)
end)

test(",mtg on a task that is not new gathers the new ones, and the cursor stays on it above them", function()
  project({ "- [-] nvim: doing", "- [ ] nvim: a", "- [ ] other", "- [ ] nvim: b" })
  press(1, "6l,mtg")
  eq(buf(), { "- [-] nvim: doing", "- [ ] nvim: a", "- [ ] nvim: b", "- [ ] other" })
  eq(vim.fn.line("."), 1, "the line did not move, nor did the cursor")
end)

test(",mtg on a task that is not new between the new ones: the cursor follows it below the group", function()
  project({ "- [ ] nvim: a", "- [ ] other", "- [-] nvim: doing", "- [ ] nvim: b" })
  press(3, "6l,mtg")
  eq(buf(), { "- [ ] nvim: a", "- [ ] nvim: b", "- [ ] other", "- [-] nvim: doing" })
  eq(vim.fn.line("."), 4)
end)

-- ---- no key is the start of another ------------------------------------------------------------------------------------------------

-- A key that starts a longer one makes nvim wait for 'timeoutlen' before it runs: `,mtn` would hang if `,mtna` existed.
-- (headless nvim cannot test the delay itself, so this reads the maps.)
test("no key of the plugin is the start of another, under the default prefix and another", function()
  for _, prefix in ipairs({ ",mt", ";t" }) do
    keys.setup({ prefix = prefix })
    project(SHAPES.mixed)
    local lhs = {}
    for _, map in ipairs(vim.api.nvim_buf_get_keymap(0, "n")) do
      if map.lhs:find(prefix, 1, true) == 1 then
        table.insert(lhs, map.lhs)
      end
    end
    assert(#lhs >= 20, "the keys are mapped: " .. #lhs)
    for _, a in ipairs(lhs) do
      for _, b in ipairs(lhs) do
        if a ~= b and b:sub(1, #a) == a then
          error(a .. " is the start of " .. b)
        end
      end
    end
  end
  keys.setup()
end)

-- ---- the keys started nothing -------------------------------------------------------------------------------------------------

test("no key started a process", function()
  eq(spawned, {}, "no process")
end)

-- ---- report -----------------------------------------------------------------------------------------------------------------

print(("%d passed, %d failed"):format(passed, #failed))
for _, message in ipairs(failed) do
  print("FAILED: " .. message)
end
vim.cmd("silent! %bwipeout!")
os.exit(#failed == 0 and 0 or 1)
