# hclaw EXE 代码签名
#
#   .\scripts\sign.ps1                     # 用本机证书库里的 minifan 证书签 dist\hclaw.exe
#   .\scripts\sign.ps1 -Thumbprint <sha1>  # 指定证书
#   .\scripts\sign.ps1 -Pfx certs\hclaw.pfx -PfxPassword ***   # 从 pfx 导入后签名
#
# 与其他项目（TeacherBox）共用同一张证书，发布者统一为 CN=minifan, O=minifan。
#
# 重要：pfx 含私钥，绝不能提交到公开仓库；本仓库 .gitignore 已屏蔽 certs/*.pfx。
# 本机没有 signtool 时退化为 PowerShell 的 Set-AuthenticodeSignature（同样写 SHA-256 与时间戳）。

param(
    [string]$Exe = "",
    [string]$Thumbprint = "4ED8C0E3E6BB8954C19701AAE6C03E7E0811B8B1",
    [string]$Pfx = "",
    [string]$PfxPassword = "",
    [string]$TimeStamp = "http://timestamp.digicert.com"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if (-not $Exe) { $Exe = Join-Path $root "dist\hclaw.exe" }
if (-not (Test-Path $Exe)) { throw "找不到待签名文件：$Exe（先跑 scripts\build.ps1）" }

if ($Pfx) {
    $secure = ConvertTo-SecureString -String $PfxPassword -Force -AsPlainText
    $cert = Import-PfxCertificate -FilePath (Resolve-Path $Pfx) `
        -CertStoreLocation 'Cert:\CurrentUser\My' -Password $secure
    Write-Host "已从 pfx 导入证书：$($cert.Thumbprint)" -ForegroundColor Cyan
} else {
    $cert = Get-ChildItem Cert:\CurrentUser\My -CodeSigningCert |
        Where-Object { $_.Thumbprint -eq $Thumbprint } | Select-Object -First 1
    if (-not $cert) {
        throw "证书库里没有指纹 $Thumbprint 的证书。先跑 scripts\install-cert.bat，或用 -Pfx 指定私钥文件。"
    }
}

if (-not $cert.HasPrivateKey) { throw "该证书没有私钥，无法签名（.cer 只能装信任，不能签）" }

$signtool = Get-ChildItem "${env:ProgramFiles(x86)}\Windows Kits\10\bin\*\x64\signtool.exe" -ErrorAction SilentlyContinue |
    Sort-Object FullName -Descending | Select-Object -First 1

if ($signtool) {
    & $signtool.FullName sign /sha1 $cert.Thumbprint /fd sha256 /td sha256 /tr $TimeStamp /v $Exe | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "时间戳服务不可用，改为不带时间戳签名" -ForegroundColor Yellow
        & $signtool.FullName sign /sha1 $cert.Thumbprint /fd sha256 $Exe | Out-Null
    }
} else {
    Write-Host "未找到 signtool.exe，使用 PowerShell Authenticode 签名" -ForegroundColor Yellow
    $result = Set-AuthenticodeSignature -FilePath $Exe -Certificate $cert `
        -HashAlgorithm SHA256 -TimeStampServer $TimeStamp
    if ($result.Status -eq "UnknownError") {
        $result = Set-AuthenticodeSignature -FilePath $Exe -Certificate $cert -HashAlgorithm SHA256
    }
}

$check = Get-AuthenticodeSignature $Exe
Write-Host ""
Write-Host ("  文件   {0}" -f (Split-Path $Exe -Leaf))
Write-Host ("  发布者 {0}" -f $check.SignerCertificate.Subject)
Write-Host ("  指纹   {0}" -f $check.SignerCertificate.Thumbprint)
Write-Host ("  状态   {0}" -f $check.Status) -ForegroundColor Green
if ($check.Status -ne "Valid") {
    Write-Host "  注：自签证书需目标机器导入「受信任的根」与「受信任的发布者」后才显示为受信任。" -ForegroundColor Yellow
}
Write-Host ""
Write-Host ("  SHA256 " + (Get-FileHash $Exe -Algorithm SHA256).Hash) -ForegroundColor Cyan
