-- 打开音效星云。项目位置写在这里，其余路径和端口读项目里的 config.json。

local root = [[D:\工程\Scripts\reaper-sfx-nebula]]

local function exists(path)
  local handle = io.open(path, "rb")
  if handle then
    handle:close()
    return true
  end
  return false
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
  reaper.MB("找不到服务脚本：\n" .. serve, "音效星云", 0)
  return
end

if py == "" or not exists(py) then
  py = "python"
end

-- 不在 REAPER 主线程里等待任何子进程：timeout = -1 表示启动后立即返回、不收集输出。
-- 服务已经在运行时，serve.py 会自己发现端口被占用，打开浏览器后退出。
local cmd = 'cmd /c start "SFX Nebula" /MIN "' .. py .. '" "' .. serve .. '"'
reaper.ExecProcess(cmd, -1)
