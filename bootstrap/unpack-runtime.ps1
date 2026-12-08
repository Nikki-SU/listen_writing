# Extract a .tar.gz runtime archive using only Windows PowerShell (no tar.exe).
# Older Windows 10 / Windows 8.1 machines may not ship bsdtar; the guided install
# must still work on them. PowerShell 5.1+ (present on every supported Windows)
# has GZipStream in the .NET Framework, so we parse the tar header ourselves.
param(
  [Parameter(Mandatory = $true)][string] $Archive,
  [Parameter(Mandatory = $true)][string] $TargetDir,
  [int] $StripComponents = 0
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.IO.Compression

if (-not (Test-Path -LiteralPath $Archive)) { throw "Archive not found: $Archive" }
New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null
$dest = (Resolve-Path -LiteralPath $TargetDir).Path

$stream = [System.IO.File]::OpenRead((Resolve-Path -LiteralPath $Archive).Path)
$gzip = New-Object System.IO.Compression.GZipStream($stream, [System.IO.Compression.CompressionMode]::Decompress)

function Read-Block([long] $count) {
  $buf = New-Object byte[] $count
  $read = 0
  while ($read -lt $count) {
    $n = $gzip.Read($buf, $read, [int] ([Math]::Min($count - $read, 65536)))
    if ($n -le 0) { break }
    $read += $n
  }
  if ($read -lt $count) { return $null }
  return ,$buf
}

function Field([byte[]] $block, [int] $start, [int] $len) {
  return ([System.Text.Encoding]::ASCII.GetString($block, $start, $len)).Trim("`0", ' ').Trim()
}

$script:overriddenPath = $null
$count = 0
$links = @()
while ($true) {
  $header = Read-Block 512
  if ($null -eq $header) { break }

  $name = Field $header 0 100
  $prefix = Field $header 345 155
  if ($prefix) { $name = $prefix + '/' + $name }
  $sizeText = Field $header 124 12
  if (-not $sizeText) { break }
  # tar stores sizes as OCTAL ASCII (e.g. "00000000011" = 9 bytes). Parsing it
  # as decimal would silently append garbage bytes to every extracted file.
  $size = [Convert]::ToInt64($sizeText, 8)
  $kind = [char] $header[156]

  if ($kind -eq 'x' -or $kind -eq 'g') {
    # PAX extended header: "LEN path=VALUE\n" overrides the next entry's name.
    $data = Read-Block $size
    if ($null -eq $data) { break }
    $text = [System.Text.Encoding]::UTF8.GetString($data)
    foreach ($line in ($text -split "`n")) {
      if ($line -match '^\d+ path=(.*)$') { $script:overriddenPath = $Matches[1] }
    }
    $pad = (512 - ($size % 512)) % 512
    if ($pad -gt 0) { [void] (Read-Block $pad) }
    continue
  }

  if ($script:overriddenPath) { $name = $script:overriddenPath; $script:overriddenPath = $null }
  if (-not $name) { break }

  $parts = $name.TrimStart('./').Split('/')
  if ($StripComponents -gt 0) {
    if ($parts.Count -le $StripComponents) {
      $pad = (512 - ($size % 512)) % 512
      if ($pad -gt 0) { [void] (Read-Block $pad) }
      continue
    }
    $parts = $parts[$StripComponents..($parts.Count - 1)]
  }
  $safe = [string]::Join('/', $parts)
  $target = [System.IO.Path]::GetFullPath([System.IO.Path]::Combine($dest, $safe))
  if (-not $target.StartsWith($dest, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Archive entry outside target directory: $name"
  }

  if ($kind -eq '5') {
    New-Item -ItemType Directory -Force -Path $target | Out-Null
  } elseif ($kind -eq '1') {
    # Hard link target is stored in the header's linkname field. It uses the
    # same archive-root-relative path, so apply -StripComponents to it too.
    $linkParts = (Field $header 157 100).TrimStart('./').Split('/')
    if ($StripComponents -gt 0 -and $linkParts.Count -gt $StripComponents) {
      $linkParts = $linkParts[$StripComponents..($linkParts.Count - 1)]
    }
    $links += @([System.Tuple]::Create($target, ([string]::Join('/', $linkParts))))
  } elseif ($kind -eq '0' -or $kind -eq '7' -or $kind -eq [char] 0) {
    $parent = [System.IO.Path]::GetDirectoryName($target)
    if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
    $out = [System.IO.File]::Create($target)
    try {
      $remaining = $size
      while ($remaining -gt 0) {
        $chunk = [int] [Math]::Min($remaining, 65536)
        $data = Read-Block $chunk
        if ($null -eq $data) { throw "Unexpected end of archive in $name" }
        $out.Write($data, 0, $chunk)
        $remaining -= $chunk
      }
    } finally { $out.Dispose() }
    $count++
  }

  $pad = (512 - ($size % 512)) % 512
  if ($pad -gt 0) { [void] (Read-Block $pad) }
}

foreach ($link in $links) {
  $linkTarget = [System.IO.Path]::GetFullPath([System.IO.Path]::Combine($dest, $link.Item2.TrimStart('./')))
  if (Test-Path -LiteralPath $linkTarget) {
    Copy-Item -LiteralPath $linkTarget -Destination $link.Item1 -Force
  }
}

$gzip.Dispose()
$stream.Dispose()
Write-Host "Extracted $count files to $dest"
