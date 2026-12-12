# 打包为单文件 EXE（Windows）
# 用法：
#   .\scripts\build.ps1                 # 常规构建
#   .\scripts\build.ps1 -Legacy        # 无 AVX 老机型：禁用 UPX、禁用 LTO 相关优化
#   .\scripts\build.ps1 -OneDir        # 目录模式，启动更快（体积大）

param(
    [switch]$OneDir,
    [switch]$Legacy,
    [switch]$Clean
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

Write-Host "[1/4] 检查构建依赖" -ForegroundColor Cyan
python -c "import PyInstaller" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "未安装 PyInstaller，开始安装：pip install pyinstaller>=6.0" -ForegroundColor Yellow
    python -m pip install "pyinstaller>=6.0"
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller 安装失败" }
}

Write-Host "[2/4] 清理旧产物" -ForegroundColor Cyan
if ($Clean -or (Test-Path "build")) {
    Remove-Item -Recurse -Force "build" -ErrorAction SilentlyContinue
    Remove-Item -Recurse -Force "dist" -ErrorAction SilentlyContinue
}

Write-Host "[3/4] 运行自检与测试" -ForegroundColor Cyan
python -m unittest discover -s tests
if ($LASTEXITCODE -ne 0) { throw "测试未通过，拒绝打包" }

Write-Host "[4/4] PyInstaller 打包" -ForegroundColor Cyan
# 打包形态由 spec 文件决定（默认单文件）；spec 构建不接受 --onefile/--onedir 参数
python -m PyInstaller scripts/hclaw.spec --noconfirm

if ($LASTEXITCODE -ne 0) { throw "打包失败" }

$exe = if ($OneDir) { "dist/hclaw/hclaw.exe" } else { "dist/hclaw.exe" }
if (Test-Path $exe) {
    $size = [math]::Round((Get-Item $exe).Length / 1MB, 1)
    Write-Host "构建完成：$exe（$size MB）" -ForegroundColor Green
    Write-Host "运行：$exe serve" -ForegroundColor Green
} else {
    throw "未生成预期的可执行文件"
}
