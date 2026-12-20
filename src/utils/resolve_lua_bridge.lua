-- Opt-in, UNSUPPORTED in-app bridge for free DaVinci Resolve 21.1, in Lua.
--
-- Why this exists: Resolve 21.1 moved Python scripting to Studio (#203), so the
-- Python bridge (resolve_bridge.py) has no way to start on the free edition. The
-- Console (Workspace > Console) still runs Lua with the full `resolve` object,
-- but Lua there has no sockets, no `io` and no `require`. What is left is a file
-- mailbox:
--
--   client -> Resolve  req-<session>-<seq>.lua  a *data* file: `return { ... }`
--                       compiled as text only and run only once its bytecode
--                       is proven to be "return one table of literals" (see
--                       load_data_file); anything else is refused unrun.
--   Resolve -> client  rep-<session>-<seq>.prefs  written by Fusion's
--                       SavePrefs(path), the one call left that writes a file
--                       whose content we choose. Undocumented; may go away in
--                       any point release.
--
-- Guarantees (the same ones the Python bridge gives, see resolve_bridge.py):
--
-- 1. Requests carry data, never code. A request names an operation from the
--    fixed OPERATIONS table below; nothing in a request is ever called, loaded
--    as source, or passed to Execute/RunScript.
-- 2. Requests are signed: HMAC-SHA256 over `canonical_request` (sorted-key,
--    compact, ensure_ascii JSON without the signature), a timestamp inside the
--    clock-skew window, and a nonce never seen before (kept for 2x the skew).
--    The signed bytes are verified *before* they are parsed. Replies and the
--    heartbeat are signed the same way, so the client can tell them from a file
--    some other program dropped in the folder.
-- 3. The mailbox is private: the installer creates it for the current user only
--    and the client deletes every request and reply after reading it.
-- 4. Opt-in: the loop refuses to start, and stops, unless the installer's
--    `enabled` marker is in the mailbox.
--
-- Start (the installer prints this line with your path):
--   dofile([[<mailbox>/resolve_lua_bridge.lua]])
-- Stop: the client's signed `shutdown`, or delete <mailbox>/enabled. It also
-- stops when its key's key-<id> file goes (the installer rotated the key).
--
-- LuaJIT 2.1 only. Uses: loadfile, string.dump, setfenv, bit, os.time,
-- bmd.fileexists, bmd.wait, bmd.createuuid, fu:SetPrefs, fu:SavePrefs.

local M = {}

M.PROTOCOL_VERSION = "1.0"          -- resolve_bridge.PROTOCOL_VERSION
M.MAILBOX_PROTOCOL = "lua-mailbox/1"
M.SURFACE_VERSION = "1.0"           -- resolve_bridge_ops.PROTOCOL_SURFACE_VERSION
M.MAX_REQUEST_BYTES = 1048576       -- resolve_bridge.MAX_REQUEST_BYTES
M.NONCE_RETENTION_FACTOR = 2        -- resolve_bridge._NONCE_RETENTION_FACTOR
M.NONCE_CAPACITY = 8192
M.MAX_ITEMS = 8192                  -- resolve_bridge_ops.DEFAULT_MAX_ITEMS
M.MAX_JSON_DEPTH = 32
M.HEARTBEAT_SECONDS = 2
M.LOOKAHEAD = 8                     -- request numbers checked past the expected one
M.PREF_KEY = "Global.ResolveMCPLuaBridge.Reply"

-- The operations, by name. Names match resolve_bridge_ops.ResolveOperations, and
-- get_project/list_timelines return the same shapes (a test runs both on the same
-- fake). `health` differs on purpose: it reports tier, transport, primitives and
-- limits instead of the Python bridge's path policy. A test asserts every name
-- here exists there with the same read/write/lifecycle class.
M.READ_OPERATIONS = { "health", "get_project", "list_timelines" }
M.WRITE_OPERATIONS = {}
M.LIFECYCLE_OPERATIONS = { "shutdown" }

-- ── small helpers ────────────────────────────────────────────────────────────

local byte, char, sub, find, format, rep = string.byte, string.char, string.sub, string.find, string.format, string.rep
local concat, sort, floor = table.concat, table.sort, math.floor

local ARRAY = {}       -- metatable marking a table as a JSON array (so {} can be one)
M.ARRAY = ARRAY
local NULL = setmetatable({}, { __tostring = function() return "null" end })
M.NULL = NULL

local function array(t)
  return setmetatable(t or {}, ARRAY)
end
M.array = array

local function fail(code, message)
  error({ code = code, message = message }, 0)
end

local function sorted_copy(list)
  local out = {}
  for i = 1, #list do out[i] = list[i] end
  sort(out)
  return out
end

-- ── SHA-256 / HMAC-SHA256 (FIPS 180-4, RFC 2104), LuaJIT `bit` ───────────────

local bit = bit
local band, bor, bxor, bnot = bit and bit.band, bit and bit.bor, bit and bit.bxor, bit and bit.bnot
local ror, rshift, lshift, tobit = bit and bit.ror, bit and bit.rshift, bit and bit.lshift, bit and bit.tobit

local K256 = {
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
}
if bit then for i = 1, 64 do K256[i] = tobit(K256[i]) end end

local function be32(v)
  return char(band(rshift(v, 24), 255), band(rshift(v, 16), 255), band(rshift(v, 8), 255), band(v, 255))
end

function M.sha256(msg)
  local len = #msg
  local pad = 64 - ((len + 9) % 64)
  if pad == 64 then pad = 0 end
  local bits = len * 8
  msg = msg .. "\128" .. rep("\0", pad) .. be32(tobit(floor(bits / 4294967296))) .. be32(tobit(bits % 4294967296))
  local h0, h1, h2, h3 = tobit(0x6a09e667), tobit(0xbb67ae85), tobit(0x3c6ef372), tobit(0xa54ff53a)
  local h4, h5, h6, h7 = tobit(0x510e527f), tobit(0x9b05688c), tobit(0x1f83d9ab), tobit(0x5be0cd19)
  local w = {}
  for block = 1, #msg, 64 do
    for i = 0, 15 do
      local a, b, c, d = byte(msg, block + i * 4, block + i * 4 + 3)
      w[i] = bor(lshift(a, 24), lshift(b, 16), lshift(c, 8), d)
    end
    for i = 16, 63 do
      local x, y = w[i - 15], w[i - 2]
      w[i] = tobit(w[i - 16] + bxor(ror(x, 7), ror(x, 18), rshift(x, 3)) + w[i - 7]
        + bxor(ror(y, 17), ror(y, 19), rshift(y, 10)))
    end
    local a, b, c, d, e, f, g, h = h0, h1, h2, h3, h4, h5, h6, h7
    for i = 0, 63 do
      local t1 = h + bxor(ror(e, 6), ror(e, 11), ror(e, 25)) + bxor(band(e, f), band(bnot(e), g)) + K256[i + 1] + w[i]
      local t2 = bxor(ror(a, 2), ror(a, 13), ror(a, 22)) + bxor(band(a, b), band(a, c), band(b, c))
      h, g, f, e, d, c, b, a = g, f, e, tobit(d + t1), c, b, a, tobit(t1 + t2)
    end
    h0, h1, h2, h3 = tobit(h0 + a), tobit(h1 + b), tobit(h2 + c), tobit(h3 + d)
    h4, h5, h6, h7 = tobit(h4 + e), tobit(h5 + f), tobit(h6 + g), tobit(h7 + h)
  end
  return be32(h0) .. be32(h1) .. be32(h2) .. be32(h3) .. be32(h4) .. be32(h5) .. be32(h6) .. be32(h7)
end

local HEX = {}
for i = 0, 255 do HEX[char(i)] = format("%02x", i) end

function M.hex(s)
  return (s:gsub(".", HEX))
end

function M.hmac_sha256(key, msg)
  if #key > 64 then key = M.sha256(key) end
  key = key .. rep("\0", 64 - #key)
  local ipad, opad = {}, {}
  for i = 1, 64 do
    local k = byte(key, i)
    ipad[i] = char(bxor(k, 0x36))
    opad[i] = char(bxor(k, 0x5c))
  end
  return M.sha256(concat(opad) .. M.sha256(concat(ipad) .. msg))
end

function M.sign(token, bytes)
  return M.hex(M.hmac_sha256(token, bytes))
end

-- Constant-time for equal lengths, like hmac.compare_digest.
function M.digest_equal(a, b)
  if type(a) ~= "string" or type(b) ~= "string" or #a ~= #b then return false end
  local diff = 0
  for i = 1, #a do diff = bor(diff, bxor(byte(a, i), byte(b, i))) end
  return diff == 0
end

-- ── JSON ─────────────────────────────────────────────────────────────────────
--
-- Encoding is Python's `json.dumps(v, sort_keys=True, separators=(",", ":"),
-- ensure_ascii=True)`, so the bytes a reply is signed over are reproducible on
-- the Python side. Decoding is strict *and* canonical: a request whose signed
-- bytes are not exactly what Python's canonical_request would produce for the
-- value they decode to is refused, so the Lua and Python readings of a signed
-- request can never differ.

local SHORT_ESCAPES = { [8] = "\\b", [9] = "\\t", [10] = "\\n", [12] = "\\f", [13] = "\\r", [34] = '\\"', [92] = "\\\\" }

local function utf8_codepoints(s)
  -- Yields code points; an invalid byte becomes U+FFFD, as errors="replace" would.
  local i, n = 1, #s
  return function()
    if i > n then return nil end
    local c = byte(s, i)
    local cp, len
    if c < 0x80 then cp, len = c, 1
    elseif c >= 0xC2 and c <= 0xDF then cp, len = c - 0xC0, 2
    elseif c >= 0xE0 and c <= 0xEF then cp, len = c - 0xE0, 3
    elseif c >= 0xF0 and c <= 0xF4 then cp, len = c - 0xF0, 4
    else i = i + 1 return 0xFFFD end
    for k = 1, len - 1 do
      local cc = byte(s, i + k)
      if not cc or cc < 0x80 or cc > 0xBF then i = i + 1 return 0xFFFD end
      cp = cp * 64 + (cc - 0x80)
    end
    if (len == 3 and (cp < 0x800 or (cp >= 0xD800 and cp <= 0xDFFF))) or (len == 4 and (cp < 0x10000 or cp > 0x10FFFF)) then
      i = i + 1
      return 0xFFFD
    end
    i = i + len
    return cp
  end
end

local function encode_string(s)
  if not find(s, '[%z\1-\31"\\\127-\255]') then return '"' .. s .. '"' end
  local out = { '"' }
  for cp in utf8_codepoints(s) do
    if SHORT_ESCAPES[cp] then out[#out + 1] = SHORT_ESCAPES[cp]
    elseif cp >= 32 and cp < 127 then out[#out + 1] = char(cp)
    elseif cp < 0x10000 then out[#out + 1] = format("\\u%04x", cp)
    else
      local v = cp - 0x10000
      out[#out + 1] = format("\\u%04x\\u%04x", 0xD800 + floor(v / 1024), 0xDC00 + v % 1024)
    end
  end
  out[#out + 1] = '"'
  return concat(out)
end

-- repr(float) of CPython: the shortest digits that round-trip, '.0' on integral
-- values, exponent form below 1e-4 and from 1e16.
local function encode_number(v)
  if v ~= v or v == math.huge or v == -math.huge then return "null" end
  if v == floor(v) and math.abs(v) < 2 ^ 53 then return format("%d", v) end
  local digits
  for precision = 1, 17 do
    digits = format("%." .. (precision - 1) .. "e", v)
    if tonumber(digits) == v then break end
  end
  local sign, mantissa, exponent = digits:match("^(%-?)([%d%.]+)e([-+]%d+)$")
  exponent = tonumber(exponent)
  local int, frac = mantissa:match("^(%d)%.?(%d*)$")
  local all = (int .. frac):gsub("0+$", "")
  if all == "" then all = "0" end
  if exponent < -4 or exponent >= 16 then
    local m = sub(all, 1, 1) .. (#all > 1 and ("." .. sub(all, 2)) or "")
    return format("%s%se%s%02d", sign, m, exponent < 0 and "-" or "+", math.abs(exponent))
  end
  local point = exponent + 1
  if point <= 0 then return sign .. "0." .. rep("0", -point) .. all end
  if point >= #all then return sign .. all .. rep("0", point - #all) .. ".0" end
  return sign .. sub(all, 1, point) .. "." .. sub(all, point + 1)
end
M.encode_number = encode_number

local function encode(v, depth)
  depth = depth or 0
  if depth > M.MAX_JSON_DEPTH then fail("reply_too_deep", "reply nests deeper than " .. M.MAX_JSON_DEPTH) end
  local t = type(v)
  if v == nil or v == NULL then return "null" end
  if t == "boolean" then return v and "true" or "false" end
  if t == "number" then return encode_number(v) end
  if t == "string" then return encode_string(v) end
  if t == "table" then
    local n = #v
    local is_array = getmetatable(v) == ARRAY
    if not is_array and n > 0 then
      local count = 0
      for _ in pairs(v) do count = count + 1 end
      is_array = count == n
    end
    if is_array then
      local out = {}
      for i = 1, n do out[i] = encode(v[i], depth + 1) end
      return "[" .. concat(out, ",") .. "]"
    end
    local keys = {}
    for k in pairs(v) do
      if type(k) ~= "string" then fail("invalid_reply", "object keys must be strings") end
      keys[#keys + 1] = k
    end
    sort(keys)
    local out = {}
    for i, k in ipairs(keys) do out[i] = encode_string(k) .. ":" .. encode(v[k], depth + 1) end
    return "{" .. concat(out, ",") .. "}"
  end
  -- Live Resolve objects never leave the bridge: named operations return data.
  return encode_string("<" .. t .. ">")
end
M.encode = encode

local function utf8_char(cp)
  if cp < 0x80 then return char(cp) end
  if cp < 0x800 then return char(0xC0 + floor(cp / 64), 0x80 + cp % 64) end
  if cp < 0x10000 then return char(0xE0 + floor(cp / 4096), 0x80 + floor(cp / 64) % 64, 0x80 + cp % 64) end
  return char(0xF0 + floor(cp / 262144), 0x80 + floor(cp / 4096) % 64, 0x80 + floor(cp / 64) % 64, 0x80 + cp % 64)
end

local UNESCAPE = { ['"'] = '"', ["\\"] = "\\", b = "\b", f = "\f", n = "\n", r = "\r", t = "\t" }

-- Decode `text`, which must be in Python's canonical form. Returns value, or
-- nil and the reason. Objects keep their keys; arrays carry the ARRAY
-- metatable. The third value maps each top-level key whose value is a number to
-- its token: Lua has one number type, and `"timestamp":1500000000.0` must stay
-- the float Python refuses, not become an integer.
function M.decode_canonical(text)
  if type(text) ~= "string" then return nil, "not a string" end
  local pos = 1
  local top_numbers = {}
  local last_token
  local function bad(why) error({ json = why .. " at byte " .. pos }, 0) end
  local value

  local function str()
    pos = pos + 1
    local parts = {}
    while true do
      local s = find(text, '["\\]', pos)
      if not s then bad("unterminated string") end
      local raw = sub(text, pos, s - 1)
      -- ensure_ascii output holds only printable ASCII between escapes.
      if find(raw, "[^\32-\126]") then bad("character that canonical JSON escapes") end
      parts[#parts + 1] = raw
      if byte(text, s) == 34 then pos = s + 1 return concat(parts) end
      local e = sub(text, s + 1, s + 1)
      if UNESCAPE[e] then
        parts[#parts + 1] = UNESCAPE[e]
        pos = s + 2
      elseif e == "u" then
        local h = sub(text, s + 2, s + 5)
        if not h:match("^[0-9a-f][0-9a-f][0-9a-f][0-9a-f]$") then bad("escape that is not 4 lowercase hex digits") end
        local cp = tonumber(h, 16)
        pos = s + 6
        if cp >= 0xD800 and cp <= 0xDBFF then
          local lo_hex = text:match("^\\u([0-9a-f][0-9a-f][0-9a-f][0-9a-f])", pos)
          local lo = lo_hex and tonumber(lo_hex, 16)
          if not lo or lo < 0xDC00 or lo > 0xDFFF then bad("unpaired surrogate") end
          cp = 0x10000 + (cp - 0xD800) * 1024 + (lo - 0xDC00)
          pos = pos + 6
        elseif cp >= 0xDC00 and cp <= 0xDFFF then
          bad("unpaired surrogate")
        elseif (cp >= 32 and cp < 127) or SHORT_ESCAPES[cp] then
          bad("\\u escape where canonical JSON writes the character")
        end
        parts[#parts + 1] = utf8_char(cp)
      else
        bad("escape canonical JSON does not use")
      end
    end
  end

  function value(depth)
    if depth > M.MAX_JSON_DEPTH then bad("nesting deeper than " .. M.MAX_JSON_DEPTH) end
    local c = sub(text, pos, pos)
    if c == "{" then
      pos = pos + 1
      local obj, last = {}, nil
      if sub(text, pos, pos) == "}" then pos = pos + 1 return obj end
      while true do
        if sub(text, pos, pos) ~= '"' then bad("expected a key") end
        local k = str()
        -- sort_keys: strictly ascending (UTF-8 byte order is code point order).
        if last ~= nil and not (last < k) then bad("keys not in sorted order") end
        last = k
        if sub(text, pos, pos) ~= ":" then bad("expected ':'") end
        pos = pos + 1
        last_token = nil
        obj[k] = value(depth + 1)
        if depth == 1 and last_token then top_numbers[k] = last_token end
        local d = sub(text, pos, pos)
        pos = pos + 1
        if d == "}" then return obj end
        if d ~= "," then bad("expected ',' or '}'") end
      end
    elseif c == "[" then
      pos = pos + 1
      local arr, n = array(), 0
      if sub(text, pos, pos) == "]" then pos = pos + 1 return arr end
      while true do
        n = n + 1
        arr[n] = value(depth + 1)
        local d = sub(text, pos, pos)
        pos = pos + 1
        if d == "]" then return arr end
        if d ~= "," then bad("expected ',' or ']'") end
      end
    elseif c == '"' then
      return str()
    elseif sub(text, pos, pos + 3) == "true" then pos = pos + 4 return true
    elseif sub(text, pos, pos + 4) == "false" then pos = pos + 5 return false
    elseif sub(text, pos, pos + 3) == "null" then pos = pos + 4 return NULL
    end
    local token = text:match("^%-?%d+%.?%d*[eE]?[-+]?%d*", pos)
    if not token or not token:match("^%-?0$") and not token:match("^%-?[1-9]") and not token:match("^%-?0[%.eE]") then
      bad("unexpected character")
    end
    local v = tonumber(token)
    if not v then bad("malformed number") end
    if token == "-0" then bad("number not in canonical form") end -- Python ints never write -0
    if find(token, "[%.eE]") then
      -- Python writes floats with repr; anything else is not canonical.
      -- repr writes integral floats as "123.0" below 1e16 and as "1e+16" from there.
      if encode_number(v) ~= token
          and not (v == floor(v) and math.abs(v) < 1e16 and token == format("%d", v) .. ".0")
          and token ~= "-0.0" then
        bad("number not in canonical form")
      end
    elseif math.abs(v) > 9007199254740991 then
      bad("integer out of range")
    end
    pos = pos + #token
    last_token = token
    return v
  end

  local ok, result = pcall(function()
    local v = value(1)
    if pos <= #text then bad("trailing data") end
    return v
  end)
  if ok then return result, nil, top_numbers end
  if type(result) == "table" and result.json then return nil, result.json end
  error(result, 0)
end

-- ── loading a data file ──────────────────────────────────────────────────────
--
-- Request files are Lua because `loadfile` is the only way left to read a file.
-- Nothing in one runs until it is proven to be data:
--
-- 1. `loadfile(path, "t")` compiles source text only. Precompiled bytecode is
--    refused: LuaJIT does not verify bytecode, so a crafted binary chunk could
--    corrupt memory while it loads.
-- 2. The compiled chunk is dumped (`string.dump`) and its bytecode compared
--    with that of `function() return { v = 1, canonical = "", signature = "" } end`
--    compiled here at start-up: one prototype, no upvalues, one constant (the
--    table template), and the same two instructions, "copy the constant table"
--    and "return it". A chunk that calls, indexes, loops, concatenates, reads a
--    global or builds a function compiles to something else and is refused
--    without having run. A table constructor whose keys and values are all
--    literals is the only source that compiles to exactly that.
-- 3. Only then does it run (empty environment, under pcall), and its value must
--    be a plain table of exactly the expected keys and types.
--
-- So there is nothing to budget: the code that runs is fixed and straight-line.
-- What a hostile file can still do is be large: it is compiled before it can
-- be measured (there is no `io` to ask its size). Writing one takes write
-- access to the private mailbox, which also holds the runtime you `dofile`.

local function uleb128(s, i)
  local value, scale = 0, 1
  while true do
    local b = byte(s, i)
    if not b then return nil end
    i = i + 1
    if b < 128 then return value + b * scale, i end
    value, scale = value + (b - 128) * scale, scale * 128
    if scale > 2 ^ 35 then return nil end
  end
end

-- The parts of a LuaJIT 2.1 bytecode dump (lj_bcdump.h) that tell what a
-- chunk does: how many prototypes, and the main one's counts and instructions.
local function bytecode_shape(fn)
  if type(string.dump) ~= "function" then return nil, "string.dump is unavailable" end
  local ok, dump = pcall(string.dump, fn, true)
  if not ok or type(dump) ~= "string" then return nil, "cannot dump the chunk" end
  if sub(dump, 1, 3) ~= "\27LJ" then return nil, "not a LuaJIT 2 dump" end
  local _, i = uleb128(dump, 5) -- header flags
  if not i then return nil, "truncated dump" end
  local protos, last = 0, nil
  while true do
    local len
    len, i = uleb128(dump, i)
    if not len then return nil, "truncated dump" end
    if len == 0 then break end
    protos = protos + 1
    local uv = byte(dump, i + 3)
    local j, kgc, kn, nbc = i + 4
    kgc, j = uleb128(dump, j)
    if not kgc then return nil, "truncated dump" end
    kn, j = uleb128(dump, j)
    if not kn then return nil, "truncated dump" end
    nbc, j = uleb128(dump, j)
    if not nbc or nbc > 64 then return nil, "too many instructions" end
    last = { uv = uv, kgc = kgc, kn = kn, bc = sub(dump, j, j + nbc * 4 - 1) }
    i = i + len
  end
  if protos ~= 1 or not last then return nil, "more than one function" end
  return last
end

local LITERAL_TABLE
-- The reference shape, and whether this Console can check it at all: it needs
-- `string.dump` and LuaJIT 2.1 (whose `loadfile` honours the "t" mode).
function M.literal_check()
  if LITERAL_TABLE then return true end
  if type(jit) ~= "table" or type(jit.version) ~= "string" or not find(jit.version, "^LuaJIT 2%.1") then
    return false, "needs LuaJIT 2.1 (loadfile mode \"t\")"
  end
  local shape, why = bytecode_shape(function() return { v = 1, canonical = "", signature = "" } end)
  if not shape then return false, why end
  if shape.uv ~= 0 or shape.kgc ~= 1 or shape.kn ~= 0 or #shape.bc ~= 8 then
    return false, "unexpected reference bytecode"
  end
  LITERAL_TABLE = shape
  return true
end

local function is_literal_table(chunk)
  local shape, why = bytecode_shape(chunk)
  if not shape then return false, why end
  if shape.uv ~= 0 or shape.kgc ~= 1 or shape.kn ~= 0 or shape.bc ~= LITERAL_TABLE.bc then
    return false, "not a table of literals"
  end
  return true
end

local function load_data_file(path, retries)
  local can, why = M.literal_check()
  if not can then return nil, "refused: cannot prove request files are data here (" .. why .. ")" end
  local chunk, err
  for _ = 1, retries or 20 do
    chunk, err = loadfile(path, "t")
    if chunk then break end
    -- Windows briefly refuses a file that was just renamed into place.
    local text = tostring(err)
    if not (find(text, "cannot open", 1, true) or find(text, "Permission denied", 1, true)) then break end
    if bmd and bmd.wait then bmd.wait(0.025) end
  end
  if not chunk then return nil, "cannot load: " .. tostring(err) end
  local literal, reason = is_literal_table(chunk)
  if not literal then return nil, "refused: " .. reason end
  setfenv(chunk, {})
  local ok, value = pcall(chunk)
  if not ok then return nil, "refused: " .. tostring(value) end
  return value
end

-- Shape check: `value` must be a table without a metatable, whose keys are the
-- names in `spec` and whose values have the types spec gives.
local function check_shape(value, spec)
  if type(value) ~= "table" or getmetatable(value) ~= nil then return false, "not a plain table" end
  for k, v in pairs(value) do
    local want = spec[k]
    if not want then return false, "unexpected field " .. tostring(k) end
    if type(v) ~= want then return false, "field " .. k .. " is " .. type(v) end
  end
  for k in pairs(spec) do
    if value[k] == nil then return false, "missing field " .. k end
  end
  return true
end
M.check_shape = check_shape

local REQUEST_FILE_SHAPE = { v = "number", canonical = "string", signature = "string" }
local CONFIG_SHAPE = { token = "string", skew = "number" }

-- ── authentication (resolve_bridge.authenticate, check for check) ────────────

local function nonce_ok(s)
  return type(s) == "string" and #s >= 16 and #s <= 128 and not find(s, "[^A-Za-z0-9_%-]")
end

local function signature_shape_ok(s)
  return type(s) == "string" and #s == 64 and not find(s, "[^0-9a-f]")
end

function M.new_nonce_cache(skew)
  local cache = { retention = skew * M.NONCE_RETENTION_FACTOR, seen = {}, order = {}, head = 1 }
  function cache.check_and_add(nonce, now)
    local cutoff = now - cache.retention
    while cache.head <= #cache.order do
      local entry = cache.order[cache.head]
      if entry[2] >= cutoff then break end
      if cache.seen[entry[1]] == entry[2] then cache.seen[entry[1]] = nil end
      cache.order[cache.head] = nil
      cache.head = cache.head + 1
    end
    if cache.seen[nonce] then return false end
    cache.seen[nonce] = now
    cache.order[#cache.order + 1] = { nonce, now }
    local live = #cache.order - cache.head + 1
    while live > M.NONCE_CAPACITY do
      local entry = cache.order[cache.head]
      if cache.seen[entry[1]] == entry[2] then cache.seen[entry[1]] = nil end
      cache.order[cache.head] = nil
      cache.head = cache.head + 1
      live = live - 1
    end
    if cache.head > 4096 then -- compact the queue now and then
      local fresh = {}
      for i = cache.head, #cache.order do fresh[#fresh + 1] = cache.order[i] end
      cache.order, cache.head = fresh, 1
    end
    return true
  end
  return cache
end

-- Returns request or nil, error code. `envelope` is the table the request file
-- built: { v = 1, canonical = <signed bytes>, signature = <hex> }.
function M.authenticate(envelope, token, skew, nonces, now)
  local ok = check_shape(envelope, REQUEST_FILE_SHAPE)
  if not ok or envelope.v ~= 1 then return nil, "invalid_request" end
  if #envelope.canonical > M.MAX_REQUEST_BYTES then return nil, "request_too_large" end
  if not signature_shape_ok(envelope.signature) then return nil, "unauthorized" end
  -- Verify before parsing: unsigned bytes never reach the JSON reader.
  if not M.digest_equal(M.sign(token, envelope.canonical), envelope.signature) then return nil, "unauthorized" end
  local request, _, numbers = M.decode_canonical(envelope.canonical)
  if type(request) ~= "table" or getmetatable(request) == ARRAY then return nil, "invalid_request" end
  if request.protocol ~= M.PROTOCOL_VERSION then return nil, "protocol_mismatch", request end
  if request.token ~= nil or request.signature ~= nil then return nil, "unauthorized", request end
  local ts = request.timestamp
  -- An int, as resolve_bridge.authenticate requires: the token, not the value.
  if type(ts) ~= "number" or not (numbers.timestamp or ""):match("^%-?%d+$") or not nonce_ok(request.nonce) then
    return nil, "unauthorized", request
  end
  if math.abs(now - ts) > skew then return nil, "stale_request", request end
  if not nonces.check_and_add(request.nonce, now) then return nil, "replayed_request", request end
  return request
end

-- ── operations ───────────────────────────────────────────────────────────────

local function call(obj, method, ...)
  if obj == nil then return nil end
  local fn = obj[method]
  if fn == nil then fail("capability_unavailable", "Resolve does not expose " .. method .. " in this build") end
  return fn(obj, ...)
end

local function project_manager(ctx)
  local manager = call(ctx.resolve, "GetProjectManager")
  if manager == nil then fail("resolve_not_ready", "Resolve has no project manager yet") end
  return manager
end

local function current_project(ctx)
  local project = call(project_manager(ctx), "GetCurrentProject")
  if project == nil then fail("no_project", "no Resolve project is currently open") end
  return project
end

local function surface(ctx)
  local all = {}
  for _, list in ipairs({ M.READ_OPERATIONS, M.WRITE_OPERATIONS, M.LIFECYCLE_OPERATIONS }) do
    for _, name in ipairs(list) do all[#all + 1] = name end
  end
  return {
    surface_version = M.SURFACE_VERSION,
    session = ctx.session,
    operations = array(sorted_copy(all)),
    read_operations = array(sorted_copy(M.READ_OPERATIONS)),
    write_operations = array(sorted_copy(M.WRITE_OPERATIONS)),
    lifecycle_available = true,
    -- What only this transport says. A client reads `tier` before relying on it.
    transport = "lua_mailbox",
    tier = "unsupported",
    primitives = ctx.primitives,
    limits = { max_items = M.MAX_ITEMS, max_request_bytes = M.MAX_REQUEST_BYTES },
  }
end

local OPS = {}

function OPS.health(ctx)
  local manager = project_manager(ctx)
  local project = call(manager, "GetCurrentProject")
  local product = tostring(call(ctx.resolve, "GetProductName") or "")
  local reply = {
    connected = true,
    product = product,
    version = call(ctx.resolve, "GetVersionString"),
    edition = find(product:lower(), "studio", 1, true) and "studio" or "free",
    current_page = call(ctx.resolve, "GetCurrentPage"),
    current_project = project and call(project, "GetName") or NULL,
  }
  for k, v in pairs(surface(ctx)) do reply[k] = v end
  return reply
end

function OPS.get_project(ctx)
  local project = current_project(ctx)
  local timeline = call(project, "GetCurrentTimeline")
  return {
    name = call(project, "GetName"),
    timeline_count = floor(tonumber(call(project, "GetTimelineCount")) or 0),
    current_timeline = timeline and call(timeline, "GetName") or NULL,
  }
end

function OPS.list_timelines(ctx)
  local project = current_project(ctx)
  local count = floor(tonumber(call(project, "GetTimelineCount")) or 0)
  local timelines = array()
  for index = 1, math.min(count, M.MAX_ITEMS) do
    local timeline = call(project, "GetTimelineByIndex", index)
    if timeline ~= nil then
      timelines[#timelines + 1] = {
        index = index,
        name = call(timeline, "GetName"),
        start_frame = call(timeline, "GetStartFrame"),
        end_frame = call(timeline, "GetEndFrame"),
      }
    end
  end
  return { timelines = timelines, total = count, truncated = count > M.MAX_ITEMS }
end

function OPS.shutdown(ctx)
  ctx.stop = "shutdown"
  return { stopping = true, mode = "exit" }
end

M.OPS = OPS

function M.dispatch(ctx, operation, arguments)
  local route = type(operation) == "string" and rawget(OPS, operation) or nil
  if not route then
    local all = surface(ctx).operations
    error({ code = "operation_not_allowed", message = "operation " .. tostring(operation) .. " is not exposed by this bridge",
            details = { available = all } }, 0)
  end
  if type(arguments) ~= "table" or getmetatable(arguments) == ARRAY then
    fail("invalid_arguments", "arguments must be an object")
  end
  return route(ctx, arguments)
end

-- One request file in, one reply table out. Never raises.
local function handle(ctx, path, now)
  local envelope, load_error = load_data_file(path)
  if envelope == nil then
    return { id = NULL, ok = false, error = { code = "invalid_request", message = load_error } }
  end
  local request, code, partial = M.authenticate(envelope, ctx.token, ctx.skew, ctx.nonces, now)
  local reply_to = type(partial or request) == "table" and nonce_ok((partial or request).nonce) and (partial or request).nonce or NULL
  local id = (partial or request) and (partial or request).id
  if type(id) ~= "string" or #id > 128 then id = NULL end
  if not request then
    return { id = id, ok = false, reply_to = reply_to, error = { code = code } }
  end
  local operation = request.operation
  local arguments = request.arguments
  if arguments == nil or arguments == NULL then arguments = {} end
  if request.remember == true then
    -- Run-once memory is not implemented here, and no operation here changes a
    -- project, so a changing request is refused rather than run unprotected.
    return { id = id, ok = false, reply_to = reply_to, error = { code = "capability_unavailable",
      message = "this bridge has no run-once memory; it serves read-only operations" } }
  end
  local ok, result = pcall(M.dispatch, ctx, operation, arguments)
  if ok then return { id = id, ok = true, reply_to = reply_to, result = result } end
  local err = type(result) == "table" and result or { message = tostring(result) }
  local reply_error = {
    code = type(err.code) == "string" and err.code or "operation_failed",
    message = sub(tostring(err.message or err[1] or "operation failed"), 1, 300),
  }
  if type(err.details) == "table" then reply_error.details = err.details end
  return { id = id, ok = false, reply_to = reply_to, error = reply_error }
end

-- Never raises: whatever goes wrong becomes a reply, and the loop keeps serving.
function M.handle(ctx, path, now)
  local ok, reply = pcall(handle, ctx, path, now)
  if ok then return reply end
  return { id = NULL, ok = false, error = { code = "internal_error", message = sub(tostring(reply), 1, 300) } }
end

-- ── mailbox I/O ──────────────────────────────────────────────────────────────

function M.signed_payload(token, value)
  local json = encode(value)
  return "v1:" .. M.sign(token, json) .. ":" .. M.hex(json)
end

-- Write `value` (signed) to `path` through Fusion's prefs. SavePrefs sometimes
-- skips a write when called in quick succession, so a new file is confirmed and
-- retried. The pref is then blanked: SetPrefs(key, nil) does not remove a value,
-- and a value left set ends up in the user's own Fusion.prefs when Resolve next
-- saves them. So it is blanked whatever happens in between (an error is raised
-- again only after), and once more when the loop is started, before anything
-- else, in case an earlier loop ever got between the two.
function M.clear_reply_pref(fu)
  pcall(fu.SetPrefs, fu, M.PREF_KEY, "")
end

function M.emit(ctx, path, value, must_be_new)
  local fu = ctx.fu
  local written = false
  local ok, err = pcall(function()
    fu:SetPrefs(M.PREF_KEY, M.signed_payload(ctx.token, value))
    for attempt = 1, 8 do
      fu:SavePrefs(path)
      if not must_be_new then written = true break end
      for _ = 1, 10 do
        if bmd.fileexists(path) then written = true break end
        bmd.wait(0.02)
      end
      if written then break end
      bmd.wait(0.05 * attempt)
    end
  end)
  M.clear_reply_pref(fu)
  if not ok then error(err, 0) end
  return written
end

local function join(dir, name)
  local sep = find(dir, "\\", 1, true) and "\\" or "/"
  if sub(dir, -1) == sep then return dir .. name end
  return dir .. sep .. name
end
M.join = join

function M.probe_primitives()
  local function kind(v) return type(v) end
  local dbg = type(debug) == "table" and debug or {}
  local p = {
    loadfile = kind(loadfile), dofile = kind(dofile), loadstring = kind(loadstring), setfenv = kind(setfenv),
    io = kind(io), require = kind(require), ffi = kind(rawget(_G, "ffi")), bit = kind(bit),
    debug_sethook = kind(dbg.sethook), os_execute = kind(os and rawget(os, "execute")),
    bmd_fileexists = kind(bmd and bmd.fileexists), bmd_wait = kind(bmd and bmd.wait),
    lua_version = _VERSION,
    string_dump = kind(rawget(string, "dump")),
    literal_check = (M.literal_check()),
  }
  if type(jit) == "table" then
    p.jit_version = jit.version
    p.jit_os, p.jit_arch = jit.os, jit.arch
    if type(jit.status) == "function" then p.jit_enabled = (jit.status()) and true or false end
  end
  return p
end

function M.load_config(mailbox)
  local config, err = load_data_file(join(mailbox, "config.lua"), 3)
  if not config then return nil, "config.lua: " .. tostring(err) end
  local ok, why = check_shape(config, CONFIG_SHAPE)
  if not ok then return nil, "config.lua: " .. why end
  if #config.token < 43 then return nil, "config.lua: token too short" end
  if config.skew ~= floor(config.skew) or config.skew < 10 or config.skew > 300 then
    return nil, "config.lua: skew must be 10..300"
  end
  return config
end

-- ── the loop ─────────────────────────────────────────────────────────────────

-- The file that says "this key is current": key-<first 16 hex of
-- sha256("resolve-mcp-lua-key:" .. token)>. The installer writes it with the key
-- and deletes it when the key is rotated; a loop stops as soon as its own key's
-- file is gone, however long Resolve kept it from looking. Names the key
-- without revealing it.
function M.key_marker_name(token)
  return "key-" .. sub(M.hex(M.sha256("resolve-mcp-lua-key:" .. token)), 1, 16)
end

function M.new_context(mailbox, resolve_obj, fu)
  local config, err = M.load_config(mailbox)
  if not config then return nil, err end
  local uuid = (bmd and bmd.createuuid and bmd.createuuid()) or tostring(os.time()) .. tostring(os.clock())
  local session = sub((tostring(uuid):gsub("[^%w]", "")):lower(), 1, 16)
  return {
    mailbox = mailbox, resolve = resolve_obj, fu = fu, token = config.token, skew = config.skew,
    nonces = M.new_nonce_cache(config.skew), session = session, seq = 1, served = 0,
    started = os.time(), primitives = M.probe_primitives(), stop = nil,
    key_marker = join(mailbox, M.key_marker_name(config.token)),
  }
end

local function safe_call(obj, method)
  local ok, v = pcall(call, obj, method)
  if ok and type(v) == "string" then return v end
  return NULL
end

function M.status(ctx, state)
  return {
    protocol = M.MAILBOX_PROTOCOL, session = ctx.session, next = ctx.seq, time = os.time(),
    started = ctx.started, state = state, served = ctx.served, heartbeat = M.HEARTBEAT_SECONDS,
    version = safe_call(ctx.resolve, "GetVersionString"), product = safe_call(ctx.resolve, "GetProductName"),
    tier = "unsupported", primitives = ctx.primitives,
  }
end

function M.request_path(ctx, seq) return join(ctx.mailbox, "req-" .. ctx.session .. "-" .. seq .. ".lua") end
function M.reply_path(ctx, seq) return join(ctx.mailbox, "rep-" .. ctx.session .. "-" .. seq .. ".prefs") end

-- The smallest request number at or after ctx.seq that has a file, or nil.
function M.next_request(ctx)
  for seq = ctx.seq, ctx.seq + M.LOOKAHEAD do
    if bmd.fileexists(M.request_path(ctx, seq)) then return seq end
  end
  return nil
end

function M.serve_one(ctx)
  local seq = M.next_request(ctx)
  if not seq then return false end
  local reply = M.handle(ctx, M.request_path(ctx, seq), os.time())
  reply.seq = seq
  reply.session = ctx.session
  -- A caller that gave up has deleted its request: nobody would read the reply,
  -- and the file would carry a copy of the user's Fusion prefs.
  if not bmd.fileexists(M.request_path(ctx, seq)) then
    ctx.seq = seq + 1
    return true
  end
  if not M.emit(ctx, M.reply_path(ctx, seq), reply, true) then
    print("[resolve-mcp lua bridge] could not write reply " .. seq)
  end
  ctx.seq = seq + 1
  ctx.served = ctx.served + 1
  return true
end

-- Times are os.time() seconds: os.clock() is CPU time, which inside Resolve
-- runs at whatever rate Resolve's threads burn it.
function M.run(ctx)
  local status_path = join(ctx.mailbox, "status.prefs")
  local enabled_path = join(ctx.mailbox, "enabled")
  local last_beat, quiet_polls = nil, 0
  print("[resolve-mcp lua bridge] UNSUPPORTED tier, opt-in. session " .. ctx.session .. ", mailbox " .. ctx.mailbox)
  print("[resolve-mcp lua bridge] stop: the client's shutdown, or delete " .. enabled_path)
  while ctx.stop == nil do
    if not bmd.fileexists(enabled_path) then ctx.stop = "disabled" break end
    if not bmd.fileexists(ctx.key_marker) then ctx.stop = "key_rotated" break end
    if M.serve_one(ctx) then
      quiet_polls = 0
      if ctx.stop == nil then
        M.emit(ctx, status_path, M.status(ctx, "running"), false)
        last_beat = os.time()
      end
    else
      local now = os.time()
      if last_beat == nil or now - last_beat >= M.HEARTBEAT_SECONDS or now < last_beat then
        M.emit(ctx, status_path, M.status(ctx, "running"), false)
        last_beat = now
      end
      -- Poll fast right after traffic (about 2 s of 10 ms waits), slower when idle.
      quiet_polls = quiet_polls + 1
      bmd.wait(quiet_polls < 200 and 0.01 or 0.05)
    end
  end
  M.emit(ctx, status_path, M.status(ctx, "stopped"), false)
  print("[resolve-mcp lua bridge] stopped (" .. tostring(ctx.stop) .. ")")
  return ctx.stop
end

function M.main(mailbox)
  if not bit or not setfenv or not loadfile then
    print("[resolve-mcp lua bridge] this Lua has no bit/setfenv/loadfile; the bridge cannot run here")
    return nil
  end
  local can, why = M.literal_check()
  if not can then
    print("[resolve-mcp lua bridge] cannot prove request files are data in this Console (" .. tostring(why)
      .. "); refusing to start")
    return nil
  end
  local enabled = join(mailbox, "enabled")
  if not bmd.fileexists(enabled) then
    print("[resolve-mcp lua bridge] not enabled: run `python scripts/install_resolve_bridge.py --lua-bridge` first")
    return nil
  end
  local app = rawget(_G, "resolve") or (bmd.scriptapp and bmd.scriptapp("Resolve"))
  if app == nil then
    print("[resolve-mcp lua bridge] no `resolve` object here; start this from Workspace > Console")
    return nil
  end
  -- Before anything can return early: a reply value left in Fusion's prefs by
  -- an earlier loop must not wait there for Resolve to save them.
  M.clear_reply_pref(app:Fusion())
  local ctx, err = M.new_context(mailbox, app, app:Fusion())
  if not ctx then
    print("[resolve-mcp lua bridge] " .. tostring(err))
    return nil
  end
  if not bmd.fileexists(ctx.key_marker) then
    print("[resolve-mcp lua bridge] the key in config.lua is not the current one (no "
      .. M.key_marker_name(ctx.token) .. "): run `python scripts/install_resolve_bridge.py --lua-bridge`")
    return nil
  end
  return M.run(ctx)
end

-- The installer writes the mailbox path here. Tests load this file with
-- RESOLVE_MCP_LUA_BRIDGE_LIBRARY set and get the module table instead.
M.MAILBOX = [==[@@MAILBOX_DIR@@]==]

if rawget(_G, "RESOLVE_MCP_LUA_BRIDGE_LIBRARY") then return M end
return M.main(M.MAILBOX)
