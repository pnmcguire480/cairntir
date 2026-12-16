$ErrorActionPreference='Stop'
$folder = $env:CAIRNTIR_FLYPOSTER_HOME
if (-not $folder -or -not [IO.Path]::IsPathRooted($folder)) {throw 'Set CAIRNTIR_FLYPOSTER_HOME to the Flyposter installation folder.'}
. (Join-Path $folder 'lib.ps1')
$config = Get-PostingConfig
if ($config.debugPort -ne 9333) {throw 'Unexpected Flyposter profile.'}
$profileFolder = Get-ProfileDir $config
$browser = Get-PostingBrowser $profileFolder
if (-not $browser) {
    if (Test-PortInUse 9333) {throw 'Flyposter connector unavailable.'}
    $launcher = Join-Path $folder 'launch.ps1'
    Start-Process -FilePath (Join-Path $PSHOME 'powershell.exe') -ArgumentList @('-NoProfile','-File',('"'+$launcher+'"'),'-Agents') -WorkingDirectory $folder -WindowStyle Hidden
}
$end = [datetime]::UtcNow.AddSeconds(18)
do {
    $browser = Get-PostingBrowser $profileFolder
    if ($browser -and ($browser.CommandLine -notmatch '--remote-debugging-port=9333(?:\s|$|")')) {
        throw 'Open Flyposter in Agents mode.'
    }
    if ($browser -and (Test-PortInUse 9333)) {
        $listener = @(Get-NetTCPConnection -LocalPort 9333 -State Listen)
        if ($listener.Count -ne 1 -or $listener[0].LocalAddress -ne '127.0.0.1' -or
            $listener[0].OwningProcess -ne $browser.ProcessId) {throw 'Incorrect Flyposter listener.'}
        Write-Output "ready"
        exit 0
    }
    Start-Sleep -Milliseconds 500
} while ([datetime]::UtcNow -lt $end)
throw 'Flyposter did not start.'
