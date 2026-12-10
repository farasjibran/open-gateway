{% autoescape off %}#Requires -Version 5.1
<#
  open-gateway installer for Claude Code on Windows.

    $env:OPEN_GATEWAY_TOKEN = "gw_xxx"
    irm {{ base_url }}/install.ps1 | iex

  When saved as a file, the same thing with flags:

    .\install.ps1 -Token gw_xxx -Model claude-haiku-4-5

  It verifies the token against the gateway, installs Claude Code when it is missing, and
  writes a gateway profile plus a claude-gw.cmd wrapper that loads it with --settings.
  ~\.claude\settings.json is never rewritten: a plain `claude` keeps pointing wherever it
  already pointed.
#>
[CmdletBinding()]
param(
    [string]$Token = $env:OPEN_GATEWAY_TOKEN,
    [string]$GatewayUrl = $(if ($env:OPEN_GATEWAY_URL) { $env:OPEN_GATEWAY_URL } else { '{{ base_url }}' }),
    [string]$Model = '',
    [switch]$NoInstall,
    [switch]$NoConfigure,
    [switch]$Print
)

$ErrorActionPreference = 'Stop'
$Version = '{{ version }}'
$BaseUrl = $GatewayUrl.TrimEnd('/')
$WrapperDir = Join-Path $HOME '.local\bin'
$Wrapper = Join-Path $WrapperDir 'claude-gw.cmd'
$Profile = Join-Path $HOME '.config\open-gateway\claude-code.json'
$Catalog = @()

if (-not $Token) {
    throw 'no token. Pass -Token gw_xxx, or set $env:OPEN_GATEWAY_TOKEN first.'
}

Write-Host "open-gateway $Version -> $BaseUrl"

# Prove the token before writing anything, so a typo fails here instead of inside Claude Code.
# The same call decides the model aliases below.
try {
    # ?provider=anthropic: the listing is scoped by caller headers, and Claude Code is an
    # Anthropic shaped client. Without it the answer is the ChatGPT catalog.
    $listing = Invoke-RestMethod -Uri "$BaseUrl/api/v1/models?provider=anthropic" -Method Get -Headers @{ Authorization = "Bearer $Token" }
    $Catalog = @($listing.data)
    Write-Host "token accepted, $($Catalog.Count) models offered"
}
catch {
    $status = $null
    if ($_.Exception.Response) { $status = [int]$_.Exception.Response.StatusCode }
    if ($status -eq 401 -or $status -eq 403) {
        throw 'the gateway rejected this token. Check the key, or ask your operator for a new one.'
    }
    Write-Warning "could not read the model list ($status): $($_.Exception.Message)"
}

$claude = Get-Command claude -ErrorAction SilentlyContinue
if ($claude) {
    Write-Host "Claude Code found at $($claude.Source)"
}
elseif ($NoInstall) {
    throw 'Claude Code is not on PATH and -NoInstall was given'
}
elseif (-not (Get-Command npm -ErrorAction SilentlyContinue)) {
    throw 'Claude Code is not installed and npm is missing. Install Node.js 18 or newer first.'
}
else {
    Write-Host 'installing Claude Code ...'
    npm install -g '@anthropic-ai/claude-code'
}

# The account's own plan decides which ids exist, so the aliases come from the catalog.
function Get-ModelLike([string]$Pattern) {
    $match = $Catalog | Where-Object { $_.id -match $Pattern } | Select-Object -First 1
    if ($match) { return [string]$match.id }
    return ''
}

$sonnetModel = Get-ModelLike 'sonnet'
$opusModel = Get-ModelLike 'opus'
$haikuModel = Get-ModelLike 'haiku'
$fableModel = Get-ModelLike 'fable'

if ($Print) {
    Write-Host "would write $Wrapper"
    if (-not $NoConfigure) { Write-Host "would write $Profile" }
    Write-Host 'nothing was written (-Print)'
    exit 0
}

if (-not (Test-Path $WrapperDir)) {
    New-Item -ItemType Directory -Path $WrapperDir -Force | Out-Null
}

$lines = @(
    '@echo off',
    'rem Written by the open-gateway installer. Delete this file (and the profile) to go',
    'rem back to plain Claude Code. Plain `claude` was never touched.',
    "set ANTHROPIC_BASE_URL=$BaseUrl",
    "set ANTHROPIC_AUTH_TOKEN=$Token"
)
if ($Model) { $lines += "set ANTHROPIC_MODEL=$Model" }
if ($sonnetModel) { $lines += "set ANTHROPIC_DEFAULT_SONNET_MODEL=$sonnetModel" }
if ($opusModel) { $lines += "set ANTHROPIC_DEFAULT_OPUS_MODEL=$opusModel" }
if ($haikuModel) { $lines += "set ANTHROPIC_DEFAULT_HAIKU_MODEL=$haikuModel" }
if ($fableModel) { $lines += "set ANTHROPIC_DEFAULT_FABLE_MODEL=$fableModel" }
# --settings wins over the machine's own ~\.claude\settings.json, which would otherwise
# keep its endpoint. Without it, the profile below is simply ignored.
if (-not $NoConfigure) {
    $lines += "if exist `"$Profile`" (claude --settings `"$Profile`" %*) else (claude %*)"
}
else {
    $lines += 'claude %*'
}
Set-Content -Path $Wrapper -Value $lines -Encoding ascii
Write-Host "wrapper ready: $Wrapper"

if (-not $NoConfigure) {
    if (-not (Test-Path (Split-Path -Parent $Profile))) {
        New-Item -ItemType Directory -Path (Split-Path -Parent $Profile) -Force | Out-Null
    }
    $envMap = [ordered]@{
        ANTHROPIC_BASE_URL = $BaseUrl
        ANTHROPIC_AUTH_TOKEN = $Token
    }
    if ($Model) { $envMap['ANTHROPIC_MODEL'] = $Model }
    if ($sonnetModel) { $envMap['ANTHROPIC_DEFAULT_SONNET_MODEL'] = $sonnetModel }
    if ($opusModel) { $envMap['ANTHROPIC_DEFAULT_OPUS_MODEL'] = $opusModel }
    if ($haikuModel) { $envMap['ANTHROPIC_DEFAULT_HAIKU_MODEL'] = $haikuModel }
    if ($fableModel) { $envMap['ANTHROPIC_DEFAULT_FABLE_MODEL'] = $fableModel }
    @{ env = $envMap } | ConvertTo-Json -Depth 6 | Set-Content -Path $Profile -Encoding utf8
    Write-Host "wrote $Profile"
}
else {
    Write-Host "only the wrapper was written (-NoConfigure)"
}

$userPath = [Environment]::GetEnvironmentVariable('PATH', 'User')
if ($userPath -notlike "*$WrapperDir*") {
    [Environment]::SetEnvironmentVariable('PATH', "$WrapperDir;$userPath", 'User')
    Write-Host "added $WrapperDir to your user PATH (open a new terminal to use claude-gw)"
}

Write-Host ''
Write-Host "installed open-gateway $Version"
Write-Host "  gateway  $BaseUrl"
Write-Host '  start    claude-gw    (gateway profile, plain claude untouched)'
Write-Host "  undo     remove $Wrapper and $Profile"
{% endautoescape %}
