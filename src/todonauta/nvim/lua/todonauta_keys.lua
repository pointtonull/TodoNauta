-- The keys that mark a task and move it in a `TODO.md` (ADR-068): `-` doing, `<space>` new, `x` done, `f` dropped, `w` won't
-- do, `b` blocked, `X` done and a new sibling, `d` `k` `j` `l` to move (`d` also on a Visual selection: its tasks go to
-- Current), and `<Space><Space>` to toggle done.
--
--   require("todonauta_keys").setup({ prefix = ",mt" })
--
-- `prefix` is the start of every key (default `,mt`, so `,mtx` marks a task done). `toggle` is the key that toggles a task
-- (default `<Space><Space>`; `false` leaves it unmapped). The keys are buffer-local and silent, in every markdown buffer.
--
-- Each key is also a `<Plug>(todonauta-...)` mapping, which is what `.` repeats when vim-repeat is installed (it is optional:
-- without it nothing repeats and nothing fails). A key that marks goes on to move the line and to set the repeat only when
-- the mark was made: it says no, and says why, when the list changed elsewhere in a way that needs a look first, or in a
-- response form (`tn ask`'s buffer).
--
-- A mark writes the buffer to its file and that is all: no process starts. The one key that does is `<prefix>t`, `,mtt`
-- (`todonauta_today`, loaded when it is first pressed): it runs `tn todo` verbs on the list, and `command` (default
-- `{ "tn", "todo" }`) is how it starts them.
local M = {}

local defaults = { prefix = ",mt", toggle = "<Space><Space>", command = { "tn", "todo" } }
M.config = vim.deepcopy(defaults)

-- ---- reading a list ----------------------------------------------------------------------------------------------

--- The line a task goes after to be the last unfinished one of `# Current`. Finished tasks ([x] [f] [m] [w]) sink below it,
--- as `tn todo add --current` places a new task; [-] and [b] are unfinished, as is [ ]. A Current with no unfinished task
--- gives the blank line under its heading (the heading itself when there is none). With `finished`, the line a finished
--- task goes after: the last task of Current whatever its status. nil when the file has no `# Current` heading.
function M.current_bottom(lines, finished)
  local heading, bottom
  for i, line in ipairs(lines) do
    if not heading then
      if line:match("^# Current%s*$") then
        heading, bottom = i, i
      end
    elseif line:match("^# ") then
      break
    elseif line:match("^%- %[.%]") then
      if finished or not line:match("^%- %[[xfmw]%]") then
        bottom = i
      end
    elseif not line:match("%S") and bottom == heading then
      bottom = i -- the blank line under the heading, until a task comes
    end
  end
  return bottom
end

--- The line a task goes after to be the first one of `# Current`, on top as `tn todo start` puts it: the blank line
--- under the heading, else the heading itself. nil when the file has no `# Current` heading.
function M.current_top(lines)
  for i, line in ipairs(lines) do
    if line:match("^# Current%s*$") then
      return lines[i + 1] and not lines[i + 1]:match("%S") and i + 1 or i
    end
  end
  return nil
end

--- The section of the list itself that holds line `lnum`: "Current" or "Backlog", the nearer of the two above it (the
--- line itself when it is the heading). nil above both, and from the first other heading on: the dated sections below the
--- list are not the list, nor is a `# Backlog` an old snapshot holds.
function M.live_section(lines, lnum)
  local section
  for i = 1, math.min(lnum, #lines) do
    local heading = lines[i]:match("^# (.-)%s*$")
    if heading then
      if heading ~= "Current" and heading ~= "Backlog" then
        return nil
      end
      section = heading
    end
  end
  return section
end

--- The last line of `# Current` when the next heading follows it with no blank line between: a move into Current puts one
--- there, as `tn todo fmt` writes the list. nil when the blank is there, when Current is the last section (nothing to keep
--- apart at the end of the file) or holds nothing, and when the file has no `# Current` heading.
function M.current_unspaced_end(lines)
  local heading
  for i, line in ipairs(lines) do
    if not heading then
      if line:match("^# Current%s*$") then
        heading = i
      end
    elseif line:match("^# ") then
      if i - 1 > heading and lines[i - 1]:match("%S") then
        return i - 1
      end
      return nil
    end
  end
  return nil
end

--- What the list becomes when the tasks of lines `first` to `last` are sent to `# Current`, placed as the marking keys place
--- them (ADR-062): an open task ([ ] [-] [b]) goes below the last open task of Current, as `<prefix>d` takes it (one of Current
--- too), a finished one ([x] [f] [m] [w]) of Backlog below the last task of Current, with the finished ones (one of Current is
--- there already and stays). The tasks keep their order and every other line stays where it is: the blank lines, headings and
--- prose of the selection too, and a task of a dated snapshot below the list (`live_section`: an old copy). Returns the new
--- lines, the line the cursor goes to (the line that followed the selection, so the next selection starts there; the last task
--- moved when nothing followed) and how many tasks moved; nil when there is no `# Current` heading. A blank line is put between
--- Current and the next heading when the move left none, as `current_unspaced_end` says.
function M.send_to_current(lines, first, last)
  if not M.current_bottom(lines) then
    return nil
  end
  -- each line travels with its number, so the cursor can be found again after the moves
  local open, finished, rest = {}, {}, {}
  for i, line in ipairs(lines) do
    local entry = { text = line, at = i }
    local section = i >= first and i <= last and line:match("^%- %[.%]") and M.live_section(lines, i)
    if not section or (section == "Current" and line:match("^%- %[[xfmw]%]")) then
      table.insert(rest, entry)
    else
      entry.moved = true
      table.insert(line:match("^%- %[[xfmw]%]") and finished or open, entry)
    end
  end
  local function texts()
    return vim.tbl_map(function(entry)
      return entry.text
    end, rest)
  end
  local function place(entries, below_finished_too)
    local dest = M.current_bottom(texts(), below_finished_too)
    for k, entry in ipairs(entries) do
      table.insert(rest, dest + k, entry)
    end
  end
  place(open, false)
  place(finished, true)
  local unspaced = M.current_unspaced_end(texts())
  if unspaced then
    table.insert(rest, unspaced + 1, { text = "" })
  end
  local cursor
  for k, entry in ipairs(rest) do
    if entry.at and entry.at > last then
      cursor = k
      break
    elseif entry.moved then
      cursor = k -- nothing followed: the last task moved
    end
  end
  return texts(), cursor or #rest, #open + #finished
end

--- A response form of ADR-013/040 (`lines`, default: the buffer's): the buffer `tn ask` opened (filetype
--- `markdown.todonauta_ask`), or any file with a question heading `## <n>. <question> (one|any)` (the parser's
--- QUESTION_HEADING and KIND_SUFFIX in todonauta/ask/form.py), so a form opened by hand counts too. No task list has such a
--- heading: their headings are `# Current`, `# Backlog` and dates.
function M.is_form(lines)
  if vim.bo.filetype:find("todonauta_ask", 1, true) then
    return true
  end
  return vim.iter(lines or vim.api.nvim_buf_get_lines(0, 0, -1, false)):any(function(l)
    local kind = l:match("^##%s+%d+%.%s+.*%((%a+)%)%s*$")
    return kind == "one" or kind == "any"
  end)
end

-- ---- the buffer --------------------------------------------------------------------------------------------------

--- Run an Ex command and put the view back, so the window does not scroll.
local function execute_in_place(cmdstring)
  local view = vim.fn.winsaveview()
  vim.cmd(cmdstring)
  vim.fn.winrestview(view)
end

--- A line without its `- [ ] ` box: what a mark leaves alone, so the line is found again after another writer changed its
--- status.
local function without_box(line)
  return (line:gsub("^%- %[.%]", ""):gsub("^ +", ""))
end

--- Before a mark is written: bring the buffer up to date with its file, because another writer (`tn todo`, a Claude session,
--- another nvim) may have changed it since nvim last looked, and the line under the cursor may be another one by then (a
--- task added above it). That is a module named `todo_merge` on the runtimepath, optional: its `sync(buf)` returns whether
--- it changed the buffer and how many lines it kept in two versions. The line is found again by its text, the nearest one
--- to the cursor, and the cursor put on it. Returns false, after saying why, when the line is gone or the merge kept two
--- versions of a line (to look at first): nothing is marked then. With no such module, true.
local function sync_before_mark()
  local has_merge, merge = pcall(require, "todo_merge")
  if not has_merge then
    return true
  end
  local buf = vim.api.nvim_get_current_buf()
  local want, col = without_box(vim.api.nvim_get_current_line()), vim.fn.col(".")
  local changed, conflicts = merge.sync(buf)
  if not changed then
    return true
  end
  if conflicts > 0 then
    vim.notify("edited here and elsewhere on the same lines, kept both: check them and retry (nothing marked)", vim.log.levels.WARN)
    return false
  end
  local near, found = vim.fn.line("."), nil
  for lnum, line in ipairs(vim.api.nvim_buf_get_lines(buf, 0, -1, false)) do
    if without_box(line) == want and (not found or math.abs(lnum - near) < math.abs(found - near)) then
      found = lnum
    end
  end
  if not found then
    vim.notify(("%q is not in the list any more after the changes made elsewhere: nothing marked"):format(want), vim.log.levels.WARN)
    return false
  end
  pcall(vim.api.nvim_win_set_cursor, 0, { found, col - 1 })
  return true
end

--- In a response form no key marks a task: a mark or a save there rewrites the answer (the order of the options is its
--- ranking) or half-sends it (`:wq` sends it). True, after a warning, when the buffer is a form; the done key flips an
--- option in place instead.
local function refuse_in_form()
  if not M.is_form() then
    return false
  end
  vim.notify("a response form: this key marks no task here (the done key flips an option in place)", vim.log.levels.WARN)
  return true
end

--- The checks before any key changes the list: not a response form, and the buffer up to date with its file. False, after
--- saying why, when the key must do nothing.
local function ready_to_mark()
  return not refuse_in_form() and sync_before_mark()
end

--- Mark the line under the cursor `status`, in the buffer only. A line that is no task becomes one.
local function mark_line(status)
  local view = vim.fn.winsaveview()
  vim.cmd(("silent! keepjumps keeppatterns s/^\\(- \\[.\\]\\)\\? */- [%s] /e"):format(status))
  vim.fn.winrestview(view)
  vim.cmd("silent! noh")
end

--- Save the file and split the undo there. `what` is what the buffer holds that a failed save leaves unsaved ("marked").
local function save_marked(what)
  -- pcall, not `silent!` alone: a guard on writes may abort one with a `throw`, which `silent!` does not swallow. The task
  -- is marked, not saved.
  local saved, err = pcall(vim.cmd, "silent! write")
  if not saved then
    local why = tostring(err):gsub("^.-Autocommands for [^:]*: ", "")
    vim.notify(what .. ", not saved: " .. why, vim.log.levels.WARN)
  end
  -- The mark is on disk, so `u` after a key that goes on to move the task must undo the move and not the mark (a buffer
  -- that differs from its file with no sign of it). A write splits the undo only with 'undofile' on; this does it always.
  vim.cmd("let &undolevels = &undolevels")
end

--- Mark the line under the cursor `status` and save the file, with no check before (`ready_to_mark`). A line that is no task
--- becomes one.
local function write_mark(status)
  mark_line(status)
  save_marked("marked")
  return true
end

--- Mark the task under the cursor `status` ("x", "f", "-", " ", "b", "w") and save the file. A line that is no task becomes
--- one. Returns false, after saying why, when nothing was marked (a response form; the list changed elsewhere): a key that
--- goes on to move the line, or to be repeated, must not.
function M.mark(status)
  return ready_to_mark() and write_mark(status)
end

--- Sink the line under the cursor to the end of its paragraph, the view kept. `}` stops on the blank line after the
--- paragraph, so the task goes below the line before it; a paragraph that ends the file has no blank line after it, `}` stops
--- on its last line, and `'}-1` would put the task one line short. A heading on that last line is no task: the task stays
--- above it.
local function sink_in_paragraph()
  local stop = vim.fn.line("'}")
  local text = vim.fn.getline(stop)
  local ends_file = stop == vim.fn.line("$") and text ~= "" and not text:match("^#")
  execute_in_place("move " .. (ends_file and stop or stop - 1))
end

--- Move the task under the cursor below line `dest` of `# Current`, the cursor on the task that followed it, so `.` takes
--- the next one.
local function move_into_current(dest)
  local here = vim.fn.line(".")
  execute_in_place("silent move " .. dest)
  -- the cursor stays on the line number it had, which now holds the task that followed the moved one when the task went
  -- down; when it went up (from Backlog) that task is one line further
  if dest <= here then
    vim.cmd("normal! j")
  end
  -- a blank line between the last task of Current and the next heading, as `tn todo fmt` writes it: a Current with no task,
  -- or one whose last task touched the heading, had none after the move. Not in execute_in_place (its view would undo the
  -- cursor shift) and before the repeat is set (vim-repeat replays only at the changedtick it saw).
  local last = M.current_unspaced_end(vim.api.nvim_buf_get_lines(0, 0, -1, false))
  if last then
    local cursor = vim.api.nvim_win_get_cursor(0)
    vim.api.nvim_buf_set_lines(0, last, last, false, { "" })
    if cursor[1] > last then
      cursor[1] = cursor[1] + 1
    end
    vim.api.nvim_win_set_cursor(0, cursor)
  end
end

--- Mark the task under the cursor `status` and put it where its key puts it: a task of the list's `# Backlog` goes into
--- `# Current`, below line `into(lines)` (the cursor on the next Backlog task); any other task, or one in a list with no
--- `# Current`, gets `in_place()` (nil: it stays). Marked before it moves and its section read after: a refused mark moves
--- nothing, and the sync before the mark may have put the cursor on another line. True when it marked.
local function mark_and_place(status, into, in_place)
  if not M.mark(status) then
    return false
  end
  local lines = vim.api.nvim_buf_get_lines(0, 0, -1, false)
  local dest = M.live_section(lines, vim.fn.line(".")) == "Backlog" and into(lines)
  if dest then
    move_into_current(dest)
  elseif in_place then
    in_place()
  end
  return true
end

--- Where a finished task ([x] [f] [w]) from Backlog goes: below every task of Current, with the finished ones.
local function below_current(lines)
  return M.current_bottom(lines, true)
end

-- ---- new tasks ----------------------------------------------------------------------------------------------------

--- What a new task keeps of the line it is made from, `rest` being the line without its `- [ ] ` box: a sibling keeps the
--- label path ("A: B: text" gives "A: B: ", a task with no label gives ""), a parent drops the last label of that path ("A: "),
--- and a child adds a level to the whole line ("A: B: text: "; an empty task gives an empty one).
local function sibling_of(rest)
  return rest:match("^(.*: )") or ""
end

local function parent_of(rest)
  return sibling_of(rest):sub(1, -3):match("^(.*: )") or ""
end

local function child_of(rest)
  local text = rest:gsub("[: ]*$", "")
  return text == "" and "" or text .. ": "
end

--- A new task next to the one under the cursor, `above` it or below. With `shape` it is a copy of that task cut down to what
--- `shape(text)` returns (the label path of a sibling, a parent, a child), else an empty one. Marked new, as `M.mark` marks
--- it, and cut down to its labels before the file is saved, so the disk never holds a whole copy of the task; then the cursor
--- goes to the end of the line. One undo step takes the new line away. False, after saying why, when nothing was made (a
--- response form: nothing is added to the answer; the list changed elsewhere): checked before the line is added, so no stray
--- line is left behind.
local function new_task(above, shape)
  if not ready_to_mark() then
    return false
  end
  vim.cmd(shape and (above and "copy -1" or "copy .") or (above and "put! _" or "put _"))
  mark_line(" ")
  if shape then
    local box, rest = vim.api.nvim_get_current_line():match("^(%- %[.%] )(.*)$")
    if box then
      vim.api.nvim_set_current_line(box .. shape(rest))
    end
  end
  save_marked("new task")
  vim.cmd("normal! $")
  return true
end

--- Gather the tasks of the paragraph (`ip`: the lines around the cursor up to a blank line) that hold the word under the
--- cursor, so they sit together. Unlike the `g//` macro that cut them into a register, put them above the paragraph's blank
--- line and split the paragraph with a new one, nothing leaves the paragraph, no blank line is added and no register is
--- touched. The word is matched literally and as a whole word (`art` is not in `start`), ignoring case like the labels of a
--- task. The tasks gather where the FIRST one is, in their order, and everything else keeps its place and order: the lines
--- between the first and the last match that do not hold the word go below the group. Only new tasks (`- [ ]`) are gathered:
--- a task of any other status that holds the word is like any other line, it stays put or goes below the group. Returns the
--- number of tasks gathered (0: fewer than two new tasks have the word, nothing changed) or nil when there is no word under
--- the cursor. The cursor follows the line it was on, wherever that line goes. `word` and `lnum` are for tests; the defaults
--- are the cursor's.
function M.gather_word(word, lnum)
  lnum = lnum or vim.fn.line(".")
  if not word then
    -- on a blank line expand() raises E348 instead of answering ""
    local ok, under = pcall(vim.fn.expand, "<cword>")
    word = ok and under or ""
  end
  if word == "" then
    return nil
  end
  local lines = vim.api.nvim_buf_get_lines(0, 0, -1, false)
  local function blank(i)
    return lines[i]:match("^%s*$") ~= nil
  end
  if blank(lnum) then
    return nil
  end
  local first, last = lnum, lnum
  while first > 1 and not blank(first - 1) do
    first = first - 1
  end
  while last < #lines and not blank(last + 1) do
    last = last + 1
  end
  local pattern = [[\c\V\<]] .. vim.fn.escape(word, [[\]]) .. [[\>]]
  local at, is_match = {}, {}
  for i = first, last do
    if lines[i]:match("^%s*[-*+] %[ %] ") and vim.fn.match(lines[i], pattern) >= 0 then
      table.insert(at, i)
      is_match[i] = true
    end
  end
  if #at < 2 then
    return 0
  end
  local span_first, span_last = at[1], at[#at]
  -- a line outside the span does not move, so the cursor stays there
  local out, rest, cursor_to, cursor_in_rest = {}, {}, lnum, nil
  for i = span_first, span_last do
    if is_match[i] then
      table.insert(out, lines[i])
      if i == lnum then
        cursor_to = span_first + #out - 1
      end
    else
      table.insert(rest, lines[i])
      if i == lnum then
        cursor_in_rest = #rest
      end
    end
  end
  if cursor_in_rest then
    cursor_to = span_first + #out + cursor_in_rest - 1
  end
  vim.list_extend(out, rest)
  if not vim.deep_equal(vim.api.nvim_buf_get_lines(0, span_first - 1, span_last, false), out) then
    vim.api.nvim_buf_set_lines(0, span_first - 1, span_last, false, out)
  end
  vim.api.nvim_win_set_cursor(0, { cursor_to, vim.api.nvim_win_get_cursor(0)[2] })
  return #at
end

-- ---- the keys ----------------------------------------------------------------------------------------------------

local function set_repeat(plug)
  -- vim-repeat is optional; replayed as typed keys, `.` runs the <Plug> mapping, whatever the prefix is
  pcall(vim.fn["repeat#set"], vim.keycode("<Plug>(todonauta-" .. plug .. ")"))
end

-- The actions: each returns true when it acted and has set the repeat. `mark_new` and `mark_done` are on their own because
-- the toggle runs the same code.
local actions = {}

function actions.mark_new()
  if M.mark(" ") then
    set_repeat("new")
    return true
  end
  return false
end

function actions.mark_done()
  -- a response form: flip the option in place (`tn ask`'s own toggle), nothing moves or is saved
  if M.is_form() then
    if not require("todonauta_ask").toggle(0) then
      vim.notify("not an option of this form: nothing marked (this key never moves or saves a form's line)", vim.log.levels.WARN)
    else
      set_repeat("done")
    end
    return true
  end
  -- sinks in its paragraph; a Backlog task goes to Current first, below its last task
  if mark_and_place("x", below_current, sink_in_paragraph) then
    set_repeat("done")
    return true
  end
  return false
end

function actions.doing()
  -- to the top of its paragraph; a Backlog task to the top of Current, where `tn todo start` puts it
  if mark_and_place("-", M.current_top, function()
    vim.cmd("move '{")
  end) then
    set_repeat("doing")
  end
end

function actions.failed()
  -- sinks in its paragraph; a Backlog task goes to Current first, below its last task
  if mark_and_place("f", below_current, sink_in_paragraph) then
    set_repeat("failed")
  end
end

function actions.wontdo()
  -- `[w]`, won't do (ADR-022): it sinks like `failed`
  if mark_and_place("w", below_current, sink_in_paragraph) then
    set_repeat("wontdo")
  end
end

function actions.blocked()
  -- in place, as `tn todo` leaves a task it blocks: `tn todo fmt` groups the [b] ones under the [-] ones. A Backlog task goes
  -- to Current, below its last unfinished task
  if mark_and_place("b", M.current_bottom) then
    set_repeat("blocked")
  end
end

function actions.done_and_sibling()
  -- checked before the copy: mark refuses a form too, but the copy would stay, an option added to the answer
  if refuse_in_form() then
    return
  end
  vim.cmd("copy -1") -- duplicate the current line
  if not M.mark("x") then
    return -- the copy stays in the buffer, unsaved, for the user to see
  end
  sink_in_paragraph()
  if M.mark(" ") then
    vim.cmd("normal! $T:C ")
    set_repeat("done-and-sibling")
  end
end

function actions.current_bottom()
  -- The bottom of Current: below its last open task ([ ], [-] or [b]), above the finished ones, which sink below the open
  -- ones. That is where `tn todo fmt` and `tn todo add --current` put a task. Found by heading, not by line number (a
  -- project's TODO.md may open with front matter). A Current with no open task: below the blank line under its heading.
  local dest = M.current_bottom(vim.api.nvim_buf_get_lines(0, 0, -1, false))
  if not dest then
    vim.notify("no `# Current` heading in this file", vim.log.levels.WARN)
    return
  end
  if vim.fn.line(".") == dest then
    return -- already the last open task: nothing moves, the cursor stays
  end
  move_into_current(dest)
  set_repeat("current-bottom")
end

-- Visual `<prefix>d`: the tasks of the selected lines go to the bottom of Current, in their order (`M.send_to_current`), as one
-- change (one `u`), the cursor on the line that followed. Like the Normal key it saves nothing. It sets no repeat: `.` after a
-- selection would act on another one (Visual `,mtA`, ADR-032, does not either), and vim-repeat replays only at the tick it saw.
function actions.current_bottom_selection()
  local a, b = vim.fn.line("v"), vim.fn.line(".")
  -- out of Visual mode first, so the notes below are not drawn over the selection
  vim.api.nvim_feedkeys(vim.keycode("<Esc>"), "nx", false)
  if refuse_in_form() then
    return
  end
  local old = vim.api.nvim_buf_get_lines(0, 0, -1, false)
  local new, cursor, count = M.send_to_current(old, math.min(a, b), math.max(a, b))
  if not new then
    vim.notify("no `# Current` heading in this file", vim.log.levels.WARN)
    return
  end
  if count == 0 then
    vim.notify("no task of the list in the selection", vim.log.levels.INFO)
    return
  end
  if vim.deep_equal(new, old) then
    return -- they are the last open tasks of Current already, in that order
  end
  -- only the lines between the first and the last that changed are replaced, so folds and marks elsewhere stay
  local head = 0
  while head < #old and head < #new and old[head + 1] == new[head + 1] do
    head = head + 1
  end
  local tail = 0
  while tail < #old - head and tail < #new - head and old[#old - tail] == new[#new - tail] do
    tail = tail + 1
  end
  vim.api.nvim_buf_set_lines(0, head, #old - tail, false, vim.list_slice(new, head + 1, #new - tail))
  vim.api.nvim_win_set_cursor(0, { cursor, 0 })
end

function actions.top()
  execute_in_place("move '{")
  set_repeat("top")
end

function actions.bottom()
  sink_in_paragraph()
  set_repeat("bottom")
end

function actions.backlog()
  execute_in_place("silent move /^# Backlog/+1")
  set_repeat("backlog")
end

-- Space Space toggles a task: a `- [x]` task gets the new key (back to new, in place), any other line the done key. A form's
-- line always goes to the done key, which flips its box or choice in place. `.` repeats the key it acted as, not the toggle.
function actions.toggle()
  if vim.api.nvim_get_current_line():match("^%- %[x%]") and not M.is_form() then
    actions.mark_new()
  else
    actions.mark_done()
  end
  vim.cmd("normal! j")
end

-- The keys that make a task: an empty one in insert mode (`task-*`), or a sibling, a parent or a child of the task under the
-- cursor, `-after` it or `-before` it, the cursor at the end of the line. `.` makes another.
local function new_task_action(plug, above, shape, insert)
  actions[plug] = function()
    if new_task(above, shape) then
      set_repeat(plug)
      if insert then
        vim.cmd("startinsert!")
      end
    end
  end
end
new_task_action("task-after", false, nil, true)
new_task_action("task-before", true, nil, true)
new_task_action("sibling-after", false, sibling_of)
new_task_action("sibling-before", true, sibling_of)
new_task_action("parent-after", false, parent_of)
new_task_action("parent-before", true, parent_of)
new_task_action("child-after", false, child_of)
new_task_action("child-before", true, child_of)

function actions.gather()
  -- gathering moves the options of a response form, and their order is its answer
  if refuse_in_form() then
    return
  end
  local n = M.gather_word()
  if n == nil then
    vim.notify("no word under the cursor", vim.log.levels.INFO)
  elseif n < 2 then
    vim.notify(("fewer than two new tasks of this paragraph have `%s`"):format(vim.fn.expand("<cword>")), vim.log.levels.INFO)
  else
    set_repeat("gather")
  end
end

function actions.today()
  if refuse_in_form() then
    return
  end
  local today = require("todonauta_today")
  today.config.command = M.config.command
  today.today()
end

-- plug name, key after the prefix, action, description
local KEYS = {
  { "doing", "-", actions.doing, "mark task doing" },
  { "new", "<Space>", actions.mark_new, "mark task new" },
  { "done", "x", actions.mark_done, "mark task done / toggle an option of a form in place" },
  { "failed", "f", actions.failed, "mark task failed" },
  { "wontdo", "w", actions.wontdo, "mark task won't do" },
  { "blocked", "b", actions.blocked, "mark task blocked" },
  { "done-and-sibling", "X", actions.done_and_sibling, "mark task done, and create sibling" },
  { "current-bottom", "d", actions.current_bottom, "task to the end of the open tasks of Current", visual = actions.current_bottom_selection },
  { "top", "k", actions.top, "task top" },
  { "bottom", "j", actions.bottom, "task bottom" },
  { "backlog", "l", actions.backlog, "task to backlog" },
  { "task-after", "n", actions["task-after"], "new task (after)" },
  { "task-before", "N", actions["task-before"], "new task (before)" },
  { "sibling-after", "s", actions["sibling-after"], "new sibling (after)" },
  { "sibling-before", "S", actions["sibling-before"], "new sibling (before)" },
  { "parent-after", "u", actions["parent-after"], "new parent (after)" },
  { "parent-before", "U", actions["parent-before"], "new parent (before)" },
  { "child-after", "c", actions["child-after"], "new child (after)" },
  { "child-before", "C", actions["child-before"], "new child (before)" },
  { "gather", "g", actions.gather, "gather the new tasks of the paragraph that have the word under the cursor" },
  { "today", "t", actions.today, "tidy the list: import, delegate, archive, rotate, fmt, then rank it" },
}

local function define_plugs()
  for _, key in ipairs(KEYS) do
    vim.keymap.set("n", "<Plug>(todonauta-" .. key[1] .. ")", key[3], { silent = true, desc = key[4] })
    if key.visual then
      vim.keymap.set("x", "<Plug>(todonauta-" .. key[1] .. ")", key.visual, { silent = true, desc = key[4] .. " (selected tasks)" })
    end
  end
  vim.keymap.set("n", "<Plug>(todonauta-toggle)", actions.toggle, { silent = true, desc = "toggle task done" })
end

-- the keys each buffer was given, so a second `setup` with another prefix takes the first one's away
local mapped = {}

local function attach(buf)
  for _, one in ipairs(mapped[buf] or {}) do
    pcall(vim.keymap.del, one[1], one[2], { buffer = buf })
  end
  mapped[buf] = {}
  local function map(lhs, plug, desc, mode)
    mode = mode or "n"
    vim.keymap.set(mode, lhs, "<Plug>(todonauta-" .. plug .. ")", { buffer = buf, remap = true, silent = true, desc = desc })
    table.insert(mapped[buf], { mode, lhs })
  end
  for _, key in ipairs(KEYS) do
    map(M.config.prefix .. key[2], key[1], key[4])
    if key.visual then
      map(M.config.prefix .. key[2], key[1], key[4] .. " (selected tasks)", "x")
    end
  end
  if M.config.toggle then
    map(M.config.toggle, "toggle", "toggle task done: the done key, or the new key on a [x] task")
  end
end

--- Map the keys in every markdown buffer, those already loaded included. Calling it again changes the settings.
function M.setup(opts)
  M.config = vim.tbl_extend("force", defaults, opts or {})
  define_plugs()
  vim.api.nvim_create_autocmd("FileType", {
    group = vim.api.nvim_create_augroup("todonauta_keys", { clear = true }),
    pattern = "markdown",
    desc = "todonauta: the task keys",
    callback = function(args)
      attach(args.buf)
    end,
  })
  for _, buf in ipairs(vim.api.nvim_list_bufs()) do
    if vim.api.nvim_buf_is_loaded(buf) and vim.bo[buf].filetype:find("markdown", 1, true) then
      attach(buf)
    end
  end
end

return M
