-- LuaJIT side of Rift's private length-prefixed component protocol. This
-- chunk is embedded in the proxy, so a plugin cannot select a bridge.
local input, output = io.stdin, io.stdout
local byte, char, sub, floor = string.byte, string.char, string.sub, math.floor
local function u16(n)
    assert(n >= 0 and n <= 65535, "field exceeds 64 KiB")
    return char(floor(n / 256), n % 256)
end
local function u32(n)
    return u16(floor(n / 65536) % 65536) .. u16(n % 65536)
end
local function u64(n)
    return u32(floor(n / 4294967296)) .. u32(n % 4294967296)
end
local function bytes(s)
    s = s or ""
    return u16(#s) .. s
end
local function send(s, payload)
    assert(output:write(bytes(s)))
    if payload then assert(output:write(payload)) end
    assert(output:flush())
end
local function reader(data)
    local pos = 1
    local function take(n)
        local at = pos
        pos = pos + n
        assert(pos <= #data + 1, "truncated component frame")
        return sub(data, at, pos - 1)
    end
    local function octet() return byte(take(1)) end
    local function pair() return octet() * 256 + octet() end
    local function number() return pair() * 65536 + pair() end
    local function wide() return number() * 4294967296 + number() end
    local function text() return take(pair()) end
    local function done() assert(pos == #data + 1, "trailing bytes") end
    return { byte = octet, number = number, wide = wide, text = text, done = done }
end
local function receive()
    local h = assert(input:read(2), "proxy closed pipe")
    local n = byte(h, 1) * 256 + byte(h, 2)
    return reader(assert(input:read(n), "proxy closed pipe"))
end

-- LuaJIT ships without a JSON module. The bridge needs one even on a bare
-- installation to decode settings, menu callbacks and local event payloads.
local json = {null = {}}
local array_mt = {}
function json.array(t) return setmetatable(t or {}, array_mt) end
local function codepoint(n)
    if n < 128 then return char(n) end
    if n < 2048 then return char(192 + floor(n / 64), 128 + n % 64) end
    if n < 65536 then return char(224 + floor(n / 4096), 128 + floor(n / 64) % 64, 128 + n % 64) end
    return char(240 + floor(n / 262144), 128 + floor(n / 4096) % 64, 128 + floor(n / 64) % 64, 128 + n % 64)
end
local escapes = {['"'] = '"', ['\\'] = '\\', ['/'] = '/', b = '\b', f = '\f', n = '\n', r = '\r', t = '\t'}
function json.decode(s)
    local p, value = 1, nil
    local function peek()
        p = s:find("[^ \r\n\t]", p) or #s + 1
        return s:sub(p, p)
    end
    local function unicode()
        local digits = s:sub(p, p + 3)
        assert(digits:match("^%x%x%x%x$"), "invalid JSON unicode escape")
        p = p + 4
        return tonumber(digits, 16)
    end
    local function quoted()
        assert(peek() == '"', "expected a JSON string")
        p = p + 1
        local pieces = {}
        while true do
            local q = assert(s:find('[%z\1-\31"\\]', p), "unterminated JSON string")
            pieces[#pieces + 1] = s:sub(p, q - 1)
            local c = s:sub(q, q)
            p = q + 1
            if c == '"' then return table.concat(pieces) end
            assert(c == '\\', "unescaped JSON control character")
            local e = s:sub(p, p)
            p = p + 1
            if e == 'u' then
                local n = unicode()
                if n >= 0xd800 and n <= 0xdbff then
                    assert(s:sub(p, p + 1) == "\\u", "unpaired JSON surrogate")
                    p = p + 2
                    local lo = unicode()
                    assert(lo >= 0xdc00 and lo <= 0xdfff, "unpaired JSON surrogate")
                    n = 0x10000 + (n - 0xd800) * 1024 + lo - 0xdc00
                end
                assert(n < 0xd800 or n > 0xdfff, "unpaired JSON surrogate")
                pieces[#pieces + 1] = codepoint(n)
            else
                pieces[#pieces + 1] = assert(escapes[e], "invalid JSON escape")
            end
        end
    end
    value = function(depth)
        assert(depth < 128, "JSON nesting limit")
        local c = peek()
        if c == '"' then return quoted() end
        if c == '{' or c == '[' then
            local object = c == '{'
            local t, stop = object and {} or json.array(), object and '}' or ']'
            p = p + 1
            if peek() == stop then p = p + 1; return t end
            while true do
                local k = #t + 1
                if object then
                    k = quoted()
                    assert(peek() == ':', "expected JSON colon")
                    p = p + 1
                end
                t[k] = value(depth + 1)
                local delim = peek()
                p = p + 1
                if delim == stop then return t end
                assert(delim == ',', "expected JSON comma")
            end
        end
        if s:sub(p, p + 3) == 'true' then p = p + 4; return true end
        if s:sub(p, p + 4) == 'false' then p = p + 5; return false end
        if s:sub(p, p + 3) == 'null' then p = p + 4; return json.null end
        local raw = assert(s:match('^%-?%d+%.?%d*[eE]?[+-]?%d*', p), "invalid JSON value")
        assert(not raw:match("^%-?0%d") and not raw:match("%.[eE]") and not raw:match("%.$"), "invalid JSON number")
        p = p + #raw
        return assert(tonumber(raw), "invalid JSON number")
    end
    local result = value(0)
    assert(peek() == "", "trailing JSON data")
    return result
end
local function quote(s)
    return '"' .. s:gsub('[%z\1-\31"\\]', function(c)
        if c == '"' or c == '\\' then return '\\' .. c end
        return string.format("\\u%04x", byte(c))
    end) .. '"'
end
local function encode(v, depth)
    assert(depth < 128, "JSON nesting limit")
    if v == nil or v == json.null then return "null" end
    if type(v) == "string" then return quote(v) end
    if type(v) == "boolean" then return tostring(v) end
    if type(v) == "number" then
        assert(v == v and math.abs(v) < math.huge, "non-finite JSON number")
        return string.format("%.17g", v)
    end
    assert(type(v) == "table", "unsupported JSON value")
    local arr, count = getmetatable(v) == array_mt or #v > 0, 0
    local parts = {}
    for key, element in pairs(v) do
        count = count + 1
        if arr then
            assert(type(key) == "number" and key >= 1 and key <= #v and key == floor(key), "sparse JSON array")
            parts[key] = encode(element, depth + 1)
        else
            assert(type(key) == "string", "expected a JSON object field name")
            parts[count] = quote(key) .. ":" .. encode(element, depth + 1)
        end
    end
    if arr then
        assert(count == #v, "sparse JSON array")
        return "[" .. table.concat(parts, ",") .. "]"
    end
    return "{" .. table.concat(parts, ",") .. "}"
end
function json.encode(v) return encode(v, 0) end

local function log(level, message)
    send(char(14) .. bytes(level) .. bytes(tostring(message):sub(1, 4096)))
end
local function invoke(op, data, payload)
    send(char(5, op) .. data, payload)
    local r = receive()
    assert(r.byte() == 6, "invalid response from Rift")
    return r
end
local function reply(op, data, payload)
    local r = invoke(op, data, payload)
    local ok, n, s = r.byte(), r.number(), r.text()
    if ok ~= 1 then error(s, 3) end
    return n, s, r
end
local function bool(op, data)
    local n = reply(op, data)
    return n ~= 0
end
local function optional(s) if #s > 0 then return s end return nil end
local function decoded(s) if #s > 0 then return json.decode(s) end return nil end
local function text(value)
    if type(value) == "table" then
        if type(value.mini) == "string" and not value.args then return "mini:" .. value.mini end
        if type(value.legacy) == "string" then return "legacy:" .. value.legacy end
        if type(value.message) == "string" and not value.args then return "message:" .. value.message end
        return "json:" .. json.encode(value)
    end
    return tostring(value or "")
end
local function handle(op, data, payload)
    local r = invoke(op, data, payload)
    local id, reason = r.wide(), r.text()
    if id == 0 then error(reason, 3) end
    return id
end
local function now()
    return invoke(37, "").wide()
end

-- Job and web messages can have a binary tail. Their control frame carries a
-- 32-bit size, avoiding the ordinary 16-bit field and frame limits.
local job_limit = 4 * 1024 * 1024
local web_limit = 256 * 1024
local function read_bytes(n)
    local data = n == 0 and "" or assert(input:read(n), "proxy closed pipe")
    assert(#data == n, "truncated payload")
    return data
end
local function read_job(r)
    local n = r.number()
    r.done()
    assert(n <= job_limit, "job exceeds 4 MiB")
    return read_bytes(n)
end

local function read_settings(n)
    assert(n >= 1 and n <= 65536, "invalid settings length")
    return json.decode(read_bytes(n))
end

local function boot()
    local r = receive()
    assert(r.byte() == 1 and r.text() == "rift:component/7", "component protocol mismatch")
    assert(r.text() == "", "unexpected contract")
    local cfg = {
        release = r.text(), name = r.text(), size = r.number(), root = r.text(),
        allow = r.text(), routes = r.text(), timeout = r.number(), worker = r.byte() == 1,
        ffi = r.byte() == 1, native = r.byte() == 1, jit = r.byte() == 1,
        memory = r.number() * 1024, version = r.text(), entry = r.text(), env = {},
    }
    while true do
        local key = r.text()
        if key == "" then break end
        cfg.env[key] = r.text()
    end
    r.done()
    cfg.settings = read_settings(cfg.size)
    return cfg
end

local function runtime(cfg)
    assert(jit and jit.version_num >= 20100, "Rift requires LuaJIT 2.1")
    if not cfg.jit then
        jit.off()
        jit.flush()
        jit.on = function() error("JIT compiler disabled", 2) end
    end
    if not cfg.ffi then
        package.loaded.ffi = nil
        package.preload.ffi = function() error("ffi requires ffi=true", 2) end
    end
    local root = cfg.root
    package.path = table.concat({root .. "/?.lua", root .. "/?/init.lua",
        root .. "/lua/?.lua", root .. "/lua/?/init.lua"}, ";")
    if cfg.native then
        package.cpath = table.concat({root .. "/?.so", root .. "/lua/?.so",
            root .. "/?.dll", root .. "/lua/?.dll", package.cpath}, ";")
    else
        package.loadlib = nil
        package.cpath = ""
        package.loaders[3], package.loaders[4] = nil, nil
    end
    os.getenv = function(key) return cfg.env[key] end
    os.exit = function() error("os.exit disabled in persistent plugins", 2) end
    local function stream(level)
        local file = {}
        function file:write(...)
            local pieces = {}
            for i = 1, select('#', ...) do pieces[i] = tostring(select(i, ...)) end
            log(level, table.concat(pieces))
            return self
        end
        function file:flush() return true end
        function file:setvbuf() return true end
        return file
    end
    io.stdout, io.stderr = stream("info"), stream("error")
    local original_output = io.output
    function io.output(file)
        if file ~= nil then return original_output(file) end
        local current = original_output()
        if current == output then return io.stdout end
        return current
    end
    function io.write(...) return io.output():write(...) end
    function print(...)
        local words = {}
        for i = 1, select('#', ...) do words[i] = tostring(select(i, ...)) end
        log("info", table.concat(words, "\t"))
    end
    -- Trusted code has ordinary Lua I/O. These checks bound the Lua heap
    -- between callbacks and during interpreted loops, separate from the
    -- process-level wall clock deadline enforced by the Gyr supervisor.
    if cfg.memory == 0 then return function() end end
    local memory = collectgarbage
    local function check_memory()
        if memory("count") > cfg.memory then
            memory("collect")
            if memory("count") > cfg.memory then error("LuaJIT memory limit exceeded", 0) end
        end
    end
    debug.sethook(check_memory, "", 10000)
    return check_memory
end

local function grants(cfg)
    local recognized = {}
    local function declare(group, calls, restricted)
        for key in calls:gmatch("%S+") do recognized[group .. "." .. key] = not restricted end
    end
    declare("players", "list get visible names message action-bar title tab-list boss-bar kick dialog clear-dialog menu close-menu update-menu broadcast transfer lookup search set-language")
    declare("text", "render plain to-legacy to-mini")
    declare("bus", "publish subscribe unsubscribe")
    declare("bus", "request stream-publish", true)
    declare("servers", "control create remove start stop download", true)
    declare("permissions", "groups list-groups has check in-group meta")
    declare("permissions", "set add-group remove-group set-meta", true)
    declare("store", "get set delete increment list")
    declare("timers", "every after cancel")
    declare("meta", "name version clock time api")
    declare("cluster", "lease renew release is-leader peer")
    declare("meta", "data-dir config-dir", true)
    declare("log", "log")
    declare("background", "defer resolve run is-worker")
    if cfg.allow == "*" then return recognized end
    local granted = {}
    for key in cfg.allow:gmatch("%S+") do
        assert(recognized[key] ~= nil, "unknown LuaJIT capability " .. key)
        granted[key] = true
    end
    return granted
end

local function identity(target)
    if type(target) == "table" then target = target.uuid or target.name or target.connection_id end
    assert(target ~= nil, "expected a player")
    -- tostring shortens large connection IDs or prints them in scientific
    -- notation. These IDs fit exactly in a Lua number.
    if type(target) == "number" then
        assert(target > 0 and target <= 9007199254740991 and floor(target) == target, "invalid connection ID")
        return "#" .. string.format("%.0f", target)
    end
    return tostring(target)
end
local function player(r)
    local result = {
        connection_id = r.wide(), protocol = r.number(), name = r.text(), uuid = r.text(),
        server = optional(r.text()), ip = r.text(), locale = optional(r.text()), language = optional(r.text()),
        visible_to = optional(r.text()), properties = json.array(),
    }
    result.peer_ip = result.ip
    for i = 1, r.byte() do
        local entry = {name = r.text(), value = r.text()}
        if r.byte() == 1 then entry.signature = r.text() end
        result.properties[i] = entry
    end
    result.peer = optional(r.text())
    return result
end
local function historical(r)
    return {uuid = r.text(), name = r.text(), first_seen = r.wide(), last_seen = r.wide(),
        last_ip = r.text(), last_server = r.text(), online = r.byte() == 1, language = optional(r.text())}
end
local function directory(op, payload, read)
    local n, _, r = reply(op, payload)
    local result = json.array()
    for i = 1, n do result[i] = read(r) end
    r.done()
    return result
end

local function host(cfg, allowed)
    local api = {
        enabled = true,
        json = json, cluster = {}, meta = {}, players = {}, permissions = {}, servers = {}, store = {},
        text = {}, bus = {}, timers = {}, menus = {}, background = {}, http = {},
    }
    local function bind(group, method, fn)
        local key = group .. "." .. method:gsub("_", "-")
        api[group][method] = function(...)
            if not allowed[key] then error("missing capability " .. key, 2) end
            return fn(...)
        end
    end
    local p, meta = api.players, api.meta
    if allowed["meta.name"] then meta.name = cfg.name end
    if allowed["meta.version"] then meta.version = cfg.release end
    if allowed["meta.api"] then meta.api = "0.3.0" end
    if allowed["meta.data-dir"] then meta.data_dir = cfg.root .. "/data" end
    if allowed["meta.config-dir"] then meta.config_dir = cfg.root .. "/config" end
    api.plugin_name, meta.plugin_version = cfg.name, cfg.version
    function api.try(fn, ...)
        local ok, a, b = pcall(fn, ...)
        if not ok then return nil, tostring(a) end
        return a, b
    end
    function api.log(level, message)
        assert(allowed["log.log"], "missing capability log.log")
        if message == nil then message, level = level, "info" end
        assert(level == "trace" or level == "debug" or level == "info" or level == "warn" or level == "error", "invalid log level")
        log(level, message)
    end
    bind("meta", "time", os.time)
    bind("meta", "clock", function() return now() / 1000 end)
    api.time, api.clock = meta.time, meta.clock
    bind("players", "list", function(server) return directory(16, bytes(server), player) end)
    p.count = function(server) return #p.list(server) end
    bind("players", "visible", function(viewer, subject)
        if viewer == false or not subject then return false end
        local who = viewer == nil and "" or identity(viewer)
        if viewer ~= nil and who == "" then return false end
        return bool(29, char(10) .. bytes(who) .. bytes(identity(subject)) .. bytes(""))
    end)
    bind("players", "get", function(id) return directory(12, bytes(identity(id)), player)[1] end)
    bind("players", "names", function(prefix) return directory(13, bytes(prefix), function(r) return r.text() end) end)
    bind("players", "lookup", function(id) return directory(26, bytes(identity(id)), historical)[1] end)
    bind("players", "search", function(prefix, limit) return directory(27, bytes(prefix) .. u32(limit or 10), historical) end)
    bind("players", "broadcast", function(value, server)
        local n = reply(2, bytes(text(value)) .. bytes(server))
        return n
    end)
    for name, op in pairs({message = 1, kick = 3, action_bar = 18}) do
        bind("players", name, function(id, value) return bool(op, bytes(identity(id)) .. bytes(text(value))) end)
    end
    for name, op in pairs({transfer = 4, close_menu = 10, set_language = 28}) do
        bind("players", name, function(id, value) return bool(op, bytes(identity(id)) .. bytes(value)) end)
    end
    local function document(data)
        if type(data) == "string" then return data end
        return json.encode(data)
    end
    local function screen(op, id, key, body)
        local target = bytes(identity(id))
        if (op == 8 or op == 21) and #body > 60000 then
            if #body > 262144 or (op == 21 and (not key or key == "")) then return false end
            return reply(40, target .. bytes(key) .. u32(#body), body) ~= 0
        end
        return bool(op, target .. (key and bytes(key) or "") .. bytes(body))
    end
    for name, op in pairs({menu = 8, dialog = 9}) do
        bind("players", name, function(id, data) return screen(op, id, nil, document(data)) end)
    end
    bind("players", "clear_dialog", function(id) return bool(11, bytes(identity(id))) end)
    bind("players", "tab_list", function(id, header, footer)
        return bool(17, bytes(identity(id)) .. bytes(text(header)) .. bytes(text(footer)))
    end)
    bind("players", "title", function(id, title, subtitle, times)
        if type(title) == "table" and (title.title or title.subtitle) then
            times, subtitle, title = title, title.subtitle, title.title
        end
        times = times or {}
        return bool(19, bytes(identity(id)) .. bytes(text(title)) .. bytes(text(subtitle))
            .. u32(times.fade_in or 10) .. u32(times.stay or 70) .. u32(times.fade_out or 20))
    end)
    for name, op in pairs({boss_bar = 20, update_menu = 21}) do
        bind("players", name, function(id, key, data)
            return screen(op, id, key, data and document(data) or "")
        end)
    end
    for name, op in pairs({render = 22, plain = 23, to_legacy = 24, to_mini = 34}) do
        bind("text", name, function(value, lang)
            local _, result = reply(op, bytes(text(value)) .. bytes(lang))
            if name == "render" then return json.decode(result) end
            return result
        end)
    end
    function api.text.message(key, args) return {message = key, args = args} end
    function api.text.mini(s, args) return {mini = s, args = args} end
    function api.text.legacy(s) return {legacy = s} end
    function api.text.escape(s) return (s:gsub("([\\<])", "\\%1")) end
    local function store(op, ns, key, data)
        data = data or ""
        assert(#data <= 65536, "store value exceeds 64 KiB")
        return reply(35, char(op) .. bytes(ns) .. bytes(key) .. u32(#data), data)
    end
    local function store_bytes(n)
        assert(n <= 65536, "invalid private store field")
        if n == 0 then return "" end
        local value = input:read(n)
        assert(value and #value == n, "truncated private store reply")
        return value
    end
    bind("store", "get", function(ns, key)
        local n, _, r = store(1, ns, key)
        if n == 0 then return nil end
        local size = r.number()
        r.done()
        return store_bytes(size)
    end)
    bind("store", "set", function(ns, key, value) store(2, ns, key, assert(value)); return true end)
    bind("store", "delete", function(ns, key) return store(3, ns, key) ~= 0 end)
    bind("store", "increment", function(ns, key, delta)
        delta = delta or 1
        assert(delta == floor(delta) and math.abs(delta) <= 9007199254740991, "invalid increment")
        local _, value = store(4, ns, key, string.format("%.0f", delta))
        return tonumber(value)
    end)
    bind("store", "list", function(ns, prefix)
        local n, _, r = store(5, ns, prefix)
        r.done()
        local entries = json.array()
        for i = 1, n do
            local row = reader(store_bytes(6))
            local k = row.byte() * 256 + row.byte()
            local v = row.number()
            entries[i] = {key = store_bytes(k), value = store_bytes(v)}
        end
        return entries
    end)
    bind("permissions", "has", function(id, key) return bool(5, bytes(identity(id)) .. bytes(key)) end)
    local function query(kind, id, key, contexts)
        return reply(29, char(kind) .. bytes(identity(id)) .. bytes(key)
            .. bytes(contexts and document(contexts)))
    end
    bind("permissions", "check", function(id, key, contexts)
        local state = query(7, id, key, contexts)
        if state == 0 then return nil end
        return state == 2
    end)
    bind("permissions", "in_group", function(id, group)
        local state = query(9, id, group)
        return state ~= 0
    end)
    bind("permissions", "meta", function(id, key)
        if not key or type(key) == "table" then
            local _, profile = query(8, id, "", key)
            return json.decode(profile)
        end
        local _, value = reply(6, bytes(identity(id)) .. bytes(key))
        return optional(value)
    end)
    bind("permissions", "groups", function(id)
        local n, _, r = reply(29, char(4) .. bytes(identity(id)))
        local result = json.array()
        for i = 1, n do
            if i > 1 and (i - 1) % 960 == 0 then
                r.done()
                local remaining
                remaining, _, r = reply(29, char(12))
                assert(remaining == n - i + 1, "invalid membership page")
            end
            result[i] = r.text()
        end
        r.done()
        return result
    end)
    bind("permissions", "list_groups", function()
        local pages, retries = {}, 0
        while true do
            local kind, data = reply(29, char(5, #pages > 0 and 1 or 0))
            if kind == 2 then
                retries, pages = retries + 1, {}
                assert(retries <= 3, "group directory changed while reading")
            else
                pages[#pages + 1] = data
                if kind == 0 then return json.decode(table.concat(pages)) end
            end
        end
    end)
    local function expiry(options)
        if not options then return 0 end
        if type(options) == "number" then return options end
        assert(not (options.expires_at and options.expires_in), "specify a single expiry")
        local at = options.expires_at or (options.expires_in and os.time() + options.expires_in) or 0
        assert(at == floor(at) and at >= 0 and at <= 9007199254740991, "invalid expiry")
        return at
    end
    bind("permissions", "set", function(id, key, value, options)
        assert(value == nil or type(value) == "boolean", "permission is true, false or nil")
        local data = bytes(identity(id)) .. bytes(key) .. char(value == nil and 0 or value and 2 or 1)
        if not options then return bool(29, char(1) .. data) end
        return bool(29, char(11) .. data .. bytes(document(options.contexts or {})) .. u64(expiry(options)))
    end)
    bind("permissions", "add_group", function(id, group, options)
        return bool(29, char(2) .. bytes(identity(id)) .. bytes(group) .. u64(expiry(options)))
    end)
    bind("permissions", "remove_group", function(id, group)
        return bool(29, char(3) .. bytes(identity(id)) .. bytes(group))
    end)
    bind("permissions", "set_meta", function(id, key, value, options)
        return bool(29, char(6) .. bytes(identity(id)) .. bytes(key)
            .. (value == nil and char(0) or char(1) .. bytes(value))
            .. bytes(document(options and options.contexts or {})) .. u64(expiry(options)))
    end)
    for _, method in ipairs({"create", "remove", "start", "stop", "download", "control"}) do
        bind("servers", method, function(target, settings)
            local _, body = reply(30, bytes("servers." .. method) .. bytes(target)
                .. bytes(method == "control" and document(settings or {}) or ""))
            -- The management API returns plain operator receipts for
            -- lifecycle requests, and JSON for inventories and flags.
            if body:sub(1, 1) == "{" or body:sub(1, 1) == "[" or body == "true" or body == "false" then
                return json.decode(body)
            end
            return body
        end)
    end
    bind("bus", "publish", function(subject, payload, response)
        local count = reply(7, bytes(subject) .. bytes(payload) .. bytes(response))
        return count
    end)
    for method, kind in pairs({request = 1, stream_publish = 2}) do
        bind("bus", method, function(subject, payload, timeout)
            if timeout == nil then timeout = 5000 end
            assert(type(timeout) == "number" and timeout == floor(timeout) and timeout >= 1 and timeout <= 60000,
                "bus request timeout must be 1 through 60000 ms")
            local r = invoke(31, char(kind) .. u32(timeout) .. bytes(subject) .. bytes(payload))
            local ok, seq, result = r.byte(), r.wide(), r.text()
            if ok ~= 1 then error(result, 2) end
            if kind == 1 then return result end
            return seq
        end)
    end
    api.publish, api.request, api.stream_publish = api.bus.publish, api.bus.request, api.bus.stream_publish
    function api.http.request(target, options)
        if type(target) == "table" then options, target = target, target.url end
        options = options or {}
        local request = {bytes(options.method or "GET"), bytes(target)}
        for name, value in pairs(options.headers or {}) do
            request[#request + 1] = bytes(name) .. bytes(value)
        end
        request[#request + 1] = bytes("") .. bytes(options.body)
        local status, body, r = reply(38, table.concat(request))
        local headers = {}
        while true do
            local name = r.text()
            if name == "" then break end
            headers[name:lower()] = r.text()
        end
        r.done()
        return {status = status, body = body, headers = headers}
    end
    bind("background", "is_worker", function() return cfg.worker end)
    bind("background", "defer", function() return handle(32, "") end)
    return api, bind
end

local function decision(value, event)
    if value == nil or value == true then return char(0) end
    if type(value) == "string" then
        if event == "command" then return char(3) .. bytes(value) end
        if event == "route" or event == "initial_server" then return char(2) .. bytes(value) end
        return char(1) .. bytes(value)
    end
    if value == false then return char(1) .. bytes("Connection rejected") end
    assert(type(value) == "table", "expected a decision table")
    if value.deny or value.reject then
        local reason = value.deny or value.reject
        return char(1) .. bytes(reason == true and "Connection rejected" or text(reason))
    end
    if value.server or value.backend then return char(2) .. bytes(value.server or value.backend) end
    if value.message then return char(3) .. bytes(text(value.message)) end
    if value.queue then return char(4) .. bytes(value.queue) end
    if value.leave_queue then return char(5) end
    if value.continue then return char(0) end
    error("unrecognized hook decision")
end

-- LuaJIT has byte strings. Validate even the entries that will be
-- discarded by prefix filtering before the host receives the response.
local function utf8_valid(s)
    local i = s:find("[\128-\255]")
    while i do
        local b = byte(s, i)
        if b < 194 or b > 244 then return false end
        local last = i + (b < 224 and 1 or b < 240 and 2 or 3)
        if last > #s then return false end
        for j = i + 1, last do
            local c = byte(s, j)
            if c < 128 or c > 191 then return false end
        end
        local c = byte(s, i + 1)
        if (b == 224 and c < 160) or (b == 237 and c >= 160)
            or (b == 240 and c < 144) or (b == 244 and c >= 144) then return false end
        i = s:find("[\128-\255]", last + 1)
    end
    return true
end
local function suggestion_word(value)
    assert(type(value) == "string" and #value >= 1 and #value <= 256
        and not value:find("[%z\1-\31\127]") and not value:find("\194[\128-\159]") and utf8_valid(value),
        "suggestions require 1 to 256 UTF-8 bytes without control characters")
    return value
end
local function suggestion_count(values)
    assert(type(values) == "table" and #values <= 1024, "expected at most 1024 suggestions")
    local count = 0
    for k in pairs(values) do
        assert(type(k) == "number" and k >= 1 and k <= #values and floor(k) == k, "invalid suggestion index")
        count = count + 1
    end
    assert(count == #values, "sparse suggestion list")
    return count
end
local function selections(values, prefix)
    suggestion_count(values)
    prefix = prefix:lower()
    local data, seen = {}, {}
    for _, entry in ipairs(values) do
        local word, tip = entry, nil
        if type(entry) == "table" then
            for key in pairs(entry) do
                assert(key == "text" or key == "tooltip", "unknown suggestion field")
            end
            word, tip = entry.text, entry.tooltip
        end
        suggestion_word(word)
        if tip == nil then tip = ""
        elseif type(tip) == "table" then
            tip = text(tip)
            assert(utf8_valid(tip), "invalid UTF-8 in suggestion tooltip")
        else tip = "plain:" .. suggestion_word(tip) end
        assert(#tip <= 32773, "suggestion tooltip is too long")
        if #data < 100 and not seen[word] and sub(word, 1, #prefix):lower() == prefix then
            seen[word] = true
            data[#data + 1] = bytes(word) .. bytes(tip)
        end
    end
    local response = char(#data) .. table.concat(data)
    if #response > 65529 then return char(10) .. u32(#response), response end
    return char(7) .. response
end
local function words(values, limit)
    assert(type(values) == "table" and #values <= limit, "too many registered values")
    local out = {char(#values)}
    for _, word in ipairs(values) do out[#out + 1] = bytes(word) end
    return table.concat(out)
end
local function status(value)
    if not value then return char(0) end
    local function number(n) return n and char(1) .. u32(n) or char(0) end
    local samples = value.sample
    local data = {char(6), bytes(text(value.motd or value.description)), bytes(value.version),
        number(value.protocol), number(value.online), number(value.maximum or value.max), char(samples and 1 or 0)}
    if samples then
        assert(#samples <= 32, "too many sample entries")
        data[#data + 1] = char(#samples)
        for _, name in ipairs(samples) do data[#data + 1] = bytes(text(name)) end
    end
    data[#data + 1] = bytes(value.favicon)
    return table.concat(data)
end
local function response(value, web)
    if value == nil then return char(0) end
    if type(value) == "string" then value = {body = value} end
    assert(type(value) == "table", "invalid HTTP extension response")
    local mime, body = value.content_type or value.mime, value.body
    if value.json ~= nil then body, mime = json.encode(value.json), "application/json" end
    if type(body) == "table" then body, mime = json.encode(body), "application/json" end
    local status = value.status or 200
    mime = mime or (web and "text/plain; charset=utf-8" or "text/plain")
    assert(type(status) == "number" and status == floor(status) and status >= 200 and status <= 599
        and type(mime) == "string" and #mime <= 256
        and type(body) == "string" and #body <= (web and web_limit or 32768), "invalid HTTP extension response")
    local head = char(9) .. u32(status) .. bytes(mime)
    if web then return head .. u32(#body), body end
    return head .. bytes(body)
end
local hooks = {
    [0] = "route", "login", "initial_server", "join", "disconnect", "before_transfer",
    "after_transfer", "chat", "command", "kick", "message", "menu", "dialog", "timer",
    "status", "suggest", "http", "event", "console", "job_done",
}
local known = {reload = true, shutdown = true, work = true}
for i = 0, 19 do known[hooks[i]] = true end
local function context(kind, r)
    if kind == 18 then
        local actor, command, args = r.text(), r.text(), r.text()
        return {console = true, actor = actor, name = "CONSOLE", uuid = "", command = command, args = args}
    end
    if kind == 17 then
        local subject, payload = r.text(), r.text()
        return {subject = subject, payload_json = payload, payload = decoded(payload)}
    end
    if kind == 16 then
        local ctx = {actor = r.text(), plugin = r.text(), method = r.text(), path = r.text(), query = r.text()}
        local mode = r.byte()
        if mode == 0 then
            ctx.body, ctx.context = r.text(), decoded(r.text())
            return ctx
        end
        local count = r.number()
        assert(mode == 1 and count <= 4096, "invalid web request")
        ctx.headers = {}
        for i = 1, count do
            local key = r.text()
            ctx.headers[key] = r.text()
        end
        local size, length = r.number(), r.number()
        r.done()
        assert(size <= 1024 * 1024 and length <= web_limit, "web request too large")
        local data = read_bytes(size)
        ctx.body = read_bytes(length)
        ctx.context = json.decode(data)
        return ctx, true
    end
    if kind == 14 then
        return {listener = r.text(), protocol = r.number(), hostname = r.text(), peer_ip = r.text(),
            backend = optional(r.text()), maintenance = r.byte() == 1, online = r.wide(), maximum = r.wide()}
    end
    if kind == 10 then
        return {handle = r.wide(), subject = r.text(), payload = r.text(), reply = optional(r.text())}
    end
    local ctx = {
        connection_id = r.wide(), protocol = r.number(), listener = r.text(), name = r.text(), uuid = r.text(),
        hostname = r.text(), peer_ip = r.text(), server = optional(r.text()), target = optional(r.text()),
        language = optional(r.text()), command = optional(r.text()), console = false,
    }
    local line = r.text()
    if kind == 0 then
        ctx.default_backend = ctx.target
        ctx.peer_addr, ctx.peer_port = r.text(), r.number()
        ctx.local_addr, ctx.local_ip, ctx.local_port = r.text(), r.text(), r.number()
    end
    if kind == 1 or kind == 2 then ctx.default_server = ctx.target end
    if kind == 4 or kind == 5 or kind == 6 or kind == 9 then ctx.reason = optional(line) end
    if kind == 6 then ctx.success, ctx.previous_server = r.byte() == 1, ctx.server end
    if kind == 7 then
        ctx.kind, ctx.text = ctx.command and "command" or "message", line
        if ctx.command then ctx.args = line:sub(#ctx.command + 1):match("^%s*(.*)") end
    end
    if kind == 8 or kind == 15 then ctx.args = line end
    if kind == 15 then ctx.word, ctx.position = r.text(), r.number() end
    if kind == 11 then
        ctx.menu, ctx.kind, ctx.action, ctx.click = r.text(), r.text(), optional(r.text()), optional(r.text())
        ctx.text, ctx.reason, ctx.payload, ctx.state = optional(r.text()), optional(r.text()), decoded(r.text()), decoded(r.text())
        local slot, key = r.number(), r.number()
        if slot ~= 4294967295 then ctx.slot = slot end
        if key ~= 4294967295 then ctx.key = key end
    end
    if kind == 12 then ctx.action, ctx.values, ctx.payload = r.text(), decoded(r.text()), decoded(r.text()) end
    return ctx
end

local function main()
    local cfg = boot()
    local check_memory = runtime(cfg)
    local api, bind = host(cfg, grants(cfg))
    local init = true
    local callbacks, commands, definitions, subscriptions, timers, jobs = {}, {}, {}, {}, {}, {}
    local lists = {}
    local claimed, next_id, count = {}, 0, 0
    local function on(name, fn)
        assert(init, "register hooks from init")
        name = name:gsub("-", "_")
        assert(known[name] and type(fn) == "function", "unknown hook " .. name)
        callbacks[name] = callbacks[name] or {}
        table.insert(callbacks[name], fn)
        claimed[name] = true
    end
    api.on = on
    function api.command(name, def, fn)
        assert(init, "register commands from init")
        if type(def) == "function" then def = {run = def} end
        assert(type(def) == "table" and not definitions[name], "invalid or duplicate command")
        def.run = def.run or fn
        assert(type(def.run) == "function", "command run must be a function")
        local suggest, fixed = def.suggest or "none", ""
        if type(suggest) == "function" then
            suggest, claimed.suggest = "dynamic", true
        elseif type(suggest) == "table" then
            fixed = u32(suggestion_count(suggest))
            local values = {}
            for i, word in ipairs(suggest) do values[i] = bytes(suggestion_word(word)) end
            lists[#lists + 1] = table.concat(values)
            suggest = "fixed"
        end
        commands[#commands + 1] = bytes(name) .. bytes(def.permission) .. char(def.console and 1 or 0)
            .. bytes(suggest) .. fixed .. words(def.aliases or {}, 16)
        definitions[name], claimed.command = def, true
    end
    function api.menus.on(menu, selectors)
        on("menu", function(ctx)
            if ctx.menu ~= menu then return end
            local fn = selectors[ctx.kind]
            if type(fn) == "table" then fn = fn[ctx.action] end
            if fn then fn(ctx) end
        end)
    end
    local function dispatch(name, ...)
        for _, fn in ipairs(callbacks[name] or {}) do
            local value = fn(...)
            if value ~= nil then return value end
        end
    end
    local function schedule(ms, callback, repeating)
        assert(not cfg.worker, "workers have no timers")
        assert(ms == floor(ms) and ms >= 1 and ms <= 2147483647, "invalid timer interval")
        assert(count < 1024, "a plugin may hold at most 1024 timers")
        next_id, count = next_id + 1, count + 1
        timers[next_id] = {due = now() + ms, fn = callback, interval = repeating and ms}
        claimed.timer = true
        return next_id
    end
    bind("timers", "every", function(ms, fn) return schedule(ms, fn, true) end)
    bind("timers", "after", function(ms, fn) return schedule(ms, fn, false) end)
    bind("timers", "cancel", function(id)
        if not timers[id] then return false end
        timers[id], count = nil, count - 1
        return true
    end)
    local function lease(name, token, ttl)
        assert(type(token) == "number" and token == floor(token) and token >= 0 and token <= 9007199254740991,
            "invalid lease token")
        assert(type(ttl) == "number" and ttl == floor(ttl) and
            ((token > 0 and ttl == 0) or (ttl >= 100 and ttl <= 3600000)), "invalid lease duration")
        local ok, value = reply(39, bytes(name) .. u64(token) .. u32(ttl))
        if ok == 1 then return tonumber(value) end
    end
    bind("cluster", "lease", function(name, ttl) return lease(name, 0, ttl) end)
    bind("cluster", "renew", function(name, token, ttl)
        assert(token > 0 and ttl > 0, "renew requires a token and a duration")
        return lease(name, token, ttl) ~= nil
    end)
    bind("cluster", "release", function(name, token)
        assert(token > 0, "release requires a token")
        return lease(name, token, 0) ~= nil
    end)
    bind("cluster", "peer", function()
        local r = invoke(37, "")
        r.wide()
        r.byte()
        return optional(r.text())
    end)
    bind("cluster", "is_leader", function()
        local r = invoke(37, "")
        r.wide()
        return r.byte() == 1
    end)
    api.network = api.cluster
    function api.every(name, ms, options, fn)
        if type(options) == "function" then fn, options = options, {} end
        local scope = options.scope or "cluster"
        assert(scope == "cluster" or scope == "peer", "invalid job scope")
        return api.timers.every(ms, function()
            local leader = api.network.is_leader()
            if scope == "peer" or leader then fn({api_version = 3, job = name, leader = leader, scope = scope}) end
        end)
    end
    api.after, api.cancel = api.timers.after, api.timers.cancel
    local function earliest()
        local id, next_timer
        for key, t in pairs(timers) do
            if not next_timer or t.due < next_timer.due or (t.due == next_timer.due and key < id) then
                id, next_timer = key, t
            end
        end
        return id, next_timer
    end
    local function delay()
        local _, t = earliest()
        return u32(t and math.max(1, t.due - now()) or 0)
    end
    local function tick()
        local id, t = earliest()
        if not t then return end
        local current = now()
        if current < t.due then return end
        if t.interval then t.due = current + t.interval else timers[id], count = nil, count - 1 end
        if t.fn then t.fn(id) else dispatch("timer", {handle = id}) end
    end
    bind("bus", "subscribe", function(subject, options, fn)
        if type(options) == "function" then fn, options = options, nil end
        local group = type(options) == "table" and (options.queue or options.queue_group or "") or options
        local id = reply(14, bytes(subject) .. bytes(group))
        subscriptions[id] = {fn = fn, subject = subject}
        claimed.message = true
        return id
    end)
    bind("bus", "unsubscribe", function(id)
        local ok = bool(15, u64(id))
        if ok then subscriptions[id] = nil end
        return ok
    end)
    api.subscribe, api.unsubscribe = api.bus.subscribe, api.bus.unsubscribe
    bind("background", "run", function(payload, fn)
        assert(type(payload) == "string" and #payload <= job_limit, "job input exceeds 4 MiB")
        local id = handle(25, u32(#payload), payload)
        jobs[id] = fn
        return id
    end)
    bind("background", "resolve", function(id, result)
        return bool(33, u64(id) .. decision(result, "command"))
    end)
    api.defer, api.resolve = api.background.defer, api.background.resolve
    api.plugins = {name = cfg.name, version = cfg.version}
    _G.rift, package.loaded.rift = api, api
    for name, value in pairs(api) do
        if type(value) == "table" then package.loaded["rift." .. name] = value end
    end
    local work_file = cfg.entry ~= "" and cfg.entry or "worker.lua"
    local entry = cfg.root .. "/" .. (cfg.worker and work_file or "init.lua")
    local chunk, err = loadfile(entry)
    if not chunk and cfg.worker and cfg.entry == "" then
        local f = io.open(entry, "rb")
        if f then f:close() else chunk, err = loadfile(cfg.root .. "/init.lua") end
    end
    assert(chunk, err)
    chunk(cfg.name, cfg.settings)
    init = false
    check_memory()
    if cfg.worker then
        assert(callbacks.work, "background worker must register a work hook")
        send(char(2))
    else
        local mask = 0
        for i = 0, 17 do if claimed[hooks[i]] then mask = mask + 2 ^ i end end
        assert(#commands <= 64, "too many commands")
        local data = table.concat(lists)
        local head = #lists > 0 and char(15) .. u32(#data) or char(2)
        send(head .. u32(mask) .. delay() .. char(#commands) .. table.concat(commands), data)
        lists = nil
    end

    local function call(r)
        local kind = r.byte()
        if kind == 19 then
            local id, ok, payload = r.wide(), r.byte(), read_job(r)
            local done = jobs[id]
            jobs[id] = nil
            local value, reason
            if ok == 1 then value = payload else reason = payload end
            if done then done(value, reason) else dispatch("job_done", id, value, reason) end
            return char(0)
        end
        local ctx, web = context(kind, r)
        r.done()
        ctx.api_version = 3
        if ctx.name and not ctx.console then
            ctx.has_permission = function(node) return api.permissions.has(ctx.uuid ~= "" and ctx.uuid or ctx.name, node) end
        end
        if kind == 8 or kind == 18 then
            local command = assert(definitions[ctx.command], "unregistered command")
            assert(kind == 8 or command.console, "not a console command")
            return decision(command.run(ctx), "command")
        end
        if kind == 15 then
            local command = assert(definitions[ctx.command], "unregistered suggestion")
            local prefix = ctx.word
            return selections(command.suggest(ctx) or {}, prefix)
        end
        if kind == 10 then
            local subscription = subscriptions[ctx.handle]
            if subscription then
                ctx.subscription = subscription.subject
                if subscription.fn then subscription.fn(ctx); return char(0) end
            end
        end
        local event = hooks[kind]
        local value = dispatch(event, ctx)
        if event == "status" then return status(value) end
        if event == "http" then return response(value, web) end
        if kind == 3 or kind == 4 or kind == 6 or kind >= 10 then return char(0) end
        return decision(value, event)
    end

    while true do
        local r = receive()
        local op = r.byte()
        if op == 7 then
            dispatch("shutdown", "Rift stopped")
            return
        elseif cfg.worker then
            assert(op == 11, "expected job request")
            local ok, value = pcall(dispatch, "work", read_job(r))
            if not ok then value = tostring(value) end
            value = value or ""
            if type(value) ~= "string" then ok, value = false, "invalid job result" end
            if #value > job_limit then ok, value = false, "job output exceeds 4 MiB" end
            check_memory()
            send(char(12, ok and 1 or 0) .. u32(#value), value)
        else
            local function execute()
                if op == 3 then return call(r) end
                if op == 9 then tick()
                elseif op == 13 then
                    local n = r.number()
                    r.done()
                    local settings = read_settings(n)
                    local result = dispatch("reload", settings)
                    if result == false or type(result) == "string" then error(result or "reload refused") end
                    cfg.settings = settings
                elseif op ~= 10 then error("unknown component request") end
                return char(0)
            end
            local ok, data, payload = pcall(execute)
            check_memory()
            if not ok then
                local message = tostring(data):sub(1, 960)
                if message:find("memory limit exceeded", 1, true) then error(message) end
                data = char(op == 13 and 1 or 8) .. bytes(message)
            end
            send(char(4) .. delay() .. data, payload)
        end
    end
end

local ok, failure = pcall(main)
if not ok then
    pcall(send, char(8) .. bytes(tostring(failure):sub(1, 512)))
end
