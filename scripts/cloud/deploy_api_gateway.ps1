[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ExpectedCloudId,

    [Parameter(Mandatory = $true)]
    [string]$ExpectedFolderId,

    [Parameter(Mandatory = $true)]
    [string]$ExpectedSubjectId,

    [Parameter(Mandatory = $true)]
    [string]$BackendBaseUrl,

    [string]$NetworkName = "wb-insight-net",
    [string]$GatewayName = "wb-insight-api-gateway",
    [string]$AuthorizerFunctionName = "wb-insight-api-authorizer",
    [string]$AuthServiceAccountName = "wb-api-gateway-auth",
    [string]$AuthSecretName = "wb-insight-api-auth",
    [string]$AuthSecretKey = "api_token",
    [string]$VmName = "wb-tool-api-vm",
    [string]$VmSecurityGroupName = "wb-tool-api-vm-sg",
    [string]$ExpectedRunId = "20260815T124735Z_51798c06",
    [string]$ClientInterfaceAddress = "",
    [string]$PythonPath = (
        Join-Path ([IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\.."))) ".venv\Scripts\python.exe"
    ),
    [string]$StateDirectory = (
        Join-Path ([Environment]::GetFolderPath("UserProfile")) ".wb-insight\api-gateway"
    ),
    [switch]$ValidateAndCloseDirectAccess,
    [switch]$PlanOnly
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$script:OperationIds = [System.Collections.Generic.List[string]]::new()
$script:ApiToken = $null
$script:FunctionInvokeIamToken = $null
$repositoryRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\.."))
$authorizerSource = Join-Path $repositoryRoot "deploy\api-gateway\authorizer"
$openApiSpec = Join-Path $repositoryRoot "deploy\api-gateway\openapi.yaml"
$smokeTest = Join-Path $repositoryRoot "scripts\cloud\smoke_test_api_gateway.py"

function Invoke-YcJson {
    param(
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [AllowNull()][string]$InputText
    )

    if ($PSBoundParameters.ContainsKey("InputText")) {
        $raw = $InputText | & yc @Arguments
    }
    else {
        $raw = & yc @Arguments
    }
    if ($LASTEXITCODE -ne 0) {
        throw "yc command failed: yc $($Arguments -join ' ')"
    }
    $text = $raw -join "`n"
    if ([string]::IsNullOrWhiteSpace($text)) {
        return $null
    }
    return $text | ConvertFrom-Json
}

function Get-SubjectId {
    param([Parameter(Mandatory = $true)][object]$WhoAmI)

    if ($WhoAmI -is [string]) {
        return $WhoAmI
    }
    foreach ($propertyName in @("id", "subject_id", "user_account_id")) {
        $property = $WhoAmI.PSObject.Properties[$propertyName]
        if ($null -ne $property -and -not [string]::IsNullOrWhiteSpace([string]$property.Value)) {
            return [string]$property.Value
        }
    }
    throw "Unable to determine the current IAM subject ID"
}

function Get-CurrentSubjectId {
    $lastError = $null
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        try {
            return Get-SubjectId -WhoAmI (
                Invoke-YcJson @("iam", "whoami", "--format", "json")
            )
        }
        catch {
            $lastError = $_
            if ($attempt -lt 3) {
                Start-Sleep -Seconds 2
            }
        }
    }
    throw "Unable to verify the current IAM subject after three read-only attempts: $lastError"
}

function Assert-CloudContext {
    $cloudId = (& yc config get cloud-id).Trim()
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to read configured cloud ID"
    }
    $folderId = (& yc config get folder-id).Trim()
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to read configured folder ID"
    }
    $subjectId = Get-CurrentSubjectId
    if (
        $cloudId -ne $ExpectedCloudId -or
        $folderId -ne $ExpectedFolderId -or
        $subjectId -ne $ExpectedSubjectId
    ) {
        throw "Configured Yandex Cloud cloud/folder/subject context does not match expectations"
    }
}

function Wait-YcOperation {
    param(
        [Parameter(Mandatory = $true)][string]$OperationId,
        [int]$TimeoutMinutes = 15
    )

    $deadline = (Get-Date).AddMinutes($TimeoutMinutes)
    do {
        $operation = Invoke-YcJson @("operation", "get", $OperationId, "--format", "json")
        $doneProperty = $operation.PSObject.Properties["done"]
        if ($null -ne $doneProperty -and [bool]$doneProperty.Value) {
            $errorProperty = $operation.PSObject.Properties["error"]
            if ($null -ne $errorProperty -and $null -ne $errorProperty.Value) {
                throw "Yandex Cloud operation $OperationId failed: $($errorProperty.Value.message)"
            }
            return $operation
        }
        Start-Sleep -Seconds 5
    } while ((Get-Date) -lt $deadline)
    throw "Yandex Cloud operation $OperationId did not finish within $TimeoutMinutes minutes"
}

function Invoke-AsyncMutation {
    param(
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [AllowNull()][string]$InputText
    )

    Assert-CloudContext
    if ($PSBoundParameters.ContainsKey("InputText")) {
        $operation = Invoke-YcJson -Arguments $Arguments -InputText $InputText
    }
    else {
        $operation = Invoke-YcJson -Arguments $Arguments
    }
    if ($null -eq $operation -or [string]::IsNullOrWhiteSpace([string]$operation.id)) {
        throw "Yandex Cloud mutation did not return an operation ID"
    }
    $script:OperationIds.Add([string]$operation.id)
    Wait-YcOperation -OperationId ([string]$operation.id) | Out-Null
    return [string]$operation.id
}

function Get-UniqueNamedResource {
    param(
        [Parameter(Mandatory = $true)][AllowNull()][AllowEmptyCollection()][object[]]$Resources,
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$ResourceKind,
        [switch]$AllowMissing
    )

    $matches = @($Resources | Where-Object { $null -ne $_ -and $_.name -eq $Name })
    if ($matches.Count -gt 1) {
        throw "Refusing duplicate $ResourceKind creation: $($matches.Count) resources named '$Name'"
    }
    if ($matches.Count -eq 0) {
        if ($AllowMissing) {
            return $null
        }
        throw "$ResourceKind '$Name' was not found"
    }
    return $matches[0]
}

function Get-ResourceList {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)

    $result = Invoke-YcJson $Arguments
    if ($null -eq $result) {
        Write-Output -NoEnumerate ([object[]]@())
        return
    }
    Write-Output -NoEnumerate ([object[]]@($result))
}

function New-BearerCredential {
    $bytes = [byte[]]::new(32)
    [Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
    try {
        return [Convert]::ToBase64String($bytes).TrimEnd("=").Replace("+", "-").Replace("/", "_")
    }
    finally {
        [Array]::Clear($bytes, 0, $bytes.Length)
    }
}

function Get-AccessBindings {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)

    $response = Invoke-YcJson $Arguments
    if ($null -eq $response) {
        return @()
    }
    $property = $response.PSObject.Properties["access_bindings"]
    if ($null -ne $property) {
        return @($property.Value)
    }
    if (
        $null -ne $response.PSObject.Properties["role_id"] -and
        $null -ne $response.PSObject.Properties["subject"]
    ) {
        return @($response)
    }
    return @()
}

function Test-AccessBinding {
    param(
        [Parameter(Mandatory = $true)][AllowNull()][AllowEmptyCollection()][object[]]$Bindings,
        [Parameter(Mandatory = $true)][string]$Role,
        [Parameter(Mandatory = $true)][string]$SubjectType,
        [Parameter(Mandatory = $true)][string]$SubjectId
    )

    return @(
        $Bindings | Where-Object {
            $null -ne $_ -and
            $null -ne $_.PSObject.Properties["role_id"] -and
            $null -ne $_.PSObject.Properties["subject"] -and
            $_.role_id -eq $Role -and
            $_.subject.type -eq $SubjectType -and
            $_.subject.id -eq $SubjectId
        }
    ).Count -eq 1
}

function Ensure-AccessBinding {
    param(
        [Parameter(Mandatory = $true)][string[]]$ResourceCommand,
        [Parameter(Mandatory = $true)][string]$ResourceId,
        [Parameter(Mandatory = $true)][string]$Role,
        [Parameter(Mandatory = $true)][string]$SubjectType,
        [Parameter(Mandatory = $true)][string]$SubjectId
    )

    $listArguments = @($ResourceCommand) + @(
        "list-access-bindings", "--id", $ResourceId, "--format", "json"
    )
    $bindings = Get-AccessBindings $listArguments
    if (Test-AccessBinding $bindings $Role $SubjectType $SubjectId) {
        return
    }
    $addArguments = @($ResourceCommand) + @(
        "add-access-binding",
        "--id", $ResourceId,
        "--role", $Role,
        "--subject", "${SubjectType}:$SubjectId",
        "--async",
        "--format", "json"
    )
    Invoke-AsyncMutation $addArguments | Out-Null
    $updated = Get-AccessBindings $listArguments
    if (-not (Test-AccessBinding $updated $Role $SubjectType $SubjectId)) {
        throw "Access binding $Role for ${SubjectType}:$SubjectId was not observed after mutation"
    }
}

function Assert-PrivateBackendUrl {
    param([Parameter(Mandatory = $true)][string]$Value)

    $uri = $null
    if (-not [Uri]::TryCreate($Value, [UriKind]::Absolute, [ref]$uri)) {
        throw "BackendBaseUrl must be an absolute URL"
    }
    if (
        $uri.Scheme -ne "http" -or
        $uri.Port -ne 8000 -or
        $uri.AbsolutePath -ne "/" -or
        -not [string]::IsNullOrEmpty($uri.Query) -or
        -not [string]::IsNullOrEmpty($uri.Fragment) -or
        -not [string]::IsNullOrEmpty($uri.UserInfo)
    ) {
        throw "BackendBaseUrl must be credential-free HTTP on port 8000 without path/query/fragment"
    }
    $address = $null
    if (-not [Net.IPAddress]::TryParse($uri.Host, [ref]$address)) {
        throw "BackendBaseUrl host must be a private IPv4 address"
    }
    $octets = $address.GetAddressBytes()
    $isPrivate = (
        $octets[0] -eq 10 -or
        ($octets[0] -eq 172 -and $octets[1] -ge 16 -and $octets[1] -le 31) -or
        ($octets[0] -eq 192 -and $octets[1] -eq 168)
    )
    if (-not $isPrivate) {
        throw "BackendBaseUrl host must be RFC1918 private IPv4"
    }
}

function Get-SecretVersionId {
    param([Parameter(Mandatory = $true)][string]$SecretId)

    $versions = Get-ResourceList @(
        "lockbox", "secret", "list-versions", "--id", $SecretId, "--format", "json"
    )
    if ($versions.Count -ne 1) {
        throw "Auth secret must have exactly one version; observed $($versions.Count)"
    }
    return [string]$versions[0].id
}

function Get-SecretCredential {
    param(
        [Parameter(Mandatory = $true)][string]$SecretId,
        [Parameter(Mandatory = $true)][string]$VersionId
    )

    $payload = Invoke-YcJson @(
        "lockbox", "payload", "get",
        "--id", $SecretId,
        "--version-id", $VersionId,
        "--format", "json"
    )
    $entry = @($payload.entries | Where-Object { $_.key -eq $AuthSecretKey })
    if ($entry.Count -ne 1 -or [string]::IsNullOrWhiteSpace([string]$entry[0].text_value)) {
        throw "Auth secret payload does not contain exactly one configured key"
    }
    return [string]$entry[0].text_value
}

function Invoke-AuthorizerProbe {
    param(
        [Parameter(Mandatory = $true)][string]$FunctionId,
        [AllowNull()][string]$AuthorizationValue,
        [Parameter(Mandatory = $true)][bool]$Expected
    )

    $headers = @{}
    if ($null -ne $AuthorizationValue) {
        $headers["Authorization"] = $AuthorizationValue
    }
    $eventJson = @{headers = $headers} | ConvertTo-Json -Compress
    $response = $null
    if ($ClientInterfaceAddress) {
        $escapedEvent = $eventJson.Replace("\", "\\").Replace('"', '\"')
        $curlConfig = @(
            "url = `"https://functions.yandexcloud.net/${FunctionId}?integration=raw`""
            "request = `"POST`""
            "header = `"Authorization: Bearer $($script:FunctionInvokeIamToken)`""
            "header = `"Content-Type: application/json`""
            "data-raw = `"$escapedEvent`""
            "interface = `"$ClientInterfaceAddress`""
            "connect-timeout = 10"
            "max-time = 30"
            "silent"
            "show-error"
        ) -join "`n"
        $raw = $curlConfig | & curl.exe --config -
        if ($LASTEXITCODE -ne 0) {
            throw "Function authorizer probe transport failed"
        }
        $response = ($raw -join "`n") | ConvertFrom-Json
    }
    else {
        for ($attempt = 1; $attempt -le 3; $attempt++) {
            try {
                $response = Invoke-YcJson -Arguments @(
                    "serverless", "function", "invoke",
                    "--id", $FunctionId,
                    "--data-stdin",
                    "--format", "json"
                ) -InputText $eventJson
                break
            }
            catch {
                if ($attempt -eq 3) {
                    throw
                }
                Start-Sleep -Seconds 5
            }
        }
    }
    if ([bool]$response.isAuthorized -ne $Expected) {
        throw "Authorizer probe returned an unexpected authorization decision"
    }
}

function Wait-GatewayHealth {
    param(
        [Parameter(Mandatory = $true)][string]$BaseUrl,
        [Parameter(Mandatory = $true)][string]$Credential,
        [int]$TimeoutMinutes = 5
    )

    $deadline = (Get-Date).AddMinutes($TimeoutMinutes)
    do {
        try {
            if ($ClientInterfaceAddress) {
                $status = "Authorization: Bearer $Credential" | & curl.exe `
                    --interface $ClientInterfaceAddress `
                    --header "@-" `
                    --silent `
                    --show-error `
                    --output NUL `
                    --write-out "%{http_code}" `
                    --connect-timeout 10 `
                    --max-time 20 `
                    "$($BaseUrl.TrimEnd('/'))/health/live"
                if ($LASTEXITCODE -eq 0 -and $status -eq "200") {
                    return
                }
            }
            else {
                $response = Invoke-WebRequest `
                    -Uri "$($BaseUrl.TrimEnd('/'))/health/live" `
                    -Headers @{Authorization = "Bearer $Credential"} `
                    -Method Get `
                    -NoProxy `
                    -TimeoutSec 20
                if ($response.StatusCode -eq 200) {
                    return
                }
            }
        }
        catch {
            # Gateway DNS, VPC attachment, and backend integration can take time to propagate.
        }
        Start-Sleep -Seconds 10
    } while ((Get-Date) -lt $deadline)
    throw "Authenticated Gateway health did not become HTTP 200 within $TimeoutMinutes minutes"
}

function Invoke-GatewaySmoke {
    param(
        [Parameter(Mandatory = $true)][string]$BaseUrl,
        [Parameter(Mandatory = $true)][string]$Credential
    )

    if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
        throw "PythonPath does not identify the repository virtual-environment interpreter"
    }
    $previousToken = [Environment]::GetEnvironmentVariable("WB_API_GATEWAY_TOKEN", "Process")
    try {
        [Environment]::SetEnvironmentVariable("WB_API_GATEWAY_TOKEN", $Credential, "Process")
        $smokeArguments = @(
            $smokeTest,
            "--base-url", $BaseUrl,
            "--expected-run-id", $ExpectedRunId
        )
        if ($ClientInterfaceAddress) {
            $smokeArguments += @("--local-address", $ClientInterfaceAddress)
        }
        & $PythonPath @smokeArguments
        if ($LASTEXITCODE -ne 0) {
            throw "Authenticated Gateway smoke test failed"
        }
    }
    finally {
        [Environment]::SetEnvironmentVariable("WB_API_GATEWAY_TOKEN", $previousToken, "Process")
        $previousToken = $null
    }
}

function Get-RulePort {
    param(
        [Parameter(Mandatory = $true)][object]$Rule,
        [Parameter(Mandatory = $true)][string]$PropertyName
    )

    if ($null -eq $Rule.ports) {
        return 0
    }
    $property = $Rule.ports.PSObject.Properties[$PropertyName]
    if ($null -eq $property -or $null -eq $property.Value) {
        return 0
    }
    return [int]$property.Value
}

function Close-DirectVmApiAccess {
    param(
        [Parameter(Mandatory = $true)][string]$SecurityGroupId,
        [Parameter(Mandatory = $true)][string]$VmPublicIp
    )

    $securityGroup = Invoke-YcJson @(
        "vpc", "security-group", "get", "--id", $SecurityGroupId, "--format", "json"
    )
    $permanentRules = @(
        $securityGroup.rules | Where-Object {
            $_.direction -eq "INGRESS" -and
            $_.protocol_name -eq "TCP" -and
            (Get-RulePort $_ "from_port") -eq 8000 -and
            (Get-RulePort $_ "to_port") -eq 8000 -and
            @($_.cidr_blocks.v4_cidr_blocks) -contains "198.19.0.0/16"
        }
    )
    if ($permanentRules.Count -ne 1) {
        throw "Expected exactly one permanent 198.19.0.0/16 -> TCP 8000 rule"
    }
    $temporaryRules = @(
        $securityGroup.rules | Where-Object {
            $_.direction -eq "INGRESS" -and
            $_.protocol_name -eq "TCP" -and
            (Get-RulePort $_ "from_port") -eq 8000 -and
            (Get-RulePort $_ "to_port") -eq 8000 -and
            @($_.cidr_blocks.v4_cidr_blocks).Count -eq 1 -and
            [string]$_.cidr_blocks.v4_cidr_blocks[0] -match "/32$"
        }
    )
    foreach ($rule in $temporaryRules) {
        Invoke-AsyncMutation @(
            "vpc", "security-group", "update-rules",
            "--id", $SecurityGroupId,
            "--delete-rule-id", [string]$rule.id,
            "--async", "--format", "json"
        ) | Out-Null
    }

    $updated = Invoke-YcJson @(
        "vpc", "security-group", "get", "--id", $SecurityGroupId, "--format", "json"
    )
    $remainingTemporary = @(
        $updated.rules | Where-Object {
            $rule = $_
            $directCidrs = @($rule.cidr_blocks.v4_cidr_blocks | Where-Object { $_ -match "/32$" })
            $rule.direction -eq "INGRESS" -and
            $rule.protocol_name -eq "TCP" -and
            (Get-RulePort $rule "from_port") -eq 8000 -and
            $directCidrs.Count -gt 0
        }
    )
    if ($remainingTemporary.Count -ne 0) {
        throw "One or more direct TCP 8000 /32 rules remain after cleanup"
    }
    if (
        @(
            $updated.rules | Where-Object {
                $_.id -eq $permanentRules[0].id -and
                @($_.cidr_blocks.v4_cidr_blocks) -contains "198.19.0.0/16"
            }
        ).Count -ne 1
    ) {
        throw "Permanent API Gateway TCP 8000 ingress was not preserved"
    }

    if ($ClientInterfaceAddress) {
        $directStatus = & curl.exe `
            --interface $ClientInterfaceAddress `
            --silent `
            --output NUL `
            --write-out "%{http_code}" `
            --connect-timeout 5 `
            --max-time 10 `
            "http://${VmPublicIp}:8000/health/live" 2>$null
        if ($LASTEXITCODE -eq 0 -and $directStatus -ne "000") {
            throw "Direct public VM API remained reachable with HTTP $directStatus"
        }
    }
    else {
        try {
            $directResponse = Invoke-WebRequest `
                -Uri "http://${VmPublicIp}:8000/health/live" `
                -Method Get `
                -NoProxy `
                -SkipHttpErrorCheck `
                -TimeoutSec 10
            throw "Direct public VM API remained reachable with HTTP $($directResponse.StatusCode)"
        }
        catch {
            if ($_.Exception.Message -like "Direct public VM API remained reachable*") {
                throw
            }
        }
    }
}

Assert-PrivateBackendUrl $BackendBaseUrl
if ($ClientInterfaceAddress) {
    $clientAddress = $null
    if (
        -not [Net.IPAddress]::TryParse($ClientInterfaceAddress, [ref]$clientAddress) -or
        $clientAddress.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork
    ) {
        throw "ClientInterfaceAddress must be an IPv4 address assigned to a local interface"
    }
    $localAddresses = @(Get-NetIPAddress -AddressFamily IPv4 | ForEach-Object { $_.IPAddress })
    if ($localAddresses -notcontains $ClientInterfaceAddress) {
        throw "ClientInterfaceAddress is not assigned to a local interface"
    }
}
Assert-CloudContext
foreach ($requiredPath in @($authorizerSource, $openApiSpec, $smokeTest)) {
    if (-not (Test-Path -LiteralPath $requiredPath)) {
        throw "Required deployment artifact is missing: $requiredPath"
    }
}

$stateRoot = [IO.Path]::GetFullPath($StateDirectory)
if ($stateRoot.StartsWith($repositoryRoot, [StringComparison]::OrdinalIgnoreCase)) {
    throw "StateDirectory must be outside the Git repository"
}

$networks = Get-ResourceList @(
    "vpc", "network", "list", "--folder-id", $ExpectedFolderId, "--format", "json"
)
$network = Get-UniqueNamedResource $networks $NetworkName "network"
$instances = Get-ResourceList @(
    "compute", "instance", "list", "--folder-id", $ExpectedFolderId, "--format", "json"
)
$vm = Get-UniqueNamedResource $instances $VmName "VM"
if ($vm.status -ne "RUNNING") {
    throw "Backend VM is not RUNNING"
}
$vmPrivateIp = [string]$vm.network_interfaces[0].primary_v4_address.address
$vmPublicIp = [string]$vm.network_interfaces[0].primary_v4_address.one_to_one_nat.address
if ($BackendBaseUrl -ne "http://${vmPrivateIp}:8000") {
    throw "BackendBaseUrl does not match the live VM private address"
}

$securityGroups = Get-ResourceList @(
    "vpc", "security-group", "list", "--folder-id", $ExpectedFolderId, "--format", "json"
)
$vmSecurityGroup = Get-UniqueNamedResource `
    $securityGroups $VmSecurityGroupName "VM security group"
$serviceIngress = @(
    $vmSecurityGroup.rules | Where-Object {
        $_.direction -eq "INGRESS" -and
        $_.protocol_name -eq "TCP" -and
        (Get-RulePort $_ "from_port") -eq 8000 -and
        (Get-RulePort $_ "to_port") -eq 8000 -and
        @($_.cidr_blocks.v4_cidr_blocks) -contains "198.19.0.0/16"
    }
)
if ($serviceIngress.Count -ne 1) {
    throw "VM security group lacks exactly one 198.19.0.0/16 -> TCP 8000 rule"
}

$serviceAccounts = Get-ResourceList @(
    "iam", "service-account", "list", "--folder-id", $ExpectedFolderId, "--format", "json"
)
$serviceAccount = Get-UniqueNamedResource `
    $serviceAccounts $AuthServiceAccountName "auth service account" -AllowMissing
$secrets = Get-ResourceList @(
    "lockbox", "secret", "list", "--folder-id", $ExpectedFolderId, "--format", "json"
)
$secret = Get-UniqueNamedResource $secrets $AuthSecretName "auth secret" -AllowMissing
$functions = Get-ResourceList @(
    "serverless", "function", "list", "--folder-id", $ExpectedFolderId, "--format", "json"
)
$function = Get-UniqueNamedResource `
    $functions $AuthorizerFunctionName "authorizer function" -AllowMissing
$gateways = Get-ResourceList @(
    "serverless", "api-gateway", "list", "--folder-id", $ExpectedFolderId, "--format", "json"
)
$gateway = Get-UniqueNamedResource $gateways $GatewayName "API Gateway" -AllowMissing

[pscustomobject]@{
    gateway = [pscustomobject]@{name = $GatewayName; action = $(if ($gateway) { "reuse" } else { "create" })}
    function = [pscustomobject]@{
        name = $AuthorizerFunctionName
        action = $(if ($function) { "reuse" } else { "create" })
        memory = "128MB"
        timeout = "3s"
        provisioned_instances = 0
    }
    service_account = [pscustomobject]@{
        name = $AuthServiceAccountName
        action = $(if ($serviceAccount) { "reuse" } else { "create" })
    }
    secret = [pscustomobject]@{name = $AuthSecretName; action = $(if ($secret) { "reuse" } else { "create" })}
    network_id = $network.id
    backend = $BackendBaseUrl
} | ConvertTo-Json -Depth 5

if ($PlanOnly) {
    return
}

try {
    if ($null -eq $secret) {
        $script:ApiToken = New-BearerCredential
        $payloadJson = ConvertTo-Json `
            -InputObject @(@{key = $AuthSecretKey; text_value = $script:ApiToken}) `
            -Compress
        try {
            Invoke-AsyncMutation -Arguments @(
                "lockbox", "secret", "create",
                "--name", $AuthSecretName,
                "--folder-id", $ExpectedFolderId,
                "--description", "Bearer credential for the WB Insight API Gateway authorizer",
                "--payload", "-",
                "--deletion-protection",
                "--async", "--format", "json"
            ) -InputText $payloadJson | Out-Null
        }
        finally {
            $payloadJson = $null
        }
        $secret = Get-UniqueNamedResource `
            (Get-ResourceList @(
                "lockbox", "secret", "list",
                "--folder-id", $ExpectedFolderId,
                "--format", "json"
            )) $AuthSecretName "auth secret"
    }
    $secretVersionId = Get-SecretVersionId ([string]$secret.id)

    if ($null -eq $serviceAccount) {
        Invoke-AsyncMutation @(
            "iam", "service-account", "create",
            "--name", $AuthServiceAccountName,
            "--folder-id", $ExpectedFolderId,
            "--description", "Least-privilege identity for API Gateway authorizer invocation",
            "--async", "--format", "json"
        ) | Out-Null
        $serviceAccount = Get-UniqueNamedResource `
            (Get-ResourceList @(
                "iam", "service-account", "list",
                "--folder-id", $ExpectedFolderId,
                "--format", "json"
            )) $AuthServiceAccountName "auth service account"
    }

    Ensure-AccessBinding `
        -ResourceCommand @("iam", "service-account") `
        -ResourceId ([string]$serviceAccount.id) `
        -Role "iam.serviceAccounts.user" `
        -SubjectType "userAccount" `
        -SubjectId $ExpectedSubjectId
    Ensure-AccessBinding `
        -ResourceCommand @("lockbox", "secret") `
        -ResourceId ([string]$secret.id) `
        -Role "lockbox.payloadViewer" `
        -SubjectType "serviceAccount" `
        -SubjectId ([string]$serviceAccount.id)

    if ($null -eq $function) {
        Invoke-AsyncMutation @(
            "serverless", "function", "create",
            "--name", $AuthorizerFunctionName,
            "--folder-id", $ExpectedFolderId,
            "--description", "Fail-closed Bearer authorizer for WB Insight API Gateway",
            "--async", "--format", "json"
        ) | Out-Null
        $function = Get-UniqueNamedResource `
            (Get-ResourceList @(
                "serverless", "function", "list",
                "--folder-id", $ExpectedFolderId,
                "--format", "json"
            )) $AuthorizerFunctionName "authorizer function"
    }

    Ensure-AccessBinding `
        -ResourceCommand @("serverless", "function") `
        -ResourceId ([string]$function.id) `
        -Role "functions.functionInvoker" `
        -SubjectType "serviceAccount" `
        -SubjectId ([string]$serviceAccount.id)

    $handlerHash = (Get-FileHash -LiteralPath (Join-Path $authorizerSource "handler.py") -Algorithm SHA256).Hash.ToLowerInvariant()
    $versionDescription = "source-sha256=$handlerHash;secret-version=$secretVersionId"
    $versions = Get-ResourceList @(
        "serverless", "function", "version", "list",
        "--function-id", [string]$function.id,
        "--format", "json"
    )
    $matchingVersions = @($versions | Where-Object { $_.description -eq $versionDescription })
    if ($matchingVersions.Count -gt 1) {
        throw "Authorizer has duplicate matching versions"
    }
    if ($matchingVersions.Count -eq 0) {
        if ($versions.Count -ne 0) {
            throw "Authorizer already has a different version; refusing to create an unapproved extra version"
        }
        Invoke-AsyncMutation @(
            "serverless", "function", "version", "create",
            "--function-id", [string]$function.id,
            "--runtime", "python312",
            "--entrypoint", "handler.handler",
            "--memory", "128MB",
            "--execution-timeout", "3s",
            "--service-account-id", [string]$serviceAccount.id,
            "--source-path", $authorizerSource,
            "--description", $versionDescription,
            "--secret", "id=$($secret.id),version-id=$secretVersionId,key=$AuthSecretKey,environment-variable=WB_API_BEARER_TOKEN",
            "--async", "--format", "json"
        ) | Out-Null
        $versions = Get-ResourceList @(
            "serverless", "function", "version", "list",
            "--function-id", [string]$function.id,
            "--format", "json"
        )
        $matchingVersions = @($versions | Where-Object { $_.description -eq $versionDescription })
    }
    if ($matchingVersions.Count -ne 1 -or $versions.Count -ne 1) {
        throw "Expected exactly one verified authorizer function version"
    }
    $functionVersion = $matchingVersions[0]

    if ($null -eq $script:ApiToken) {
        $script:ApiToken = Get-SecretCredential ([string]$secret.id) $secretVersionId
    }
    if ($ClientInterfaceAddress) {
        $script:FunctionInvokeIamToken = (& yc iam create-token).Trim()
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($script:FunctionInvokeIamToken)) {
            throw "Unable to obtain an in-memory IAM token for direct function validation"
        }
    }
    $invalidToken = New-BearerCredential
    try {
        Invoke-AuthorizerProbe ([string]$function.id) $null $false
        Invoke-AuthorizerProbe ([string]$function.id) "Basic malformed" $false
        Invoke-AuthorizerProbe ([string]$function.id) "Bearer $invalidToken" $false
        Invoke-AuthorizerProbe ([string]$function.id) "Bearer $($script:ApiToken)" $true
    }
    finally {
        $invalidToken = $null
    }

    if ($null -eq $gateway) {
        $gatewayVariables = (
            "backend_base_url=$BackendBaseUrl," +
            "authorizer_function_id=$($function.id)," +
            "authorizer_service_account_id=$($serviceAccount.id)"
        )
        Invoke-AsyncMutation @(
            "serverless", "api-gateway", "create",
            "--name", $GatewayName,
            "--folder-id", $ExpectedFolderId,
            "--description", "Authenticated private-VPC ingress for the WB Insight Tool API",
            "--spec", $openApiSpec,
            "--network-id", [string]$network.id,
            "--variables", $gatewayVariables,
            "--no-logging",
            "--execution-timeout", "30s",
            "--async", "--format", "json"
        ) | Out-Null
        $gateway = Get-UniqueNamedResource `
            (Get-ResourceList @(
                "serverless", "api-gateway", "list",
                "--folder-id", $ExpectedFolderId,
                "--format", "json"
            )) $GatewayName "API Gateway"
    }
    $gatewayDetails = Invoke-YcJson @(
        "serverless", "api-gateway", "get", "--id", [string]$gateway.id, "--format", "json"
    )
    if ($gatewayDetails.connectivity.network_id -ne $network.id) {
        throw "API Gateway is not attached to the expected VPC"
    }
    if ([string]::IsNullOrWhiteSpace([string]$gatewayDetails.domain)) {
        throw "API Gateway has no assigned domain"
    }
    $gatewayBaseUrl = "https://$($gatewayDetails.domain)"
    Wait-GatewayHealth $gatewayBaseUrl $script:ApiToken

    if ($ValidateAndCloseDirectAccess) {
        Invoke-GatewaySmoke $gatewayBaseUrl $script:ApiToken
        Close-DirectVmApiAccess ([string]$vmSecurityGroup.id) $vmPublicIp
        Invoke-GatewaySmoke $gatewayBaseUrl $script:ApiToken
    }

    New-Item -ItemType Directory -Path $stateRoot -Force | Out-Null
    $state = [ordered]@{
        generated_at = (Get-Date).ToUniversalTime().ToString("o")
        cloud_id = $ExpectedCloudId
        folder_id = $ExpectedFolderId
        network_id = [string]$network.id
        gateway = [ordered]@{
            id = [string]$gatewayDetails.id
            name = [string]$gatewayDetails.name
            domain = [string]$gatewayDetails.domain
        }
        authorizer = [ordered]@{
            function_id = [string]$function.id
            function_version_id = [string]$functionVersion.id
            service_account_id = [string]$serviceAccount.id
            secret_id = [string]$secret.id
            secret_version_id = $secretVersionId
            secret_key = $AuthSecretKey
        }
        operation_ids = @($script:OperationIds)
        direct_vm_api_closed = [bool]$ValidateAndCloseDirectAccess
    }
    $state | ConvertTo-Json -Depth 8 | Set-Content `
        -LiteralPath (Join-Path $stateRoot "api-gateway-state.json") `
        -Encoding utf8NoBOM
    $state | ConvertTo-Json -Depth 8
}
finally {
    $script:ApiToken = $null
    $script:FunctionInvokeIamToken = $null
    [Environment]::SetEnvironmentVariable("WB_API_GATEWAY_TOKEN", $null, "Process")
}
