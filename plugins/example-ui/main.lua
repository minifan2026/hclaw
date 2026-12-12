-- 示例插件脚本：验证 Lua 宿主 API 的可用性
-- 运行时机：插件被 enable 时执行一次

hclaw.log("info", "示例插件已加载，版本 " .. hclaw.version)

-- 1. 记忆写入（走 hclaw.memory，命名空间隔离到 lua）
hclaw.memory.write("示例插件在 " .. hclaw.version .. " 版本下运行成功", {
  namespace = "lua",
  importance = 0.3,
  tags = { "插件", "自检" }
})

-- 2. 读一眼工作区（sandbox 内允许）
local ok, files = pcall(function() return hclaw.fs.list(".") end)
if ok then
  hclaw.log("info", "工作区条目数：" .. tostring(#files))
else
  hclaw.log("warn", "工作区读取被拒绝：" .. tostring(files))
end

-- 3. 注册一个可被 /lua 调用的函数
function plugin_status()
  return "example-ui ready"
end
