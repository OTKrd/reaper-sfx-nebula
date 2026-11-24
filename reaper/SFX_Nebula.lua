-- 打开音效星云。路径和端口读项目里的 config.json。
-- 装了 ReaWebAPI 扩展时在 REAPER 自己的窗口里打开（可停靠），没装就照旧用浏览器。
-- 脚本可以单独复制到别的机器：找不到项目时会让你选一次 serve.py，之后记住。

local TITLE = "音效星云"
local WAIT_SEC = 60 -- 等服务起来最多等多久
local DEFAULT_ROOT = [[D:\工程\Scripts\reaper-sfx-nebula]]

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
  py = "python"
end

local web = reaper.APIExists("ReaWeb_OpenDev")

-- 已经开着星云窗口就直接切过去
if web then
  local old = tonumber(reaper.GetExtState("SFX_Nebula", "window") or "")
  if old and reaper.ReaWeb_IsOpen(old) then
    reaper.ReaWeb_Focus(old)
    return
  end
end

-- 不在 REAPER 主线程里等待任何子进程：timeout = -1 表示启动后立即返回、不收集输出。
-- 服务已经在运行时，serve.py 会自己发现端口被占用，写好就绪文件（或打开浏览器）后退出。
if not web then
  local cmd = 'cmd /c start "SFX Nebula" /MIN "' .. py .. '" "' .. serve .. '"'
  reaper.ExecProcess(cmd, -1)
  return
end

local temp = os.getenv("TEMP") or root
local ready = temp .. [[\sfx_nebula_ready.txt]]
os.remove(ready)
local cmd = 'cmd /c start "SFX Nebula" /MIN "' .. py .. '" "' .. serve .. '" --no-browser --ready-file "' .. ready .. '"'
reaper.ExecProcess(cmd, -1)

local started = reaper.time_precise()
local function wait()
  local url = exists(ready) and read_text(ready):match("^%s*(.-)%s*$") or ""
  if url ~= "" then
    os.remove(ready)
    local id = reaper.ReaWeb_OpenDev(url)
    if id and id > 0 then
      reaper.SetExtState("SFX_Nebula", "window", tostring(id), false)
    else
      reaper.MB("ReaWebAPI 没能打开窗口：" .. (reaper.ReaWeb_GetLastError() or "") ..
        "\n\n可以先用浏览器打开 " .. url, TITLE, 0)
    end
    return
  end
  if reaper.time_precise() - started > WAIT_SEC then
    reaper.MB("等了 " .. WAIT_SEC .. " 秒，星云服务还没起来。\n请看最小化的 SFX Nebula 命令行窗口里的报错。", TITLE, 0)
    return
  end
  reaper.defer(wait)
end
wait()
