<# : batch portion
@echo off
rem Kick Drops Miner login helper for Windows. No install needed.
rem Double-click this file. It opens a private Chrome/Edge window, you log in to Kick,
rem and it sends the login to your miner. Your normal browser is never touched, so
rem nothing gets logged out.
setlocal
set "KL_SELF=%~f0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "& ([ScriptBlock]::Create([IO.File]::ReadAllText($env:KL_SELF)))"
set "KL_RC=%ERRORLEVEL%"
echo.
pause
exit /b %KL_RC%
#>

$ErrorActionPreference = 'Stop'
$DefaultUrl = '__DASHBOARD_URL__'
if ($DefaultUrl -like '__*') { $DefaultUrl = '' }
$TimeoutMinutes = 10

try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch { }

function Fail([string]$Message) {
    Write-Host ''
    Write-Host "  $Message" -ForegroundColor Red
    exit 1
}

Write-Host ''
Write-Host '  Kick Drops Miner - login helper' -ForegroundColor Green
Write-Host '  -------------------------------'

# 1. Where is the miner, and what is the one-time code?
$prompt = '  Dashboard address (for example http://192.168.1.50:8080)'
if ($DefaultUrl) { $prompt += " [$DefaultUrl]" }
$url = (Read-Host $prompt).Trim()
if (-not $url) { $url = $DefaultUrl }
if (-not $url) { Fail 'No dashboard address given.' }
if ($url -notmatch '^https?://') { $url = "http://$url" }
$url = $url.TrimEnd('/')
if ($url -notmatch '^https?://[A-Za-z0-9.\-\[\]:]+$') { Fail 'That does not look like a dashboard address.' }

$code = (Read-Host '  Login code shown on the dashboard (like ABCD-2345)').Trim().ToUpper()
if ($code -notmatch '^[A-Z0-9]{4}-[A-Z0-9]{4}$') { Fail 'The code should look like ABCD-2345.' }

try {
    Invoke-WebRequest -UseBasicParsing -Uri "$url/healthz" -TimeoutSec 10 | Out-Null
} catch {
    Fail "Cannot reach the miner at $url. Check the address and that this PC is on the same network."
}

# 2. Find Chrome or Edge.
$browser = $env:KICK_BROWSER
if (-not $browser) {
    $roots = @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:LOCALAPPDATA) | Where-Object { $_ }
    $rel = @('Google\Chrome\Application\chrome.exe', 'Microsoft\Edge\Application\msedge.exe', 'Chromium\Application\chrome.exe')
    foreach ($r in $rel) {
        foreach ($root in $roots) {
            $p = Join-Path $root $r
            if (Test-Path -LiteralPath $p) { $browser = $p; break }
        }
        if ($browser) { break }
    }
}
if (-not $browser -or -not (Test-Path -LiteralPath $browser)) { Fail 'Chrome or Edge was not found on this PC.' }

# 3. Start it with a throwaway profile and a private debugging port on this PC only.
$listener = New-Object Net.Sockets.TcpListener([Net.IPAddress]::Loopback, 0)
$listener.Start()
$port = $listener.LocalEndpoint.Port
$listener.Stop()

$profile = Join-Path ([IO.Path]::GetTempPath()) ('kick-login-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $profile | Out-Null

$argList = @(
    "--user-data-dir=`"$profile`"",
    "--remote-debugging-port=$port",
    '--remote-debugging-address=127.0.0.1',
    '--no-first-run',
    '--no-default-browser-check',
    '--password-store=basic',
    'https://kick.com/'
)
if ($env:KICK_BROWSER_ARGS) { $argList = @($env:KICK_BROWSER_ARGS -split ' ') + $argList }

$ws = $null
$proc = $null
$delivered = $false
$sentToken = ''
$msgId = 0

function Receive-Text($socket, [int]$Seconds) {
    $cts = New-Object Threading.CancellationTokenSource
    $cts.CancelAfter($Seconds * 1000)
    $buffer = New-Object 'byte[]' 65536
    $stream = New-Object IO.MemoryStream
    do {
        $segment = New-Object 'ArraySegment[byte]' -ArgumentList @(, $buffer)
        $result = $socket.ReceiveAsync($segment, $cts.Token).GetAwaiter().GetResult()
        if ($result.MessageType -eq [Net.WebSockets.WebSocketMessageType]::Close) { throw 'browser closed' }
        $stream.Write($buffer, 0, $result.Count)
    } while (-not $result.EndOfMessage)
    return [Text.Encoding]::UTF8.GetString($stream.ToArray())
}

function Send-Command($socket, [string]$Method) {
    $script:msgId++
    $id = $script:msgId
    $json = (@{ id = $id; method = $Method } | ConvertTo-Json -Compress)
    $bytes = [Text.Encoding]::UTF8.GetBytes($json)
    $segment = New-Object 'ArraySegment[byte]' -ArgumentList @(, $bytes)
    $socket.SendAsync($segment, [Net.WebSockets.WebSocketMessageType]::Text, $true, [Threading.CancellationToken]::None).GetAwaiter().GetResult()
    return $id
}

function Invoke-Cdp($socket, [string]$Method) {
    $id = Send-Command $socket $Method
    while ($true) {
        $reply = (Receive-Text $socket 15) | ConvertFrom-Json
        if ($reply.id -eq $id) { return $reply }
    }
}

try {
    $proc = Start-Process -FilePath $browser -ArgumentList $argList -PassThru
    Write-Host ''
    Write-Host '  A browser window opened. Log in to Kick there.' -ForegroundColor Cyan
    Write-Host '  This window finishes by itself once you are logged in.'

    # Wait for the debugging endpoint.
    $wsUrl = $null
    for ($i = 0; $i -lt 60 -and -not $wsUrl; $i++) {
        Start-Sleep -Milliseconds 500
        try {
            $info = Invoke-RestMethod -UseBasicParsing -Uri "http://127.0.0.1:$port/json/version" -TimeoutSec 3
            $wsUrl = $info.webSocketDebuggerUrl
        } catch { }
    }
    if (-not $wsUrl) { Fail 'Could not talk to the browser. Close it and try again.' }

    $ws = New-Object Net.WebSockets.ClientWebSocket
    $ws.ConnectAsync([Uri]$wsUrl, [Threading.CancellationToken]::None).GetAwaiter().GetResult()

    $deadline = (Get-Date).AddMinutes($TimeoutMinutes)
    while ((Get-Date) -lt $deadline -and -not $delivered) {
        Start-Sleep -Seconds 2
        try {
            $reply = Invoke-Cdp $ws 'Storage.getCookies'
        } catch {
            Fail 'The browser window was closed before the login finished. Run the helper again.'
        }
        $cookie = $reply.result.cookies | Where-Object { $_.name -eq 'session_token' -and $_.domain -like '*kick.com' } | Select-Object -First 1
        if (-not $cookie -or $cookie.value -eq $sentToken) { continue }
        $sentToken = $cookie.value

        $body = @{ code = $code; cookies = "session_token=$($cookie.value)" } | ConvertTo-Json -Compress
        try {
            $resp = Invoke-WebRequest -UseBasicParsing -Uri "$url/api/helper/session" -Method Post `
                -ContentType 'application/json' -Headers @{ 'X-TDM-Request' = '1' } `
                -Body ([Text.Encoding]::UTF8.GetBytes($body)) -TimeoutSec 30
            $delivered = $true
            $name = ''
            try { $name = ($resp.Content | ConvertFrom-Json).username } catch { }
            Write-Host ''
            if ($name) { Write-Host "  Logged in as $name. The miner has your login." -ForegroundColor Green }
            else { Write-Host '  Done. The miner has your login.' -ForegroundColor Green }
        } catch {
            $status = 0
            try { $status = [int]$_.Exception.Response.StatusCode } catch { }
            if ($status -eq 403) { Fail 'The miner rejected the code. It may have expired. Click Get login code again on the dashboard.' }
            if ($status -eq 400) { continue }  # Kick does not accept this token yet; keep waiting
            Fail "The miner could not take the login (HTTP $status). Try again."
        }
    }
    if (-not $delivered) { Fail "Timed out after $TimeoutMinutes minutes." }

    # Close the browser normally. This is the temporary profile only; nothing is logged out.
    try { Invoke-Cdp $ws 'Browser.close' | Out-Null } catch { }
}
finally {
    if ($ws) { try { $ws.Dispose() } catch { } }
    if ($proc -and -not $proc.HasExited) { try { $proc.WaitForExit(5000) | Out-Null } catch { } }
    if ($proc -and -not $proc.HasExited) { try { Stop-Process -Id $proc.Id -Force } catch { } }
    for ($i = 0; $i -lt 10; $i++) {
        try { Remove-Item -LiteralPath $profile -Recurse -Force -ErrorAction Stop; break } catch { Start-Sleep -Milliseconds 500 }
    }
}
exit 0
