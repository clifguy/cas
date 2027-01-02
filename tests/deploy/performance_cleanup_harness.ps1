# Runs the cleanup script unchanged against scripted Azure answers.
param(
    [string]$Script,
    [string]$ExpiresAt,
    [int]$GroupStatus,
    [int]$DeleteStatus,
    [string]$StatusesAfterDelete,
    [string]$Calls
)
class ArmError : System.Exception {
    [object]$Response
    ArmError([int]$Status) : base("status $Status") {
        $this.Response = [pscustomobject]@{ StatusCode = $Status }
    }
}
$global:after = [System.Collections.Queue]::new()
foreach ($status in $StatusesAfterDelete.Split('-')) { $global:after.Enqueue([int]$status) }
$global:deleted = $false
$subscription = '11111111-1111-1111-1111-111111111111'
$global:group = [pscustomobject]@{
    id = "/subscriptions/$subscription/resourceGroups/rg-ingest-perf-trial-one"
    name = 'rg-ingest-perf-trial-one'
    tags = [pscustomobject]@{ benchmarkRun = 'trial-one'; expiresAt = $ExpiresAt }
}
$env:IDENTITY_ENDPOINT = 'http://identity.invalid/token'
$env:IDENTITY_HEADER = 'header'
function Start-Sleep { param([int]$Seconds) }
function Invoke-RestMethod {
    param([string]$Uri, [string]$Method = 'GET', $Headers)
    if ($Uri.StartsWith($env:IDENTITY_ENDPOINT)) { return [pscustomobject]@{ access_token = 'token' } }
    Add-Content -Path $Calls -Value "$Method $Uri"
    if ($Method -eq 'DELETE') {
        if ($DeleteStatus -ne 202) { throw [ArmError]::new($DeleteStatus) }
        $global:deleted = $true
        return
    }
    if ($Uri.Contains('/resources?')) { return [pscustomobject]@{ value = @(); nextLink = $null } }
    $status = if ($global:deleted) { $global:after.Dequeue() } else { $GroupStatus }
    if ($status -ne 200) { throw [ArmError]::new($status) }
    return $global:group
}
& $Script -SubscriptionId $subscription -TrialGroup 'rg-ingest-perf-trial-one' -RunId 'trial-one' -ExpiresAt $ExpiresAt -Action 'Expire'
