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

function Set-GatewayMode($m) {
  $r = Invoke-RestMethod -Method Post -Uri "$gw/admin/mode" -ContentType "application/json" -Body (@{ mode = $m } | ConvertTo-Json)
  Write-Host "gateway mode -> $($r.mode)" -ForegroundColor Yellow
}
function Set-Notify($d, $f) {
  $r = Invoke-RestMethod -Method Post -Uri "$notif/admin/degrade" -ContentType "application/json" -Body (@{ delay_seconds = $d; failure_rate = $f } | ConvertTo-Json)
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
  Set-GatewayMode "limbo"
  $seat = "H{0:D3}" -f (Get-Random -Minimum 200 -Maximum 300)
  $b = Invoke-RestMethod -Method Post -Uri $booking -ContentType "application/json" `
        -Headers @{ "X-Correlation-Id" = "limbo-demo-$(Get-Random)" } `
        -Body (@{ eventId = 3; seats = @($seat); customerEmail = "priya.limbo@example.com" } | ConvertTo-Json)
  Write-Host "booking $($b.bookingId) seat $seat HELD until $($b.holdExpiresAt); waiting 28 s..." -ForegroundColor Cyan
  Start-Sleep -Seconds 28
  try {
    $p = Invoke-RestMethod -Method Post -Uri "$booking/$($b.bookingId)/pay" -Headers @{ "Idempotency-Key" = "limbo-$(Get-Random)" }
    Write-Host "pay -> $($p.status) (no limbo this time, try again)" -ForegroundColor Green
  } catch {
    Write-Host "pay -> $($_.ErrorDetails.Message)" -ForegroundColor Red
  }
  Set-GatewayMode "ok"
  Write-Host "Look for bookingId $($b.bookingId) in Grafana (dashboard variable 'bookingId')." -ForegroundColor Cyan
}

if ($Traffic) {
  Push-Location $root
  try { uv run --with httpx python scripts/rush_hour_sim.py --mode $Traffic --rps $Rps --duration $Duration }
  finally { Pop-Location }
}
