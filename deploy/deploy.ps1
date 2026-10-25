# Deploys the RSVP app to the droplet over SSH. Safe to re-run for updates.
#   .\deploy\deploy.ps1 -Server root@1.2.3.4 [-Deadline 2027-12-01] [-Capacity 1000] [-MaxParty 6] [-InviteOnly on|off] [-PublicUrl https://example.com/rsvp/]
param(
    [Parameter(Mandatory = $true)][string]$Server,
    [ValidatePattern('^\d{4}-\d{2}-\d{2}$')][string]$Deadline,
    [int]$Capacity,
    [int]$MaxParty,
    [ValidateSet('on', 'off')][string]$InviteOnly,
    [ValidatePattern('^https://\S+/$')][string]$PublicUrl
)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$tmp = "/tmp/wedding-rsvp-upload"

Write-Host "== Uploading to $Server"
ssh $Server "rm -rf $tmp && mkdir -p $tmp"
if ($LASTEXITCODE) { throw "Could not SSH to $Server" }
scp "$root\app.py" "$root\index.html" "$root\Seruling_Bagaikan_Sakti_arranged_v3.mp3" "$PSScriptRoot\rsvp.service" "$PSScriptRoot\install.sh" "${Server}:$tmp/"
if ($LASTEXITCODE) { throw "Upload failed" }

$envs = @()
if ($Deadline) { $envs += "RSVP_DEADLINE=$Deadline" }
if ($Capacity) { $envs += "RSVP_CAPACITY=$Capacity" }
if ($MaxParty) { $envs += "RSVP_MAX_PARTY=$MaxParty" }
if ($InviteOnly) { $envs += "RSVP_REQUIRE_INVITE=$(if ($InviteOnly -eq 'on') { 1 } else { 0 })" }
if ($PublicUrl) { $envs += "RSVP_PUBLIC_URL=$PublicUrl" }

Write-Host "== Installing"
# Strip Windows line endings in case the files were edited on this PC.
$cmd = 'sed -i ''s/\r$//'' ' + "$tmp/install.sh $tmp/rsvp.service && $($envs -join ' ') bash $tmp/install.sh"
ssh $Server $cmd
if ($LASTEXITCODE) { throw "Install failed (see output above)" }
