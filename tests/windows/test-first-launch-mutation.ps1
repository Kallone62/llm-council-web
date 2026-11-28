# Rebuild actual GUI EXEs for isolated production mutations, never modify real ZIP.
param([Parameter(Mandatory = $true)][string]$PackageZip)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$zip = (Resolve-Path -LiteralPath $PackageZip).Path
$python = Join-Path $root '.venv/Scripts/python.exe'
$test = Join-Path $PSScriptRoot 'test-first-launch.py'
$source = Join-Path $root 'desktop_launcher.py'
$original = [IO.File]::ReadAllText($source)
$sourceHash = (Get-FileHash -LiteralPath $source).Hash
$zipHash = (Get-FileHash -LiteralPath $zip).Hash
$evidence = Join-Path $root 'win02-evidence'
$temp = Join-Path $env:RUNNER_TEMP ('win02-mutations-' + [guid]::NewGuid().ToString('N'))
$lf = [string][char]10
$crlf = [string][char]13 + $lf
$cases = @(
    @{ Name = 'missing-auto-browser'; Old = 'threading.Thread(target=_open_browser_when_ready, daemon=True).start()'; New = 'pass'; Error = 'automatic browser launch missing' },
    @{ Name = 'missing-tray-open'; Old = ('def open_app(_icon, _item):' + $lf + '        webbrowser.open(URL)'); New = ('def open_app(_icon, _item):' + $lf + '        pass'); Error = 'tray Open did not reopen browser' },
    @{ Name = 'missing-tray-quit'; Old = ('server.should_exit = True' + $lf + '        icon.stop()'); New = 'pass'; Error = 'tray Quit did not stop application' }
)
try {
    New-Item -ItemType Directory -Path $temp -Force | Out-Null
    foreach ($case in $cases) {
        $text = $original.Replace($crlf, $lf)
        $anchor = $case.Old
        if ([regex]::Matches($text, [regex]::Escape($anchor)).Count -ne 1) {
            throw "WIN-02 mutation anchor missing or ambiguous: $($case.Name)"
        }
        $caseDir = Join-Path $temp $case.Name
        New-Item -ItemType Directory -Path $caseDir -Force | Out-Null
        $mutant = Join-Path $caseDir 'desktop_launcher.py'
        [IO.File]::WriteAllText($mutant, $text.Replace($anchor, $case.New))
        $dist = Join-Path $caseDir 'dist'
        & $python -m PyInstaller --noconfirm --clean --onedir --windowed --name LLMCouncilWeb --paths $root --distpath $dist --workpath "$caseDir/work" --specpath $caseDir --icon "$root/build/brand/LLMCouncilWeb.ico" --collect-all llm_council --collect-all pystray --copy-metadata llm-council-core --add-data "$root/frontend/dist;frontend/dist" --add-data "$root/build/brand/icon-64.png;brand" $mutant
        if ($LASTEXITCODE -ne 0) { throw "Mutant build failed: $($case.Name)" }
        $payload = Join-Path $dist 'LLMCouncilWeb'
        foreach ($file in @('llm_council.yaml', '.env.example', 'README.md', 'NOTICE.md')) {
            Copy-Item (Join-Path $root $file) $payload
        }
        $mutantZip = Join-Path $caseDir 'LLMCouncilWeb-Windows-x64.zip'
        Compress-Archive -Path $payload -DestinationPath $mutantZip -CompressionLevel Optimal
        $hash = (Get-FileHash -LiteralPath $mutantZip -Algorithm SHA256).Hash.ToLowerInvariant()
        Set-Content -LiteralPath "$mutantZip.sha256" -Value "$hash  LLMCouncilWeb-Windows-x64.zip" -Encoding ascii
        $outDir = Join-Path $evidence $case.Name
        New-Item -ItemType Directory -Path $outDir -Force | Out-Null
        $output = & $python $test $mutantZip $outDir 2>&1
        $code = $LASTEXITCODE
        $output | Tee-Object -FilePath (Join-Path $outDir 'test-output.log') | Write-Host
        if ($code -ne 1 -or @($output | Where-Object { "$_" -ceq "WIN-02 FAIL: $($case.Error)" }).Count -ne 1) {
            throw "Mutation failed to demonstrate exact expected oracle: $($case.Name) (exit $code)"
        }
        Write-Host "WIN-02 negative control detected: $($case.Name)"
    }
} finally {
    if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Recurse -Force }
    if ((Get-FileHash -LiteralPath $source).Hash -ne $sourceHash -or (Get-FileHash -LiteralPath $zip).Hash -ne $zipHash) {
        throw 'WIN-02 original launcher or candidate ZIP changed'
    }
}
& $python $test $zip (Join-Path $evidence 'restored')
if ($LASTEXITCODE -ne 0) { throw 'WIN-02 genuine candidate restore run failed' }
