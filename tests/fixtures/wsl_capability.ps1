param([Parameter(Mandatory=$true)][string]$Output)
$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true') { throw 'Run this observation only on the disposable hosted Windows runner.' }
$result = @{schema=1; readOnly=$true; wslAcceptance=$false; observations=@{}; errors=@()}
function Observe-Command([string]$File, [string[]]$Arguments) {
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $File
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    foreach ($argument in $Arguments) { $info.ArgumentList.Add($argument) }
    $process = [Diagnostics.Process]::Start($info)
    $stdout = $process.StandardOutput.ReadToEndAsync()
    $stderr = $process.StandardError.ReadToEndAsync()
    if (-not $process.WaitForExit(15000)) {
        # This is only the observation client; no distro/service is stopped.
        $process.Kill()
        return @{status='observation-timeout'; arguments=$Arguments}
    }
    $text = ($stdout.Result + $stderr.Result).Replace([string][char]0, '')
    if ($text.Length -gt 32768) { $text = $text.Substring(0,32768) }
    return @{status='observed'; arguments=$Arguments; exitCode=$process.ExitCode; output=$text}
}
$command = Get-Command wsl.exe -ErrorAction SilentlyContinue
if ($command) {
    foreach ($name in @('version','status','list')) {
        try {
            $arguments = if ($name -eq 'list') { @('--list','--verbose') } else { @('--' + $name) }
            $result.observations[$name] = Observe-Command $command.Source $arguments
        } catch { $result.errors += "${name}: $($_.Exception.Message)" }
    }
} else { $result.observations.command = 'wsl.exe absent' }
foreach ($name in @('VirtualMachinePlatform','Microsoft-Windows-Subsystem-Linux')) {
    try {
        $feature = Get-WindowsOptionalFeature -Online -FeatureName $name
        $result.observations[$name] = [string]$feature.State
    } catch { $result.errors += "${name}: $($_.Exception.Message)" }
}
try {
    $result.observations.processor = @(Get-CimInstance Win32_Processor | ForEach-Object {
        @{virtualizationFirmwareEnabled=$_.VirtualizationFirmwareEnabled;
          secondLevelAddressTranslationExtensions=$_.SecondLevelAddressTranslationExtensions;
          vmMonitorModeExtensions=$_.VMMonitorModeExtensions}
    })
    $result.observations.hypervisorPresent = [bool](Get-CimInstance Win32_ComputerSystem).HypervisorPresent
} catch { $result.errors += $_.Exception.Message }
$result.limits = @('Read-only capability inventory does not prove WSL2 can boot or networking works.',
                  'No optional feature, distro, user configuration, network or service was changed.')
$path = [IO.Path]::GetFullPath($Output)
[IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($path)) | Out-Null
$result | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $path -Encoding utf8
