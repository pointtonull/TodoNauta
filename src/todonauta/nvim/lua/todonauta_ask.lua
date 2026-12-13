-- The response form's keys (ADR-013, ADR-040): toggle the mark on an option line, in place.
--
-- `( )` is pick one, so marking a line unmarks the others of its question; `[ ]` is pick any, so a line flips alone.
-- The line never moves: its place in the file is the user's ranking, and a key that moved it (the live `,mtx` moves a
-- task line to the done end) would change the answer.
local M = {}

local OPTION = "^(%s*[-*+]%s+)([(%[])(.-)([)%]])(.*)$"

-- A line the parser would read as an option (todonauta.ask.form), as a table, or nil.
local function parse(line)
  local lead, open, inner, close, rest = line:match(OPTION)
  if not lead or #inner > 2 then
    return nil
  end
  if close ~= (open == "(" and ")" or "]") then
    return nil
  end
  local mark = inner:match("^%s*(.-)%s*$")
  if mark ~= "" and mark ~= "x" and mark ~= "X" then
    return nil
  end
  return { lead = lead, open = open, close = close, marked = mark ~= "", rest = rest }
end

local function write(option, marked)
  return option.lead .. option.open .. (marked and "x" or " ") .. option.close .. option.rest
end

-- The first and last line of the question that holds `lnum`: what follows its heading, up to the next heading.
local function section(lines, lnum)
  local first, last = 1, #lines
  for i = lnum, 1, -1 do
    if lines[i]:match("^#+%s") then
      first = i + 1
      break
    end
  end
  for i = lnum + 1, #lines do
    if lines[i]:match("^#+%s") then
      last = i - 1
      break
    end
  end
  return first, last
end

-- Free text starts at `Notes:` and runs to the next heading: a line there is never an option.
local function in_notes(lines, first, lnum)
  for i = first, lnum do
    if lines[i]:lower():match("^%s*notes:") then
      return true
    end
  end
  return false
end

-- Toggle the option on line `lnum` of buffer `buf` (default: the cursor's line). Returns whether it was an option.
function M.toggle(buf, lnum)
  buf = buf or 0
  lnum = lnum or vim.api.nvim_win_get_cursor(0)[1]
  local lines = vim.api.nvim_buf_get_lines(buf, 0, -1, false)
  local here = lines[lnum] and parse(lines[lnum])
  if not here then
    return false
  end
  local first, last = section(lines, lnum)
  if in_notes(lines, first, lnum) then
    return false
  end
  local changes = { [lnum] = write(here, not here.marked) }
  if here.open == "(" and not here.marked then
    for i = first, last do
      local other = i ~= lnum and parse(lines[i])
      if other and other.open == "(" and other.marked then
        changes[i] = write(other, false)
      end
    end
  end
  for i, text in pairs(changes) do
    vim.api.nvim_buf_set_lines(buf, i - 1, i, false, { text })
  end
  return true
end

-- The form must fill its pane when the opener maximizes it after nvim has started (a split helper that opens the form in
-- a tab behind and then brings it to the front does). nvim 0.11 stops listening for SIGWINCH as soon as the terminal says it supports in-band resize
-- reports (DEC mode 2048), but sends the CSI ?2048h that turns them on only with its next screen update. In a tab behind,
-- iTerm2 answers late, after nvim's first draw, so nothing sends it: the maximize then reaches nvim by neither path and
-- the form stays at the split's old size. The reply to nvim's own background-colour query always comes after that answer,
-- so a full redraw on the first TermResponse sends the CSI ?2048h at once.
function M.keep_size_in_step()
  vim.api.nvim_create_autocmd("TermResponse", {
    group = vim.api.nvim_create_augroup("todonauta_ask_size", { clear = true }),
    once = true,
    desc = "tn ask: send nvim's pending mode-2048 request, so a maximize resizes the form",
    callback = function()
      vim.cmd("redraw!")
    end,
  })
end

-- Buffer-local keys: Enter, and the keys of $TN_ASK_KEYS, separated by spaces (the user's own `,mtx`, say; a key with a
-- space in it is written <Space>).
function M.setup(buf)
  M.keep_size_in_step()
  local keys = { "<CR>" }
  for key in (vim.env.TN_ASK_KEYS or ""):gmatch("%S+") do
    keys[#keys + 1] = key
  end
  for _, key in ipairs(keys) do
    vim.keymap.set("n", key, function()
      if not M.toggle(buf) and key == "<CR>" then
        vim.cmd("normal! +") -- Enter's own job elsewhere in the form
      end
    end, { buffer = buf, silent = true, desc = "tn ask: toggle the mark on this option" })
  end
end

return M
