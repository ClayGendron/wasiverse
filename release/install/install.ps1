<#
.SYNOPSIS
Install the wasiverse command on Windows, without administrator rights.

.DESCRIPTION
Downloads the release's zip for this machine's processor (x64 or Arm64) and the release's
SHA256SUMS, checks the zip's SHA-256 against both that file and the digests written into this
script, and only then unpacks it into a temporary folder and copies wasiverse.exe alone into
place. The licence and notices go beside the bin folder.

    powershell -ExecutionPolicy Bypass -c "irm https://github.com/ClayGendron/wasiverse/releases/download/wasiverse-v<version>/install.ps1 | iex"
    & ([scriptblock]::Create((irm <url>))) -Version <v>

The whole script is one script block, called on its last line inside an `if` block: a download
cut short leaves a block unclosed, which PowerShell refuses to parse, so nothing runs.

.PARAMETER Version
Install release wasiverse-v<Version> (default: this script's own).

.PARAMETER BaseUrl
Download from a mirror laid out as <BaseUrl>/wasiverse-v<version>/<file> (or set
WASIVERSE_INSTALL_BASE_URL): https://, or http:// to 127.0.0.1, localhost or [::1].

.PARAMETER InstallDir
Install into this folder (or set WASIVERSE_INSTALL_DIR). The default is
$env:LOCALAPPDATA\Programs\wasiverse\bin.

.PARAMETER AllowUnverifiedMirror
With BaseUrl, install a version other than this script's own, checked against the mirror's
SHA256SUMS only.

.PARAMETER AddToPath
Add the folder to your user Path, keeping the Path's other entries as they are stored. Without
it, the script says how to add the folder.
#>
param(
    [string]$Version = '',
    [string]$BaseUrl = '',
    [string]$InstallDir = '',
    [switch]$AllowUnverifiedMirror,
    [switch]$AddToPath
)

$WasiverseInstall = {
    param(
        [string]$Version,
        [string]$BaseUrl,
        [string]$InstallDir,
        [bool]$AllowUnverifiedMirror,
        [bool]$AddToPath
    )

    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'

    # The release this script installs and its archives' SHA-256 digests, one `<digest>  <name>`
    # line each, written in when the release is made. A copy where they are empty names no release.
    # release data begins
    $OwnVersion = ''
    $OwnSums = ''
    # release data ends

    $GitHub = 'https://github.com/ClayGendron/wasiverse/releases/download'
    # The largest download each file may be: the archive well above any build of the command,
    # SHA256SUMS a list of names.
    $ArchiveLimit = 536870912
    $SumsLimit = 1048576

    # The command's rule for a download address: https://, or plain http to a loopback host,
    # with or without a port, and never with a user part before an `@`.
    function Test-Mirror([string]$Url) {
        if ($Url.StartsWith('https://', [System.StringComparison]::Ordinal)) {
            return
        }
        if ($Url.StartsWith('http://', [System.StringComparison]::Ordinal)) {
            $authority = $Url.Substring(7).Split('/')[0]
            if (-not $authority.Contains('@')) {
                foreach ($loopback in @('127.0.0.1', 'localhost', '[::1]')) {
                    if ($authority -ceq $loopback -or
                        $authority.StartsWith($loopback + ':', [System.StringComparison]::Ordinal)) {
                        return
                    }
                }
            }
        }
        throw "refusing the mirror '$Url': it must be https://, or http:// to 127.0.0.1, localhost or [::1]."
    }

    # The digest a sums file's lines give $Name, or '' when they have no line for it. Two lines
    # that disagree are refused.
    function Find-Sum([string[]]$Lines, [string]$Name, [string]$Source) {
        $found = ''
        foreach ($raw in $Lines) {
            if ($null -eq $raw) {
                continue
            }
            $line = $raw.TrimStart([char]0xFEFF).TrimEnd("`r")
            $space = $line.IndexOf(' ')
            if ($space -lt 1) {
                continue
            }
            $digest = $line.Substring(0, $space).ToLowerInvariant()
            $rest = $line.Substring($space + 1)
            if ($rest.StartsWith(' ')) {
                $rest = $rest.Substring(1)
            }
            if ($rest.StartsWith('*')) {
                $rest = $rest.Substring(1)
            }
            if ($rest -ceq $Name) {
                if ($digest -cnotmatch '^[0-9a-f]{64}$') {
                    throw "$Source gives '$digest' for $Name, which is not a SHA-256 of 64 hex digits; nothing was installed."
                }
                if ($found -and $found -cne $digest) {
                    throw "$Source gives two different digests for ${Name}: $found and $digest; nothing was installed."
                }
                $found = $digest
            }
        }
        return $found
    }

    function Get-File([string]$Url, [string]$Path, [long]$Limit) {
        try {
            Invoke-WebRequest -Uri $Url -OutFile $Path -UseBasicParsing
        } catch {
            throw "could not download ${Url}: $($_.Exception.Message); nothing was installed."
        }
        if ((Get-Item -LiteralPath $Path).Length -gt $Limit) {
            throw "$Url is larger than $Limit bytes; nothing was installed."
        }
    }

    if ((Get-Variable -Name IsWindows -ErrorAction SilentlyContinue) -and -not $IsWindows) {
        throw 'install.ps1 installs the Windows command; on Linux or macOS use install.sh from the same release.'
    }

    $arch = ''
    try {
        $arch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString()
    } catch {
        $arch = ''
    }
    if (-not $arch) {
        if ($env:PROCESSOR_ARCHITEW6432) {
            $arch = $env:PROCESSOR_ARCHITEW6432
        } else {
            $arch = [string]$env:PROCESSOR_ARCHITECTURE
        }
    }
    switch ($arch) {
        { $_ -in @('X64', 'AMD64') } { $target = 'x86_64-pc-windows-msvc'; break }
        { $_ -in @('Arm64') } { $target = 'aarch64-pc-windows-msvc'; break }
        default {
            throw "wasiverse publishes no Windows archive for the processor '$arch'. It publishes Windows x86-64 and aarch64; on any other platform, build the command from source: cargo install wasiverse"
        }
    }

    if (-not $BaseUrl) {
        $BaseUrl = [string]$env:WASIVERSE_INSTALL_BASE_URL
    }
    if (-not $InstallDir) {
        $InstallDir = [string]$env:WASIVERSE_INSTALL_DIR
    }

    if ($Version.StartsWith('v')) {
        $Version = $Version.Substring(1)
    }
    if (-not $Version) {
        $Version = $OwnVersion
    }
    if (-not $Version) {
        throw 'this copy of install.ps1 names no release; download install.ps1 from a release, or give -Version <v>.'
    }
    if ($Version -cnotmatch '^[0-9A-Za-z][0-9A-Za-z.+-]*$') {
        throw "'$Version' is not a version."
    }
    $own = [bool]$OwnVersion -and ($Version -ceq $OwnVersion)

    if ($BaseUrl) {
        Test-Mirror $BaseUrl
        if (-not $own -and -not $AllowUnverifiedMirror) {
            throw "with a mirror, version $Version can be checked only against the mirror's own SHA256SUMS. Run the install.ps1 of release wasiverse-v$Version, or add -AllowUnverifiedMirror."
        }
        $base = $BaseUrl.TrimEnd('/')
    } else {
        $base = $GitHub
    }
    $mirrorHost = $base.Substring($base.IndexOf('://') + 3).Split('/')[0]

    if ($InstallDir) {
        $dir = $InstallDir
        $notesDir = $InstallDir
    } else {
        if (-not $env:LOCALAPPDATA) {
            throw 'LOCALAPPDATA is empty, so the default folder is unknown; give -InstallDir <folder>.'
        }
        $notesDir = Join-Path $env:LOCALAPPDATA 'Programs\wasiverse'
        $dir = Join-Path $notesDir 'bin'
    }
    $dest = Join-Path $dir 'wasiverse.exe'
    if (Test-Path -LiteralPath $dest -PathType Container) {
        throw "$dest is a folder; nothing was installed."
    }

    # TLS 1.2 at least: Windows PowerShell 5.1 may offer older protocols only.
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

    $archive = "wasiverse-$Version-$target.zip"
    $tag = "wasiverse-v$Version"
    $url = "$base/$tag/$archive"
    $sumsUrl = "$base/$tag/SHA256SUMS"

    $tmp = Join-Path ([System.IO.Path]::GetTempPath()) ('wasiverse-install-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmp | Out-Null
    try {
        Write-Host "target: $target"
        Write-Host "from: $url"
        $zip = Join-Path $tmp $archive
        $sumsFile = Join-Path $tmp 'SHA256SUMS'
        Get-File $url $zip $ArchiveLimit
        Get-File $sumsUrl $sumsFile $SumsLimit

        $actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $zip).Hash.ToLowerInvariant()
        $fromSums = Find-Sum @(Get-Content -LiteralPath $sumsFile) $archive "SHA256SUMS from $mirrorHost"
        if (-not $fromSums) {
            throw "SHA256SUMS from $mirrorHost has no line for $archive, whose SHA-256 is $actual; nothing was installed."
        }
        if ($own) {
            $fromScript = Find-Sum ($OwnSums -split "`n") $archive 'this script'
            if (-not $fromScript) {
                throw "this script carries no digest for $archive, whose SHA-256 is $actual; nothing was installed."
            }
            if ($fromSums -cne $fromScript) {
                throw "SHA256SUMS from $mirrorHost gives $fromSums for $archive, and this script gives $fromScript; nothing was installed."
            }
            $checked = "verified against this script's digests"
        } else {
            $fromScript = $fromSums
            $checked = "checked against SHA256SUMS from $mirrorHost only (not verified by this script's digests)"
        }
        if ($actual -cne $fromScript) {
            throw "$archive has SHA-256 $actual, but the release gives $fromScript; nothing was installed."
        }
        Write-Host "sha256: $actual, $checked"

        $unpacked = Join-Path $tmp 'unpacked'
        Expand-Archive -LiteralPath $zip -DestinationPath $unpacked
        $exe = Join-Path $unpacked 'wasiverse.exe'
        if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
            throw "$archive holds no file named wasiverse.exe; nothing was installed."
        }

        New-Item -ItemType Directory -Force -Path $dir | Out-Null
        # A copy left aside by an earlier install whose old command was still running.
        Get-ChildItem -LiteralPath $dir -Filter '.wasiverse.old.*.exe' -ErrorAction SilentlyContinue |
            Remove-Item -Force -ErrorAction SilentlyContinue
        # The new file is written beside its target and renamed into place. Windows refuses to
        # replace a running program's file but lets it be renamed, so the old one is moved aside
        # first and removed when it is not running.
        $partial = Join-Path $dir ".wasiverse.install.$PID.exe"
        Copy-Item -LiteralPath $exe -Destination $partial -Force
        $old = ''
        try {
            if (Test-Path -LiteralPath $dest) {
                $old = Join-Path $dir ".wasiverse.old.$PID.exe"
                Move-Item -LiteralPath $dest -Destination $old -Force
            }
            Move-Item -LiteralPath $partial -Destination $dest
        } catch {
            Remove-Item -LiteralPath $partial -Force -ErrorAction SilentlyContinue
            if ($old -and -not (Test-Path -LiteralPath $dest)) {
                Move-Item -LiteralPath $old -Destination $dest -ErrorAction SilentlyContinue
            }
            throw "could not move wasiverse.exe into ${dir}: $($_.Exception.Message)"
        }
        if ($old) {
            Remove-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue
        }
        New-Item -ItemType Directory -Force -Path $notesDir | Out-Null
        foreach ($paper in @('LICENSE', 'README.md', 'THIRD-PARTY-NOTICES.md')) {
            $from = Join-Path $unpacked $paper
            if (Test-Path -LiteralPath $from -PathType Leaf) {
                Copy-Item -LiteralPath $from -Destination (Join-Path $notesDir $paper) -Force
            }
        }
        Write-Host "installed: $dest"
    } finally {
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }

    # The user's Path is read from the registry as stored, with its %VARIABLES% unexpanded, and
    # written back as an expandable string, so entries such as %USERPROFILE%\... stay as they
    # are. Setting and clearing a throwaway user variable through .NET then tells running
    # programs (Explorer among them) that the environment changed, with no compiled code. It is
    # cleared with a true null: PowerShell hands `$null` to .NET as an empty string, which
    # PowerShell 7 on .NET 9 stores as an empty variable instead of removing it.
    # The command is installed by now; a refused read or write of the Path is reported as that
    # and the script still succeeds.
    try {
        $envKey = Get-Item -LiteralPath 'HKCU:\Environment'
        $userPath = [string]$envKey.GetValue('Path', '', 'DoNotExpandEnvironmentNames')
        $entries = @($userPath.Split(';') | Where-Object { $_ } |
            ForEach-Object { [Environment]::ExpandEnvironmentVariables($_).TrimEnd('\') })
        if ($entries -notcontains $dir.TrimEnd('\')) {
            if ($AddToPath) {
                if ($userPath) {
                    $newPath = "$dir;$userPath"
                } else {
                    $newPath = $dir
                }
                New-ItemProperty -LiteralPath 'HKCU:\Environment' -Name 'Path' -Value $newPath -PropertyType ExpandString -Force | Out-Null
                [Environment]::SetEnvironmentVariable('WASIVERSE_INSTALL_PATH_CHANGED', '1', 'User')
                [Environment]::SetEnvironmentVariable('WASIVERSE_INSTALL_PATH_CHANGED', [NullString]::Value, 'User')
                $env:Path = "$dir;$env:Path"
                Write-Host "added $dir to your user Path; programs started from now on find wasiverse."
            } else {
                Write-Host "$dir is not on your user Path. Run this script again with -AddToPath, or add the folder in Settings under 'Edit environment variables for your account'."
            }
        }
    } catch {
        Write-Host "wasiverse is installed in $dir; its folder on your user Path was not checked: $($_.Exception.Message)"
    }
}

if ($true) { & $WasiverseInstall -Version $Version -BaseUrl $BaseUrl -InstallDir $InstallDir -AllowUnverifiedMirror $AllowUnverifiedMirror.IsPresent -AddToPath $AddToPath.IsPresent }
