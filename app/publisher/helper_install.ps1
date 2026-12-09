# Classroom Grader publisher helper (Windows): installs into %USERPROFILE%\.classroom-grader-helper,
# puts a "Classroom Grader helper" shortcut on the Desktop and starts the helper.
#   $env:CG_HELPER_KEY="<your helper key>"; irm __SERVER__/helper/install.ps1 | iex
$Server = "__SERVER__"
$Key = $env:CG_HELPER_KEY
$Dir = Join-Path $env:USERPROFILE ".classroom-grader-helper"

if (-not $Key) { Write-Host "Copy the full command from the Connect Claude page (it starts with your helper key)."; return }
$base = $null; $baseArgs = @()
if (Get-Command py -ErrorAction SilentlyContinue) { $base = "py"; $baseArgs = @("-3") }
elseif (Get-Command python -ErrorAction SilentlyContinue) { $base = "python" }
if ($base) { & $base @baseArgs -c "import sys; sys.exit(sys.version_info < (3, 10))" 2>$null; if ($LASTEXITCODE -ne 0) { $base = $null } }
if (-not $base) { Write-Host "This needs Python 3.10 or newer. Install it from the Microsoft Store (search 'Python 3.12') or python.org, then run this command again."; return }

Write-Host "Setting up the Classroom Grader helper (the first time takes a few minutes)..."
New-Item -ItemType Directory -Force $Dir | Out-Null
$Py = Join-Path $Dir "venv\Scripts\python.exe"
if (-not (Test-Path $Py)) { & $base @baseArgs -m venv (Join-Path $Dir "venv") }
& $Py -m pip install --quiet --upgrade pip playwright
$chrome = @("$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
            "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
            "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe") | Where-Object { Test-Path $_ }
if (-not $chrome) { Write-Host "Google Chrome not found: installing Playwright's Chromium instead."; & $Py -m playwright install chromium }
$Pyz = Join-Path $Dir "helper.pyz"
Invoke-WebRequest "$Server/helper/classroom-grader-helper.pyz" -OutFile $Pyz -UseBasicParsing

# Desktop shortcut: updates the helper, then starts it
$Bat = Join-Path ([Environment]::GetFolderPath("Desktop")) "Classroom Grader helper.bat"
Set-Content -Path $Bat -Encoding ASCII -Value @(
  "@echo off",
  "curl.exe -fsSL `"$Server/helper/classroom-grader-helper.pyz`" -o `"$Pyz.new`" && move /y `"$Pyz.new`" `"$Pyz`" >nul",
  "`"$Py`" `"$Pyz`" run",
  "pause"
)

& $Py $Pyz setup --server $Server --key $Key
if ($LASTEXITCODE -ne 0) { return }
Write-Host "Next time, start it with the 'Classroom Grader helper' shortcut on your Desktop."
& $Py $Pyz run
