-- 打开音效星云。路径和端口读项目里的 config.json。
-- 装了 ReaWebAPI 扩展时在 REAPER 自己的窗口里打开（可停靠），没装就照旧用浏览器。
-- 脚本可以单独复制到别的机器：找不到项目时会让你选一次 serve.py，之后记住。

local TITLE = "音效星云"
local WAIT_SEC = 60 -- 等服务起来最多等多久
local DEFAULT_ROOT = "" -- 可以填项目目录；留空时脚本在项目的 reaper\ 里就能自己找到，否则第一次运行会让你选 serve.py

local function exists(path)
  local handle = io.open(path, "rb")
  if handle then
    handle:close()
    return true
  end
  return false
end

-- 项目位置：脚本放在项目的 reaper\ 目录里时用上一级；否则用上次记住的；再不行让用户选 serve.py
local function find_root()
  local here = debug.getinfo(1, "S").source:match("^@(.+)[\\/][^\\/]+$") or ""
  local candidates = {
    here:match("^(.+)[\\/]reaper$"),
    reaper.GetExtState("SFX_Nebula", "root"),
    DEFAULT_ROOT,
  }
  -- 第一项可能是 nil，不能用 ipairs（遇到 nil 就停，后面的都不看了）
  for i = 1, 3 do
    local dir = candidates[i]
    if dir and dir ~= "" and exists(dir .. [[\serve.py]]) then return dir end
  end
  local ok, picked = reaper.GetUserFileNameForRead("", "找到音效星云项目里的 serve.py", "serve.py")
  if not ok then return nil end
  local dir = picked:match("^(.+)[\\/][^\\/]+$")
  if dir and exists(dir .. [[\serve.py]]) then
    reaper.SetExtState("SFX_Nebula", "root", dir, true)
    return dir
  end
  return nil
end

local root = find_root()
if not root then
  reaper.MB("没找到音效星云项目（需要 serve.py）。", TITLE, 0)
  return
end

local function read_text(path)
  local handle = io.open(path, "rb")
  if not handle then return "" end
  local text = handle:read("*a") or ""
  handle:close()
  return text
end

local function json_string(text, key)
  local value = text:match('"' .. key .. '"%s*:%s*"([^"]*)"')
  if not value then return "" end
  return (value:gsub("\\\\", "\\"))
end

local config_text = read_text(root .. [[\config.json]])
local py = json_string(config_text, "python")
local serve = root .. [[\serve.py]]

if not exists(serve) then
  reaper.MB("找不到服务脚本：\n" .. serve, TITLE, 0)
  return
end

if py == "" or not exists(py) then
  -- 配置里的 Python 不在了（比如迁移到新电脑没改 config.json），试试 PATH 里的
  local found = reaper.ExecProcess('cmd /c where python.exe', 5000) or ""
  local first = found:match("^0\n([^\r\n]+)")
  if first and not first:lower():find("windowsapps", 1, true) and exists(first) then
    py = first
  else
    reaper.MB("没找到 Python，音效星云起不来。\n\n" ..
      "1. 装 Python 3.9 或更新版本（python.org，安装时勾上 Add python.exe to PATH）；\n" ..
      "2. 或者把 config.json 里的 \"python\" 改成 python.exe 的完整路径：\n   " .. root .. [[\config.json]] ..
      (py ~= "" and ("\n\n现在配置的是：\n" .. py) or ""), TITLE, 0)
    return
  end
end

-- 有 pythonw.exe 就用它在后台跑服务，不弹命令行窗口；输出写到项目的 data\serve.log
-- 没装 ReaWebAPI 时走浏览器，没有心跳能关服务，所以仍用带命令行窗口的 python（关窗口即停）
local console_py = py
local pyw = py:gsub("[Pp][Yy][Tt][Hh][Oo][Nn]%.[Ee][Xx][Ee]$", "pythonw.exe")
if pyw ~= py and exists(pyw) then
  py = pyw
elseif py == "python" then
  py = "pythonw"
end
local log_file = root .. [[\data\serve.log]]

local function launch(args, windowless)
  -- start "" 让 cmd 立刻返回；pythonw 本身没有窗口，cmd 用 /B 也不再开新窗口
  local cmd
  if windowless then
    cmd = 'cmd /c start "" /B "' .. py .. '" "' .. serve .. '"' .. (args or "")
  else
    cmd = 'cmd /c start "SFX Nebula" /MIN "' .. console_py .. '" "' .. serve .. '"' .. (args or "")
  end
  reaper.ExecProcess(cmd, -1)
end

local web = reaper.APIExists("ReaWeb_OpenDev")

-- ---------------------------------------------------------------------------
-- 插入：页面用 reaper.host.send 发来一行文本，这里直接调 ReaScript 插入，不经过 reapy。
-- 格式（Tab 分隔，路径放最后）：insert <请求号> <cursor|new_track> <选区起点> <选区终点> <备用时长> <路径>
-- 回复 JSON：{"type":"insert","req":..,"ok":true,"track":..,"position":..,"length":..,"offset":..}
-- ---------------------------------------------------------------------------

local function json_escape(text)
  text = tostring(text or "")
  text = text:gsub('[%c"\\]', function(c)
    if c == '"' then return '\\"' end
    if c == "\\" then return "\\\\" end
    if c == "\n" then return "\\n" end
    if c == "\r" then return "\\r" end
    if c == "\t" then return "\\t" end
    return string.format("\\u%04x", c:byte())
  end)
  return '"' .. text .. '"'
end

local function insert_file(path, new_track, fallback_len, sel_start, sel_end)
  if not exists(path) then error("文件不在磁盘上，可能是失效路径", 0) end
  local src = reaper.PCM_Source_CreateFromFile(path)
  if not src then error("REAPER 无法打开这个文件", 0) end
  local length = reaper.GetMediaSourceLength(src) or 0
  if length <= 0 then length = (fallback_len and fallback_len > 0) and fallback_len or 1.0 end
  local offset = 0
  if sel_start and sel_end then
    offset = math.max(0, math.min(sel_start, length))
    local stop = math.max(offset, math.min(sel_end, length))
    if stop - offset >= 0.005 then length = stop - offset else offset = 0 end
  end

  local stem = (path:match("([^\\/]+)$") or path):gsub("%.[^%.]*$", ""):sub(1, 64)
  reaper.Undo_BeginBlock()
  reaper.PreventUIRefresh(1)
  local track = (not new_track) and reaper.GetSelectedTrack(0, 0) or nil
  if not track then
    local index = reaper.CountTracks(0)
    reaper.InsertTrackAtIndex(index, true)
    track = reaper.GetTrack(0, index)
    reaper.GetSetMediaTrackInfo_String(track, "P_NAME", stem, true)
  end
  local pos = reaper.GetCursorPosition()
  local item = reaper.AddMediaItemToTrack(track)
  local take = reaper.AddTakeToMediaItem(item)
  reaper.SetMediaItemTake_Source(take, src)
  reaper.SetMediaItemInfo_Value(item, "D_POSITION", pos)
  reaper.SetMediaItemInfo_Value(item, "D_LENGTH", length)
  if offset > 0 then reaper.SetMediaItemTakeInfo_Value(take, "D_STARTOFFS", offset) end
  reaper.GetSetMediaItemTakeInfo_String(take, "P_NAME", stem, true)
  reaper.UpdateItemInProject(item)
  reaper.SelectAllMediaItems(0, false)
  reaper.SetMediaItemSelected(item, true)
  reaper.SetEditCurPos(pos + length, true, false)
  reaper.PreventUIRefresh(-1)
  -- 代码建的 source 不会自己生成峰值文件，缩小时就只显示白条；放大到能直接读文件才看得到波形。
  -- 和拖进来的素材一样，在后台补建缺的峰值（Peaks: Build any missing peaks）
  reaper.Main_OnCommand(40047, 0)
  reaper.UpdateArrange()
  reaper.Undo_EndBlock("音效星云插入", -1)
  local _, name = reaper.GetSetMediaTrackInfo_String(track, "P_NAME", "", false)
  return { track = (name ~= "" and name) or stem, position = pos, length = length, offset = offset }
end

local function handle_message(window, text)
  local kind, req, mode, a, b, dur, path = text:match("^(%w+)\t([^\t]*)\t([^\t]*)\t([^\t]*)\t([^\t]*)\t([^\t]*)\t(.+)$")
  if kind ~= "insert" then return end
  local ok, res = pcall(insert_file, path, mode == "new_track", tonumber(dur), tonumber(a), tonumber(b))
  local reply
  if ok then
    reply = string.format('{"type":"insert","req":%s,"ok":true,"track":%s,"position":%.6f,"length":%.6f,"offset":%.6f}',
      json_escape(req), json_escape(res.track), res.position, res.length, res.offset)
  else
    reply = string.format('{"type":"insert","req":%s,"ok":false,"error":%s}', json_escape(req), json_escape(res))
  end
  reaper.ReaWeb_Send(window, reply)
end

-- 服务随窗口开关：窗口开着时每秒刷新一次心跳文件，服务发现心跳停了 10 秒就自己退出。
-- 关窗口、退出 REAPER、REAPER 崩溃都会停心跳，不需要单独处理。
local heartbeat = (os.getenv("TEMP") or root) .. [[\sfx_nebula_heartbeat.txt]]
local last_beat = 0

local function beat()
  local now = reaper.time_precise()
  if now - last_beat < 1 then return end
  last_beat = now
  local handle = io.open(heartbeat, "wb")
  if handle then
    handle:write(tostring(os.time()))
    handle:close()
  end
end

local function serve_window(window)
  local function poll()
    if not reaper.ReaWeb_IsOpen(window) then
      os.remove(heartbeat)
      return
    end
    beat()
    for _ = 1, 16 do
      local text = reaper.ReaWeb_Receive(window)
      if not text or text == "" then break end
      handle_message(window, text)
    end
    reaper.defer(poll)
  end
  poll()
end

-- 再次运行时结束旧的收消息循环并重新运行（REAPER 7.03+；老版本会弹框问，选“结束”即可）
if reaper.set_action_options then reaper.set_action_options(1 | 2) end

-- 已经开着星云窗口就直接切过去，并接管收消息
if web then
  local old = tonumber(reaper.GetExtState("SFX_Nebula", "window") or "")
  if old and reaper.ReaWeb_IsOpen(old) then
    reaper.ReaWeb_Focus(old)
    serve_window(old)
    return
  end
end

-- 不在 REAPER 主线程里等待任何子进程：timeout = -1 表示启动后立即返回、不收集输出。
-- 服务已经在运行时，serve.py 会自己发现端口被占用，写好就绪文件（或打开浏览器）后退出。
if not web then
  launch("", false)
  return
end

local temp = os.getenv("TEMP") or root
local ready = temp .. [[\sfx_nebula_ready.txt]]
os.remove(ready)
beat() -- 先写一次心跳，服务一起来就能看到
launch(' --no-browser --ready-file "' .. ready .. '" --heartbeat "' .. heartbeat .. '"', true)

local started = reaper.time_precise()
local function wait()
  beat()
  local url = exists(ready) and read_text(ready):match("^%s*(.-)%s*$") or ""
  if url ~= "" then
    os.remove(ready)
    local err = url:match("^error\t(.*)$")
    if err then
      reaper.MB((err:gsub("\\n", "\n")), TITLE, 0)
      return
    end
    local id = reaper.ReaWeb_OpenDev(url)
    if id and id > 0 then
      reaper.SetExtState("SFX_Nebula", "window", tostring(id), false)
      serve_window(id)
    else
      reaper.MB("ReaWebAPI 没能打开窗口：" .. (reaper.ReaWeb_GetLastError() or "") ..
        "\n\n可以先用浏览器打开 " .. url, TITLE, 0)
    end
    return
  end
  if reaper.time_precise() - started > WAIT_SEC then
    reaper.MB("等了 " .. WAIT_SEC .. " 秒，星云服务还没起来。\n请看日志里的报错：\n" .. log_file, TITLE, 0)
    return
  end
  reaper.defer(wait)
end
wait()
