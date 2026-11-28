# 同时启动 WEB（18612）和 PySide6 桌面窗口。
# 用法：双击 start.bat，或 powershell -File start.ps1
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Port = 18612
$Python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $Python) {
    Write-Host "找不到 python，请先装好 Python 并加入 PATH。"
    exit 1
}

Remove-Item Env:WEB_LOGIN_OPEN -ErrorAction SilentlyContinue
Set-Location $Root

function Test-LocalPort([int]$PortNumber) {
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $iar = $client.BeginConnect("127.0.0.1", $PortNumber, $null, $null)
        $ok = $iar.AsyncWaitHandle.WaitOne(400, $false)
        if (-not $ok) { $client.Close(); return $false }
        $client.EndConnect($iar)
        $client.Close()
        return $true
    } catch {
        return $false
    }
}

function Wait-Health([int]$Seconds) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/healthz" -UseBasicParsing -TimeoutSec 2
            if ($r.StatusCode -eq 200) { return $true }
        } catch {}
        Start-Sleep -Milliseconds 400
    }
    return $false
}

function Find-PythonCmd([string]$Needle) {
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -like $Needle }
}

Write-Host "WEB  http://127.0.0.1:$Port/"
if (Test-LocalPort $Port) {
    Write-Host "WEB 已经在跑，跳过启动。"
} else {
    Write-Host "启动 WEB ..."
    Start-Process -FilePath $Python -ArgumentList @(
        "-m", "uvicorn", "app:app", "--host", "0.0.0.0", "--port", "$Port"
    ) -WorkingDirectory $Root -WindowStyle Normal
    if (-not (Wait-Health 25)) {
        Write-Host "WEB 没有起来，请看新开的那个命令窗口。"
        exit 1
    }
    Write-Host "WEB 已启动。"
}

$desk = Find-PythonCmd "*desk.py*"
if ($desk) {
    Write-Host "PySide6 窗口已经在跑。"
} else {
    Write-Host "启动 PySide6 ..."
    Start-Process -FilePath $Python -ArgumentList @("desk.py") -WorkingDirectory $Root
    Write-Host "PySide6 已启动。不要关这个窗口。"
}

Write-Host "管理页：http://127.0.0.1:$Port/"
