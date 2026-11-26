# Run on your Windows PC to upload the music bot to the Oracle server and (re)install it.
# Usage:
#   powershell -ExecutionPolicy Bypass -File .\deploy\upload.ps1 -ServerIp 1.2.3.4 -KeyPath C:\Users\you\.ssh\oracle.key
param(
    [Parameter(Mandatory = $true)][string]$ServerIp,
    [Parameter(Mandatory = $true)][string]$KeyPath,
    [string]$User = "ubuntu"
)

$ProjectDir = Split-Path -Parent $PSScriptRoot
$Archive = Join-Path $env:TEMP "music-bot.tar.gz"

# .env (local token) is never uploaded; the server keeps its token in /etc/music-bot.env
$Files = @("music_bot.py", "main.py", "requirements.txt", "deploy")
if (Test-Path (Join-Path $ProjectDir "cookies.txt")) { $Files += "cookies.txt" }

Write-Host "==> Packing project files: $($Files -join ', ')"
tar -czf $Archive -C $ProjectDir @Files
if ($LASTEXITCODE -ne 0) { Write-Error "Packing failed"; exit 1 }

Write-Host "==> Uploading to $User@$ServerIp"
scp -i $KeyPath $Archive "${User}@${ServerIp}:~/music-bot.tar.gz"
if ($LASTEXITCODE -ne 0) { Write-Error "Upload failed"; exit 1 }

Write-Host "==> Installing on the server"
$Remote = "mkdir -p ~/music-bot && tar -xzf ~/music-bot.tar.gz -C ~/music-bot && rm ~/music-bot.tar.gz && " +
          "sed -i 's/\r$//' ~/music-bot/deploy/* && bash ~/music-bot/deploy/setup.sh"
ssh -t -i $KeyPath "${User}@${ServerIp}" $Remote
if ($LASTEXITCODE -ne 0) { Write-Error "Remote setup failed"; exit 1 }

Remove-Item $Archive
Write-Host "==> Done"
