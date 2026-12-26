# worker start reports the PID before the web server starts accepting requests.
param([Parameter(Mandatory)][ValidateRange(1, 65535)][int]$Port)

$url = "http://127.0.0.1:$Port/healthz"
$timer = [Diagnostics.Stopwatch]::StartNew()
do {
    try {
        $health = Invoke-RestMethod -Uri $url -TimeoutSec 2 -ErrorAction Stop
        if ($health.status -eq "ok") {
            Write-Host "Worker healthy on port $Port after $($timer.ElapsedMilliseconds) ms"
            return
        }
        $detail = "status=$($health.status)"
    } catch {
        $detail = $_.Exception.Message
    }
    Start-Sleep -Milliseconds 500
} while ($timer.Elapsed.TotalSeconds -lt 120)
throw "Worker did not become healthy at $url within 120 seconds. Last response: $detail"
