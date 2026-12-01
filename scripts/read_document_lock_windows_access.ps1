[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$RepositoryRoot,
    [Parameter(Mandatory)][string]$TargetJson
)

# Read matching Windows deny rules for the exact targets supplied by preflight.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if (-not $IsWindows) { throw 'WINDOWS_ACCESS_OBSERVATION_UNAVAILABLE' }
$root = (Resolve-Path -LiteralPath $RepositoryRoot).ProviderPath
$prefix = $root + [IO.Path]::DirectorySeparatorChar
$targets = ConvertFrom-Json -InputObject $TargetJson -NoEnumerate
if ($targets -isnot [array] -or $targets.Count -eq 0) { throw 'INVALID_TARGETS' }
$operator = [Security.Principal.WindowsIdentity]::GetCurrent()
try {
    $sids = @($operator.User.Value) + @($operator.Groups.Value)
    $writeRights = [Security.AccessControl.FileSystemRights]::Write
    $observations = @(foreach ($relative in $targets) {
        if ($relative -isnot [string] -or $relative -match '[:\\]' -or
            [IO.Path]::IsPathRooted($relative) -or $relative.Split('/') -contains '..') {
            throw 'INVALID_TARGET_PATH'
        }
        $path = [IO.Path]::GetFullPath((Join-Path $root $relative))
        if (-not $path.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'TARGET_OUTSIDE_REPOSITORY'
        }
        $file = Get-Item -LiteralPath $path -Force
        if ($file -isnot [IO.FileInfo]) { throw 'TARGET_IS_NOT_A_FILE' }
        for ($item = $file; $item -and $item.FullName -ne $root; $item = if ($item -is [IO.DirectoryInfo]) { $item.Parent } else { $item.Directory }) {
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw 'TARGET_PATH_REDIRECTED'
            }
        }
        $rules = (Get-Acl -LiteralPath $path).GetAccessRules(
            $true, $true, [Security.Principal.SecurityIdentifier]
        )
        $denials = @($rules | Where-Object {
            $_.AccessControlType -eq [Security.AccessControl.AccessControlType]::Deny -and
            -not ($_.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly) -and
            ($_.FileSystemRights -band $writeRights) -and
            $sids -contains $_.IdentityReference.Value
        })
        [ordered]@{
            path = $relative
            read_only = $file.IsReadOnly
            matching_write_denial = $denials.Count -gt 0
        }
    })
    ConvertTo-Json -InputObject $observations -Depth 4 -Compress
} finally {
    $operator.Dispose()
}
