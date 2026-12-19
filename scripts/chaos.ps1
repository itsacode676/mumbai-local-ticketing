<#
.SYNOPSIS
  Rehearse the judges' live chaos on the running stack.

.EXAMPLES
  .\scripts\chaos.ps1 -Status                         # show current fault state
  .\scripts\chaos.ps1 -Gateway mystery                # ok | down | slow | flaky | limbo | mystery
  .\scripts\chaos.ps1 -NotifyDelay 3 -NotifyFail 0.5  # slow + drop notifications
  .\scripts\chaos.ps1 -Reset                          # everything back to healthy
  .\scripts\chaos.ps1 -Traffic rush -Rps 3 -Duration 120   # drive commuter traffic (needs uv)
  .\scripts\chaos.ps1 -Limbo                          # force REFUND_REQUIRED cases deterministically
#>
param(
  [ValidateSet("ok", "down", "slow", "flaky", "limbo", "mystery")] [string]$Gateway,
  [double]$NotifyDelay = -1,
  [double]$NotifyFail = -1,
  [switch]$Reset,
  [switch]$Status,
  [switch]$Limbo,
  [ValidateSet("steady", "rush", "chaos")] [string]$Traffic,
  [double]$Rps = 3,
  [int]$Duration = 60
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$gw = "http://localhost:8005"
$notif = "http://localhost:8004"
$booking = "http://localhost:8001/api/v1/bookings"

# Windows PowerShell 5.1 reuses pooled keep-alive connections that uvicorn has already closed,
# which fails randomly with "The underlying connection was closed". Never reuse connections.
$PSDefaultParameterValues['Invoke-RestMethod:DisableKeepAlive'] = $true
$PSDefaultParameterValues['Invoke-RestMethod:UseBasicParsing'] = $true

function Invoke-Admin($uri, $body) {
  # admin calls are idempotent: retry once on a transient connection error
  for ($i = 1; $i -le 2; $i++) {
    try { return Invoke-RestMethod -Method Post -Uri $uri -ContentType "application/json" -Body ($body | ConvertTo-Json) }
    catch { if ($i -eq 2) { throw }; Start-Sleep -Milliseconds 500 }
  }
}
function Set-GatewayMode($m) {
  $r = Invoke-Admin "$gw/admin/mode" @{ mode = $m }
  Write-Host "gateway mode -> $($r.mode)" -ForegroundColor Yellow
}
function Set-Notify($d, $f) {
  $r = Invoke-Admin "$notif/admin/degrade" @{ delay_seconds = $d; failure_rate = $f }
  Write-Host "notification degradation -> delay=$($r.delay_seconds)s failure_rate=$($r.failure_rate)" -ForegroundColor Yellow
}

if ($Reset) { Set-GatewayMode "ok"; Set-Notify 0.5 0.10 }
if ($Gateway) { Set-GatewayMode $Gateway }
if ($NotifyDelay -ge 0 -or $NotifyFail -ge 0) {
  Set-Notify ([math]::Max($NotifyDelay, 0)) ([math]::Max($NotifyFail, 0))
}
if ($Status) {
  $h = Invoke-RestMethod "$gw/health"
  Write-Host "gateway: $($h.status) mode=$($h.mode)"
}

if ($Limbo) {
  # A hold is 30 s; gateway 'limbo' approves after 3.5 s. Pay 28 s into the hold => the seat is
  # released by the expiry job while the money is being taken => REFUND_REQUIRED.
  # book a seat that is really free; rush traffic may grab it first, so retry with another one
  $b = $null; $seatNo = $null
  for ($try = 1; $try -le 8 -and -not $b; $try++) {
    $pick = $null
    foreach ($ev in 3, 2, 1) {
      $free = @(Invoke-RestMethod "http://localhost:8002/api/v1/events/$ev/seats" | Where-Object { $_.status -eq "AVAILABLE" })
      if ($free.Count -gt 0) { $pick = @{ ev = $ev; seat = ($free | Get-Random).seatNo }; break }
    }
    if (-not $pick) { break }
    try {
      $b = Invoke-RestMethod -Method Post -Uri $booking -ContentType "application/json" `
            -Headers @{ "X-Correlation-Id" = "limbo-demo-$(Get-Random)" } `
            -Body (@{ eventId = $pick.ev; seats = @($pick.seat); customerEmail = "priya.limbo@example.com" } | ConvertTo-Json)
      $seatNo = $pick.seat
    } catch { Write-Host "seat $($pick.seat) was just taken, trying another..." -ForegroundColor DarkGray }
  }
  if (-not $b) {
    Write-Host "No free seat could be booked. Reset the data: docker compose down -v; docker compose up -d" -ForegroundColor Red
    return
  }
  Set-GatewayMode "limbo"
  try {   # whatever happens, the gateway goes back to 'ok' at the end
    Write-Host "booking $($b.bookingId) seat $seatNo HELD until $($b.holdExpiresAt); waiting 28 s..." -ForegroundColor Cyan
    Start-Sleep -Seconds 28
    try {
      $p = Invoke-RestMethod -Method Post -Uri "$booking/$($b.bookingId)/pay" -Headers @{ "Idempotency-Key" = "limbo-$(Get-Random)" }
      Write-Host "pay -> $($p.status) (no limbo this time, try again)" -ForegroundColor Green
    } catch {
      Write-Host "pay -> $($_.ErrorDetails.Message)" -ForegroundColor Red
      Write-Host "LIMBO created: commuter charged, no ticket. Dashboard 'INR in limbo NOW' updates within ~20 s." -ForegroundColor Red
    }
  } finally {
    Set-GatewayMode "ok"
  }
  if ($b) { Write-Host "Look for bookingId $($b.bookingId) in Grafana (dashboard variable 'bookingId')." -ForegroundColor Cyan }
}

if ($Traffic) {
  Push-Location $root
  try { uv run --with httpx python scripts/rush_hour_sim.py --mode $Traffic --rps $Rps --duration $Duration }
  finally { Pop-Location }
}
