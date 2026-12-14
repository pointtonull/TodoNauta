-- A line-by-line three-way merge, over nvim's own diff (xdiff), for the plugin's `,mtt` (ADR-068): when a background sort ends
-- over a buffer with unsaved edits, the edits win over the sort's order, but what the sorter's `[e]` key changed (tasks dropped,
-- reworded, added) is merged into the buffer.
--
--   local merge = require("todonauta_merge")
--   local lines, clashes = merge.merge3(base, mine, theirs)   -- three lists of lines
--   local row = merge.map_row(mine, lines, row_in_mine)       -- where a line of `mine` is in `lines`
--
-- `git merge-file` was tried and left out: it calls neighbouring lines a conflict (two adjacent tasks ticked) and `--union` then
-- duplicates both. Here only changes that share a base line clash, and a clash keeps both versions, so a task is never lost.
local M = {}

-- `vim.diff` is the name before nvim 0.12.
local diff = (vim.text and vim.text.diff) or vim.diff

local function join(lines)
  return #lines == 0 and "" or table.concat(lines, "\n") .. "\n"
end

--- The changes that turn `from` into `to`: `{ s, e, repl }`, `s` and `e` the 0-based half-open range of `from` that `repl`
--- replaces (`s == e` is an insertion before line `s + 1`).
local function hunks(from, to)
  local out = {}
  for _, h in ipairs(diff(join(from), join(to), { result_type = "indices" })) do
    local start_a, count_a, start_b, count_b = h[1], h[2], h[3], h[4]
    -- xdiff numbers an insertion by the line before it, a change by its first line
    local s = count_a > 0 and start_a - 1 or start_a
    local repl = {}
    for i = 0, count_b - 1 do
      repl[#repl + 1] = to[start_b + i]
    end
    out[#out + 1] = { s = s, e = s + count_a, repl = repl }
  end
  return out
end

-- Do two changes (one per side) share a base line? Neighbours do not, an insertion at the edge of the other's range does not,
-- two insertions at the same place do.
local function overlap(x, y)
  if x.s == x.e and y.s == y.e then
    return x.s == y.s
  elseif x.s == x.e then
    return y.s < x.s and x.s < y.e
  elseif y.s == y.e then
    return x.s < y.s and y.s < x.e
  end
  return x.s < y.e and y.s < x.e
end

-- One side's version of base[cs + 1 .. ce], with its changes in `cluster` applied.
local function side_version(cluster, side, base, cs, ce)
  local out, pos = {}, cs
  for _, h in ipairs(cluster) do
    if h.side == side then
      for k = pos + 1, h.s do
        out[#out + 1] = base[k]
      end
      vim.list_extend(out, h.repl)
      pos = h.e
    end
  end
  for k = pos + 1, ce do
    out[#out + 1] = base[k]
  end
  return out
end

--- Three-way merge of line lists: `ours` and `theirs` are both edits of `base`. Changes that share no line are all applied;
--- where both sides changed the same lines both versions are kept, `ours` first, unless they are equal. Returns the merged
--- lines and the number of such clashes (two insertions at the same place are both kept and are no clash).
function M.merge3(base, ours, theirs)
  if vim.deep_equal(ours, base) or vim.deep_equal(ours, theirs) then
    return theirs, 0
  elseif vim.deep_equal(theirs, base) then
    return ours, 0
  end
  local all = {}
  for _, h in ipairs(hunks(base, ours)) do
    h.side = "ours"
    all[#all + 1] = h
  end
  for _, h in ipairs(hunks(base, theirs)) do
    h.side = "theirs"
    all[#all + 1] = h
  end
  table.sort(all, function(x, y)
    if x.s ~= y.s then
      return x.s < y.s
    elseif x.e ~= y.e then
      return x.e < y.e
    end
    return x.side < y.side
  end)

  -- A cluster is the changes that reach each other through a shared base line, so they are merged together.
  local out, pos, clashes, i = {}, 0, 0, 1
  while i <= #all do
    local cluster, cs, ce = { all[i] }, all[i].s, all[i].e
    i = i + 1
    while i <= #all do
      local h, hit = all[i], false
      for _, m in ipairs(cluster) do
        if m.side ~= h.side and overlap(m, h) then
          hit = true
          break
        end
      end
      if not hit then
        break
      end
      cluster[#cluster + 1] = h
      ce = math.max(ce, h.e)
      i = i + 1
    end
    for k = pos + 1, cs do
      out[#out + 1] = base[k]
    end
    local has, both_insert = {}, true
    for _, m in ipairs(cluster) do
      has[m.side] = true
      both_insert = both_insert and m.s == m.e
    end
    if not has.theirs then
      vim.list_extend(out, side_version(cluster, "ours", base, cs, ce))
    elseif not has.ours then
      vim.list_extend(out, side_version(cluster, "theirs", base, cs, ce))
    else
      local mine = side_version(cluster, "ours", base, cs, ce)
      local theirs_v = side_version(cluster, "theirs", base, cs, ce)
      vim.list_extend(out, mine)
      if not vim.deep_equal(mine, theirs_v) then
        vim.list_extend(out, theirs_v)
        if not both_insert then
          clashes = clashes + 1
        end
      end
    end
    pos = ce
  end
  for k = pos + 1, #base do
    out[#out + 1] = base[k]
  end
  return out, clashes
end

--- Where line `row` (1-based) of `from` is in `to`: moved by the changes above it, at the start of the replacement when its own
--- line was changed. For a cursor that must stay on its task after a merge.
function M.map_row(from, to, row)
  local r, offset = row - 1, 0
  for _, h in ipairs(hunks(from, to)) do
    if r < h.s then
      break
    elseif r < h.e then
      return math.max(1, math.min(h.s + offset + 1 + math.min(r - h.s, math.max(#h.repl - 1, 0)), #to))
    end
    offset = offset + #h.repl - (h.e - h.s)
  end
  return math.max(1, math.min(r + offset + 1, math.max(#to, 1)))
end

return M
