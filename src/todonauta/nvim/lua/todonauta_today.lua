-- `,mtt` on a project's `TODO.md` (ADR-068): the list's own tidy-up, one key.
--
--   require("todonauta_keys").setup({ command = { "tn", "todo" } })   -- `command` is the default
--   require("todonauta_today").today()                                -- what `<prefix>t` calls
--
-- The steps run on the file, in the folder of the buffer's `TODO.md`, so `tn todo` finds the list there and its own
-- `config.toml` says everything else (the sorter among it): the plugin names no path.
--
--   * `import`    merges the tasks other tools queued in `todo.d/` next to the list
--   * dedupe      in Lua, right after the import, which may have queued a task twice: the task lines of Current and Backlog
--                 keep their first copy. Blank lines, headings and the dated sections below the list (which repeat a task in
--                 progress on purpose) are never looked at
--   * `delegate`  moves the open tasks whose first label names another project to that project's `todo.d/`
--   * `archive`   moves the finished tasks under a dated section below the list
--   * `rotate`    moves the dated sections older than 30 days out of the file
--   * `fmt`       groups each section as in progress, open, done (keeps your order)
--
-- Then the buffer is reloaded, the keys typed and the pastes made while nvim waited are thrown away (not for what is typed
-- during the ranking below), and when Current or Backlog has two or more open tasks `sort` runs in the background: it may
-- wait minutes for you to compare tasks in the sorter's own pane, so nvim stays usable. It writes nothing when the file
-- changed meanwhile. Edits made in the buffer meanwhile win over the sort's order: the buffer is saved and the sort runs again
-- on it (the comparisons are cached). What the sorter's `[e]` key changed (tasks dropped, reworded, added) is not lost: it is
-- read from the sorted file against the text the sort started from and merged into the buffer, three-way (`todonauta_merge`),
-- the buffer's text first where both changed the same lines; the note says what was kept and `(N clash: check)` for those. The
-- sort outlives this nvim, so its pid is kept in a file per list folder and no `,mtt` runs on that list while that process is
-- alive. A sort started anywhere else (a shell, a Claude session) leaves no such file: `tn todo sort --check` asks the lock every
-- sort takes (ADR-074) before any step, so `,mtt` does not rewrite the list under it either.
--
-- One note says what happened (a second message would raise a hit-enter prompt). With no `sorter` in config.toml nothing is
-- ranked and the note says how to set one.
local M = {}

local levels = vim.log.levels
local merge = require("todonauta_merge")

M.config = { command = { "tn", "todo" } }

-- Replaced by the tests.
M.system = vim.system

-- The running `sort` (a vim.system object), or nil. While it runs, a second `,mtt` would rewrite the file under it and make
-- it write nothing.
M.sorting = nil

-- A sort outlives the nvim that started it (a vim.system child is not killed when nvim exits), so its pid is also kept in a
-- file, one per list folder: another nvim, or this one after a restart, sees it. Outside the project, so it never shows in
-- `git status`. Replaced by the tests.
M.lock_dir = vim.fn.stdpath("state") .. "/todonauta_sort"

--- Throws away the keys waiting to be read: what was typed while nvim waited for the steps is otherwise run on the list just
--- reloaded (a `dd` deleting its first task). Not while a register is executing: the waiting keys are then the rest of the
--- macro. Replaced by the tests.
function M.discard_typeahead()
  if vim.fn.reg_executing() ~= "" then
    return
  end
  -- bounded: under `:normal`, getchar(0) never runs dry (it answers <Esc> once the keys are used up)
  for _ = 1, 1000 do
    if vim.fn.getchar(0) == 0 then
      return
    end
  end
end

local paste_windows, kept_paste = 0, nil

--- Throws away the pastes that came in while nvim waited: the terminal sends a paste as one event, not as keys, so
--- `discard_typeahead` does not see it. Those events are queued already and run before the callback scheduled here, so
--- `vim.paste` drops them until then; a paste that comes in after that lands as usual. Replaced by the tests.
function M.discard_pastes()
  if paste_windows == 0 then
    kept_paste = vim.paste
    vim.paste = function()
      return false
    end
  end
  paste_windows = paste_windows + 1 -- counted: two `,mtt` in one macro open two windows before the first one closes
  vim.schedule(function()
    paste_windows = paste_windows - 1
    if paste_windows == 0 then
      vim.paste = kept_paste
    end
  end)
end

--- Is `name` a project's task list: a file called `TODO.md`?
function M.is_project_list(name)
  return name ~= nil and name ~= "" and vim.fs.basename(name) == "TODO.md"
end

-- One screen line: a longer message would raise a hit-enter prompt.
local function one_line(text)
  text = vim.trim(text):gsub("%s*\n%s*", " | ")
  local max = vim.o.columns - 12
  if vim.fn.strchars(text) > max then
    text = vim.fn.strcharpart(text, 0, max - 1) .. "…"
  end
  return text
end

-- The first line of what a command said, or `fallback`.
local function first_line(text, fallback)
  local line = vim.trim(vim.split(vim.trim(text or ""), "\n", { plain = true })[1] or "")
  return line ~= "" and line or fallback
end

-- The command of a verb: `tn todo <verb> [...]`. vim.system raises (ENOENT) instead of returning a code when the command
-- cannot be started.
local function verb(args)
  local cmd = vim.list_extend(vim.deepcopy(M.config.command), args)
  return cmd
end

local function run(args, dir)
  local ok, res = pcall(function()
    return M.system(verb(args), { cwd = dir, text = true }):wait()
  end)
  if not ok then
    return { code = -1, stdout = "", stderr = tostring(res) }
  end
  return res
end

-- ---- the dedupe ----------------------------------------------------------------------------------------------------

--- Drop the repeated task lines of the list in `file` (Current and Backlog, the part `tn todo` reads: down to the first
--- heading that is neither): a task line equal to an earlier one goes, the first stays where it is. Writes the file only
--- when something repeats. Returns the number of lines dropped, or nil and a warning when it could not look.
function M.drop_repeated_tasks(file)
  local read, lines = pcall(vim.fn.readfile, file)
  if not read then
    return nil, "duplicates not checked: " .. tostring(lines)
  end
  local seen, drop, count = {}, {}, 0
  for i, line in ipairs(lines) do
    local heading = line:match("^# (.*)")
    if heading and heading ~= "Current" and heading ~= "Backlog" then
      break
    end
    if line:match("^%- %[.%] ") then
      if seen[line] then
        drop[i] = true
        count = count + 1
      else
        seen[line] = true
      end
    end
  end
  if count == 0 then
    return 0
  end
  local out = {}
  for i, line in ipairs(lines) do
    if not drop[i] then
      table.insert(out, line)
    end
  end
  -- writefile answers -1 for a file it could not write (and raises for some failures)
  local wrote, status = pcall(vim.fn.writefile, out, file)
  if not wrote or status ~= 0 then
    return nil, "duplicates not removed: " .. (wrote and "the file could not be written" or tostring(status))
  end
  return count
end

-- ---- the sort lock -----------------------------------------------------------------------------------------------------

--- The lock file of the list in folder `dir`.
function M.lock_file(dir)
  return M.lock_dir .. "/" .. vim.fn.sha256(vim.uv.fs_realpath(dir) or dir):sub(1, 16)
end

--- Is `pid` a `todo sort`? A process that is gone or a pid reused by something else is not. Replaced by the tests.
function M.sort_alive(pid)
  local ok, res = pcall(function()
    return vim.system({ "ps", "-p", tostring(pid), "-o", "command=" }, { text = true }):wait()
  end)
  -- `/path/python /path/tn todo sort Backlog`: the interpreter comes first, so match inside the line
  return ok and res.code == 0 and (res.stdout or ""):find("todo%s+sort") ~= nil
end

--- The pid of a live sort of the list in `dir` that this nvim did not start, or nil. The file of a sort that is gone (its nvim
--- was not around to remove it) is stale: it is removed here, or the list stays locked.
local function foreign_sort(dir)
  local file = M.lock_file(dir)
  local ok, lines = pcall(vim.fn.readfile, file)
  if not ok then
    return nil
  end
  local pid = tonumber(lines[1])
  if pid and M.sort_alive(pid) then
    return pid
  end
  vim.uv.fs_unlink(file)
  return nil
end

--- What `tn todo sort --check` says when a sort of the list in `dir` holds the sort lock, whoever started it (a shell, Claude,
--- another nvim: ADR-074's flock is the one thing every sort takes), or nil when the lock is free. nil too when the answer
--- cannot be had (a `tn` that has no `--check` says "unrecognized arguments", exit 2; one that cannot start is the first step's
--- error): `,mtt` goes on, as before this check, and the sort's own lock still refuses a second sort. Exit 1 is a refusal:
--- the lock is held, or cannot be taken (a guard that turns itself off would hide the overlap, ADR-074).
function M.running_sort(dir)
  local res = run({ "sort", "--check" }, dir)
  if res.code ~= 1 then
    return nil
  end
  return first_line((res.stderr or "") .. (res.stdout or ""), "a sort of this list is running")
end

local function write_lock(dir, pid)
  if not pid then
    return
  end
  -- no lock is better than no sort: it runs either way
  pcall(function()
    vim.fn.mkdir(M.lock_dir, "p")
    vim.fn.writefile({ tostring(pid) }, M.lock_file(dir))
  end)
end

-- Only the lock of this pid: a sort that ended late must not remove the lock of a newer one.
local function release_lock(dir, pid)
  local ok, lines = pcall(vim.fn.readfile, M.lock_file(dir))
  if ok and pid and tonumber(lines[1]) == pid then
    vim.uv.fs_unlink(M.lock_file(dir))
  end
end

-- ---- the sort ------------------------------------------------------------------------------------------------------------

--- The section of each line of `lines` ("Current" or "Backlog", nil for any other line): the list itself, as `tn todo` reads
--- it. The list ends at the first heading that is neither, so a `# Backlog` under a dated section (a copy) is not one.
local function live_sections(lines)
  local sections, section, ended = {}, nil, false
  for i, line in ipairs(lines) do
    if line:match("^# ") then
      section = line:sub(3)
      ended = ended or (section ~= "Current" and section ~= "Backlog")
    end
    sections[i] = (not ended and section) or nil
  end
  return sections
end

--- The sections of the buffer that have something to rank, in the order `sort` ranks them: Current, then Backlog, each with
--- two or more open tasks (fewer have nothing to rank).
function M.sections_to_sort(buf)
  local lines = vim.api.nvim_buf_get_lines(buf, 0, -1, false)
  local sections, open, need = live_sections(lines), { Current = 0, Backlog = 0 }, {}
  for i, line in ipairs(lines) do
    local section = sections[i]
    if section and line:match("^%- %[ %] ") then
      open[section] = open[section] + 1
    end
  end
  for _, section in ipairs({ "Current", "Backlog" }) do
    if open[section] >= 2 then
      table.insert(need, section)
    end
  end
  return need
end

local function sections_label(sections)
  return table.concat(sections, " and ")
end

--- The text of a task line without its `- [ ] `.
local function task_text(line)
  return (vim.trim(line):gsub("^%- %[.%] ", ""))
end

--- One part of a note for the tasks the options edited with `[e]` dropped and wrote: `[e]: 1 removed, 2 added | removed: a |
--- added: b | added: c`. The removed come first: a removed task is gone from the list, an added one is new. Returned in two
--- parts, `head` (the counts, then `extra`, what must not be missed) and `tail` (` | removed: a | added: b`, "" when there are
--- none), for a caller that puts more text between them: a note is cut at its end, so the task texts are what can go.
local function report_text(n_removed, n_added, removed, added, extra)
  local tail = {}
  for _, text in ipairs(removed) do
    table.insert(tail, " | removed: " .. text)
  end
  for _, text in ipairs(added) do
    table.insert(tail, " | added: " .. text)
  end
  return ("[e]: %d removed, %d added%s"):format(n_removed, n_added, extra or ""), table.concat(tail)
end

--- The task lines `after` lacks (removed) and the ones it has that `before` lacks (added), as exact lines counted with their
--- repeats and in the order of the text they come from: what changed in the tasks, not their order. A sort that reorders the
--- open tasks changes none; one whose `[e]` edit dropped, reworded or added some does. A task has no id, so a reworded task is
--- one removed and one added.
local function task_changes(before, after)
  local count = {}
  for _, line in ipairs(before) do
    if line:match("^%- %[.%] ") then
      count[line] = (count[line] or 0) + 1
    end
  end
  local added = {}
  for _, line in ipairs(after) do
    if line:match("^%- %[.%] ") then
      if (count[line] or 0) > 0 then
        count[line] = count[line] - 1
      else
        table.insert(added, line)
      end
    end
  end
  local removed = {}
  for _, line in ipairs(before) do
    if line:match("^%- %[.%] ") and (count[line] or 0) > 0 then
      count[line] = count[line] - 1
      table.insert(removed, line)
    end
  end
  return removed, added
end

--- Where the open tasks of the section `name` end in `lines` (the index a new one goes to): after the last, else after the
--- heading and its blank line, else the end of the list.
local function open_end(lines, name)
  local sections, heading, last = live_sections(lines), nil, nil
  for i, line in ipairs(lines) do
    if sections[i] == name then
      if line == "# " .. name then
        heading = i
      elseif line:match("^%- %[ %] ") then
        last = i
      end
    end
  end
  if last then
    return last + 1
  elseif heading then
    return heading + 1 + (lines[heading + 1] == "" and 1 or 0)
  end
  return #lines + 1
end

--- `base` with the tasks of `removed` taken out and those of `added` put in, every other line where it was: the file the sort
--- wrote (`sorted`) as if it had not reordered the tasks. The added ones go to the section they are in in `sorted` (the
--- Backlog when that is not a list section), each section's at the place of the first task removed from it (a reword is a
--- replacement in place, so a buffer that rewords the same task the same way meets it there), else the end of its open tasks
--- (the next sort ranks them again).
local function without_order(base, removed, added, sorted)
  local gone = {}
  for _, line in ipairs(removed) do
    gone[line] = (gone[line] or 0) + 1
  end
  local base_sections = live_sections(base)
  local out, at = {}, {}
  for i, line in ipairs(base) do
    if (gone[line] or 0) > 0 then
      gone[line] = gone[line] - 1
      local section = base_sections[i] or "Backlog"
      at[section] = at[section] or #out + 1
    else
      table.insert(out, line)
    end
  end
  local sorted_sections, section_of = live_sections(sorted), {}
  for i, line in ipairs(sorted) do
    if sorted_sections[i] and not section_of[line] then
      section_of[line] = sorted_sections[i]
    end
  end
  local groups, order = {}, {}
  for _, line in ipairs(added) do
    local section = section_of[line] or "Backlog"
    if not groups[section] then
      groups[section] = {}
      table.insert(order, section)
    end
    table.insert(groups[section], line)
  end
  -- from the bottom up, so a place stays where it was worked out
  local places = {}
  for _, section in ipairs(order) do
    table.insert(places, { at = at[section] or open_end(out, section), lines = groups[section] })
  end
  table.sort(places, function(a, b)
    return a.at > b.at
  end)
  for _, place in ipairs(places) do
    for i, line in ipairs(place.lines) do
      table.insert(out, place.at + i - 1, line)
    end
  end
  return out
end

--- What the options edited with `[e]` in the sorter changed, from what `sort` printed (`options edited with [e] (<section>):
--- N removed, M added`, then a `  removed: <task>` line for each task the edit dropped and a `  added:   <task>` line for each
--- it wrote), folded into one part of a note: `[e]: 1 removed, 2 added | removed: a | added: b`. nil when the sort printed no
--- report (nothing was edited).
function M.edit_report(stdout)
  local removed, added, n_removed, n_added, in_block = {}, {}, 0, 0, false
  for _, line in ipairs(vim.split(stdout or "", "\n", { plain = true })) do
    local r, a = line:match("^options edited with %[e%] %(.-%): (%d+) removed, (%d+) added$")
    if r then
      n_removed, n_added, in_block = n_removed + r, n_added + a, true
    elseif in_block then
      local gone = line:match("^  removed: (.*)")
      local new = line:match("^  added: +(.*)")
      if gone then
        table.insert(removed, task_text(gone))
      elseif new then
        table.insert(added, task_text(new))
      else
        in_block = false -- the report is over: `sorted <path>` and the head come next
      end
    end
  end
  if n_removed + n_added == 0 then
    return nil
  end
  local head, tail = report_text(n_removed, n_added, removed, added)
  return head .. tail
end

local function sorted_note(stdout, label)
  local report = M.edit_report(stdout)
  return one_line(label .. " sorted" .. (report and ("; " .. report) or ""))
end

--- What `keep_edits` merged, for a note, in two parts (`report_text`): `kept [e]: 1 removed, 1 added`, with `(N clash: check)`
--- after the counts when the buffer and the sort changed the same lines, and ` | removed: a | added: b`. The first goes at the
--- front of the note and the second at its end, so a cut at the screen width takes the task texts and never the warning. nil
--- when nothing was merged.
local function kept_note(kept)
  if not kept then
    return nil
  end
  local extra = kept.clashes > 0 and (" (%d clash: check)"):format(kept.clashes) or nil
  local head, tail = report_text(#kept.removed, #kept.added, vim.tbl_map(task_text, kept.removed), vim.tbl_map(task_text, kept.added), extra)
  return "kept " .. head, tail
end

--- The unsaved edits win over a sort that finished under them: the sorted file is loaded (that is what makes nvim take the
--- file's new timestamp, so the next write asks nothing) and the buffer's own text is put back as edits, behind an undo break.
--- The sort wrote more than an order when its `[e]` key was used (tasks dropped, reworded, added): `base`, the text the sort
--- started from, says which, and those changes are merged into the buffer (`todonauta_merge`: three-way, the buffer's edits
--- first when both touched the same lines) or they would come back or vanish. The cursor of every window on the buffer stays
--- on its task. Returns nil, or what was merged: `{ removed = {..}, added = {..}, clashes = N }` (`clashes`: the places where
--- the buffer and the sort changed the same lines).
local function keep_edits(buf, base)
  local mine = vim.api.nvim_buf_get_lines(buf, 0, -1, false)
  local cursors = {}
  for _, win in ipairs(vim.fn.win_findbuf(buf)) do
    cursors[win] = vim.api.nvim_win_get_cursor(win)
  end
  local sorted
  vim.api.nvim_buf_call(buf, function()
    vim.cmd("silent edit!")
    -- an undo break, in this buffer (the current one is often another): `u` takes back the edits, not the reload too
    vim.o.undolevels = vim.o.undolevels
    sorted = vim.api.nvim_buf_get_lines(buf, 0, -1, false)
  end)
  local lines, kept = mine, nil
  local removed, added = task_changes(base, sorted)
  if #removed + #added > 0 then
    local merged, clashes = merge.merge3(base, mine, without_order(base, removed, added, sorted))
    lines, kept = merged, { removed = removed, added = added, clashes = clashes }
  end
  vim.api.nvim_buf_set_lines(buf, 0, -1, false, lines)
  for win, pos in pairs(cursors) do
    if vim.api.nvim_win_is_valid(win) and vim.api.nvim_win_get_buf(win) == buf then
      local row = kept and merge.map_row(mine, lines, pos[1]) or pos[1]
      pcall(vim.api.nvim_win_set_cursor, win, { row, pos[2] })
    end
  end
  return kept
end

--- Rank the `sections` (`sections_to_sort`, not empty) in the background, and reload the buffer when it is done. `sort` ranks
--- every section of the list that has two open tasks, so it is told the section when only one has, and nothing when both have.
local function sort_lists(buf, dir, sections)
  local label = sections_label(sections)
  local args = { "sort" }
  if #sections == 1 then
    table.insert(args, sections[1])
  end
  -- Looked up here, not in the exit callback: that runs in a fast event context, where a first `require` could run module code
  -- that calls the API. `todo_merge` is optional: without it there is nothing to hold.
  local has_todo_merge, todo_merge = pcall(require, "todo_merge")
  local hold = has_todo_merge and todo_merge.hold or {}
  -- The text this sort starts from (the buffer is saved and equal to the file by now, also on a rerun): what tells, when it
  -- ends, the tasks its `[e]` edit changed from the order it gave them. Per call, in the closure below: a rerun starts from the
  -- buffer as the first one's end left it.
  local base = vim.api.nvim_buf_get_lines(buf, 0, -1, false)
  local started, handle = pcall(function()
    local sort
    sort = M.system(verb(args), { cwd = dir, text = true }, function(res)
      -- From the exit to the scheduled handler below, nvim may notice the sorted file first (FocusGained, CursorHold):
      -- `todo_merge` leaves it alone, the handler deals with it.
      hold[buf] = true
      vim.schedule(function()
        hold[buf] = nil -- first, so every path releases it
        M.sorting = nil
        release_lock(dir, sort and sort.pid)
        if res.code ~= 0 then
          local said = (res.stderr or "") .. (res.stdout or "")
          if said:find("no sorter:", 1, true) then
            -- not a failure: this list has no sorter to rank with
            vim.notify(one_line(label .. " not ranked: " .. first_line(said, "no sorter")), levels.INFO)
            return
          end
          -- A refused sort writes nothing, and the `[e]` edits it had are lost with it: what it printed of them is the only
          -- record of what to redo. It goes first: the error after it is long and the note is cut at the screen width.
          local report = M.edit_report(res.stdout)
          vim.notify(one_line("tn todo sort: " .. (report and (report .. " | " .. (res.stderr or "")) or said)), levels.ERROR)
        elseif not vim.api.nvim_buf_is_valid(buf) then
          vim.notify(sorted_note(res.stdout, label), levels.INFO)
        elseif vim.bo[buf].modified then
          -- The edits win and the sort's order is dropped: the buffer is saved and the sort runs again on it. The comparisons
          -- are cached, so it asks only about what the edits touched. What the sorter's `[e]` key changed is not dropped: the
          -- tasks it dropped, reworded or added are merged into the buffer (`keep_edits`) and the note names them. The stdout
          -- report is not read here: the file says it, and the second sort reports its own `[e]` edit when it ends. The note
          -- is one line cut at the screen width: the counts and clashes (`lead`) first, the task texts (`tail`) last, the
          -- explanation between, so a cut takes the texts and never a warning.
          local lead, tail = kept_note(keep_edits(buf, base))
          local about = lead and (lead .. "; ") or ""
          tail = tail or ""
          local again = M.sections_to_sort(buf)
          if #again == 0 then
            vim.notify(
              one_line(
                lead and (label .. ": " .. about .. "the unsaved edits left fewer than two open tasks to rank: nothing to sort again" .. tail)
                  or (label .. " sorted, but the unsaved edits left fewer than two open tasks to rank: they are kept, nothing to sort again")
              ),
              levels.INFO
            )
            return
          end
          local saved, err = pcall(vim.api.nvim_buf_call, buf, function()
            vim.cmd("silent update")
          end)
          if not saved then
            vim.notify(
              one_line("TODO.md not saved, no second sort (edits kept" .. (lead and ("; " .. lead .. tail) or "") .. "): " .. tostring(err)),
              levels.WARN
            )
            return
          end
          vim.notify(
            one_line(sections_label(again) .. ": " .. about .. "edits made while it was sorted, sorting again (the comparisons are cached)" .. tail),
            levels.INFO
          )
          sort_lists(buf, dir, again)
        else
          vim.api.nvim_buf_call(buf, function()
            vim.cmd("silent edit")
          end)
          vim.notify(sorted_note(res.stdout, label), levels.INFO)
        end
      end)
    end)
    return sort
  end)
  if not started then
    vim.notify(one_line("tn todo sort: " .. tostring(handle)), levels.ERROR)
    return false
  end
  M.sorting = handle
  write_lock(dir, handle.pid)
  return true
end

-- ---- ,mtt -------------------------------------------------------------------------------------------------------------------

--- `,mtt` on the current buffer (a project's `TODO.md`). Returns true when it ran to the end.
function M.today()
  local buf = vim.api.nvim_get_current_buf()
  local file = vim.api.nvim_buf_get_name(buf)
  if not M.is_project_list(file) then
    vim.notify("not a project TODO.md", levels.WARN)
    return false
  end
  if M.sorting then
    vim.notify("this list is still being sorted (compare the tasks in the sorter's pane)", levels.WARN)
    return false
  end
  -- a sort started by another nvim (or by this one before it was closed) is just as much in the way
  local dir = vim.fs.dirname(file)
  local other = foreign_sort(dir)
  if other then
    vim.notify(
      one_line(("a sort of this list is already running (pid %d, not from this nvim): compare the tasks in its pane"):format(other)),
      levels.WARN
    )
    return false
  end
  -- and one started outside nvim (a shell, Claude) holds only `tn`'s lock: asked before the buffer is saved or any step runs
  local running = M.running_sort(dir)
  if running then
    vim.notify(one_line(",mtt did nothing: " .. running:gsub("^tn todo: ", "")), levels.WARN)
    return false
  end

  -- The steps rewrite the file, so what is in the buffer goes to disk first. Nothing is reloaded when that fails: the buffer
  -- would lose the edits the write could not save.
  local saved, err = pcall(vim.cmd, "silent update")
  if not saved then
    vim.notify(one_line("TODO.md not saved, nothing done: " .. tostring(err)), levels.ERROR)
    return false
  end

  local steps = { "import", "delegate", "archive", "rotate", "fmt" }
  -- what went wrong without stopping `,mtt`: shown first in the one final note
  local warnings = {}
  local ok, merged, deduped, delegated, archived, rotated = true, nil, nil, nil, nil, nil
  for _, sub in ipairs(steps) do
    local res = run({ sub }, dir)
    if res.code ~= 0 then
      ok = false
      vim.notify(one_line(("tn todo %s: %s"):format(sub, (res.stderr or "") .. (res.stdout or ""))), levels.ERROR)
      break
    end
    if sub == "import" then
      -- "imported N task(s) from todo.d/" or "nothing to import from todo.d/"
      merged = vim.split(res.stdout or "", "\n", { plain = true })[1]
      -- the cheap check first: a task queued twice is one task for everything after this. A failure is a warning, the list
      -- stays as it was
      local dropped, why = M.drop_repeated_tasks(file)
      if dropped and dropped > 0 then
        deduped = ("removed %d repeated task(s)"):format(dropped)
      elseif why then
        table.insert(warnings, why)
      end
    elseif sub == "delegate" then
      -- "delegated N task(s) to other projects: Money 2" or "nothing to delegate to other projects" (not worth a note). A
      -- task that could not be queued stays in the list and is named on stderr, exit 0: a warning
      local line = vim.split(res.stdout or "", "\n", { plain = true })[1]
      if line and line:match("^delegated ") then
        delegated = line
      end
      if vim.trim(res.stderr or "") ~= "" then
        table.insert(warnings, first_line(res.stderr, ""))
      end
    elseif sub == "archive" then
      -- "archived N done, dropped or moved task(s) under a dated section: a | b" or "nothing to archive": the count is
      -- enough here, the texts are in the new section (and `u` undoes it)
      local count = (res.stdout or ""):match("^archived (%d+) ")
      if count then
        archived = ("archived %s done"):format(count)
      end
    elseif sub == "rotate" then
      -- "rotated N dated section(s) older than 30 days into todo.archive/: a | b" or "nothing to rotate"
      local count = (res.stdout or ""):match("^rotated (%d+) ")
      if count then
        rotated = ("rotated %s old section(s)"):format(count)
      end
    end
  end

  -- Reload also after a failure: a verb may have written part of what it did.
  vim.cmd("silent edit")
  vim.fn.cursor(1, 1)
  vim.fn.search("^- ", "W")
  -- nvim waited for the steps above: the keys typed meanwhile are still waiting and would edit the list just reloaded. A
  -- paste made then waits in the event queue instead and would land the same way. Here and not after the ranking below: that
  -- one runs in the background and what is typed or pasted during it is wanted. Not on the early returns above either:
  -- nothing waited there.
  M.discard_typeahead()
  M.discard_pastes()
  if ok then
    local parts = {}
    -- "" for a step with nothing to say: ipairs stops at the first nil
    for _, part in ipairs({ table.concat(warnings, " | "), merged or "", deduped or "", delegated or "", archived or "", rotated or "" }) do
      if part ~= "" then
        table.insert(parts, part)
      end
    end
    -- the ranking runs after the note: it waits for the sorter's pane, and the buffer is reloaded again
    local to_sort = M.sections_to_sort(buf)
    if #to_sort > 0 and sort_lists(buf, dir, to_sort) then
      table.insert(parts, "sorting " .. sections_label(to_sort))
    end
    if #parts > 0 then
      vim.notify(one_line(table.concat(parts, " | ")), #warnings > 0 and levels.WARN or levels.INFO)
    end
  end
  return ok
end

return M
