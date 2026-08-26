[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ExpectedCloudId,

    [Parameter(Mandatory = $true)]
    [string]$FolderId,

    [Parameter(Mandatory = $true)]
    [string]$ExpectedSubjectId,

    [Parameter(Mandatory = $true)]
    [string]$ModelUri,

    [Parameter(Mandatory = $true)]
    [string]$ResponsesEndpoint,

    [Parameter(Mandatory = $true)]
    [string]$ToolGatewayBaseUrl,

    [Parameter(Mandatory = $true)]
    [string]$ExistingGatewayId,

    [Parameter(Mandatory = $true)]
    [string]$ExistingAuthSecretId,

    [Parameter(Mandatory = $true)]
    [string]$ExistingAuthSecretVersionId,

    [Parameter(Mandatory = $true)]
    [string]$ExistingAuthSecretKey,

    [Parameter(Mandatory = $true)]
    [string]$GatewayInvocationServiceAccountId,

    [Parameter(Mandatory = $true)]
    [ValidateRange(128, 2048)]
    [int]$FunctionMemoryMb,

    [Parameter(Mandatory = $true)]
    [ValidateRange(10, 600)]
    [int]$FunctionTimeoutSeconds,

    [ValidateRange(1, 8)]
    [int]$MaxModelRounds = 4,

    [ValidateRange(1, 16)]
    [int]$MaxToolCalls = 8,

    [string]$AgentServiceAccountName = "wb-insight-ai-agent",
    [string]$AgentFunctionName = "wb-insight-ai-agent",
    [string]$GatewaySpecPath = "",
    [switch]$ApplyGatewayRoute,
    [switch]$Apply
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$repositoryRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\.."))
$requirementsPath = Join-Path $repositoryRoot "deploy\ai-agent\requirements.txt"
$mutationOperationIds = [Collections.Generic.List[string]]::new()

function Invoke-YcJson {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)

    $raw = & yc @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "yc command failed"
    }
    $text = $raw -join [Environment]::NewLine
    if ([string]::IsNullOrWhiteSpace($text)) {
        return $null
    }
    return $text | ConvertFrom-Json
}

function Assert-CloudContext {
    $cloudId = (& yc config get cloud-id).Trim()
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to verify cloud context"
    }
    $folderId = (& yc config get folder-id).Trim()
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to verify folder context"
    }
    $subject = Invoke-YcJson @("iam", "whoami", "--format", "json")
    $subjectId = if ($subject -is [string]) {
        [string]$subject
    }
    elseif ($subject.PSObject.Properties.Name -contains "id") {
        [string]$subject.id
    }
    else {
        throw "Unable to identify the current Yandex Cloud subject"
    }
    if (
        $cloudId -ne $ExpectedCloudId -or
        $folderId -ne $FolderId -or
        $subjectId -ne $ExpectedSubjectId
    ) {
        throw "Configured cloud/folder/subject context does not match expectations"
    }
}

function Get-UniqueNamedResource {
    param(
        [Parameter(Mandatory = $true)][object[]]$Resources,
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$Kind
    )

    $matches = @($Resources | Where-Object { $null -ne $_ -and $_.name -eq $Name })
    if ($matches.Count -gt 1) {
        throw "Refusing duplicate $Kind creation for '$Name'"
    }
    if ($matches.Count -eq 0) {
        return $null
    }
    return $matches[0]
}

function Invoke-AsyncMutation {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)

    Assert-CloudContext
    $operation = Invoke-YcJson $Arguments
    if ($null -eq $operation -or [string]::IsNullOrWhiteSpace([string]$operation.id)) {
        throw "Cloud mutation did not return an operation ID"
    }
    & yc operation wait ([string]$operation.id) | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Cloud operation did not complete successfully"
    }
    $mutationOperationIds.Add([string]$operation.id)
    return [string]$operation.id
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
    $response = Invoke-YcJson $listArguments
    $bindings = if ($null -eq $response) {
        @()
    }
    elseif ($response.PSObject.Properties.Name -contains "access_bindings") {
        @($response.access_bindings)
    }
    else {
        @($response)
    }
    $exists = @(
        $bindings | Where-Object {
            $null -ne $_ -and
            $_.role_id -eq $Role -and
            $_.subject.type -eq $SubjectType -and
            $_.subject.id -eq $SubjectId
        }
    ).Count -eq 1
    if ($exists) {
        return
    }
    $addArguments = @($ResourceCommand) + @(
        "add-access-binding",
        "--id", $ResourceId,
        "--role", $Role,
        "--subject", "${SubjectType}:$SubjectId",
        "--async", "--format", "json"
    )
    Invoke-AsyncMutation $addArguments | Out-Null
    $updated = Invoke-YcJson $listArguments
    $updatedBindings = if ($null -eq $updated) {
        @()
    }
    elseif ($updated.PSObject.Properties.Name -contains "access_bindings") {
        @($updated.access_bindings)
    }
    else {
        @($updated)
    }
    $observed = @(
        $updatedBindings | Where-Object {
            $null -ne $_ -and
            $_.role_id -eq $Role -and
            $_.subject.type -eq $SubjectType -and
            $_.subject.id -eq $SubjectId
        }
    ).Count -eq 1
    if (-not $observed) { throw "Scoped role was not observed after mutation" }
}

function Assert-HttpsUrl {
    param([Parameter(Mandatory = $true)][string]$Value, [string]$Label)

    $uri = [Uri]$Value
    if ($uri.Scheme -ne "https") {
        throw "$Label must use HTTPS"
    }
}

function Get-DeploymentSourceHash {
    $sourceFiles = @(
        Get-ChildItem -LiteralPath (Join-Path $repositoryRoot "src\wb_insight\agent") `
            -File -Recurse
    ) + @(Get-Item -LiteralPath $requirementsPath)
    $manifest = @(
        $sourceFiles | Sort-Object FullName | ForEach-Object {
            $relative = [IO.Path]::GetRelativePath($repositoryRoot, $_.FullName).Replace("\", "/")
            $hash = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
            "$relative=$hash"
        }
    ) -join "`n"
    $bytes = [Text.Encoding]::UTF8.GetBytes($manifest)
    try {
        return [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($bytes)).ToLowerInvariant()
    }
    finally {
        [Array]::Clear($bytes, 0, $bytes.Length)
    }
}

Assert-CloudContext
Assert-HttpsUrl -Value $ResponsesEndpoint -Label "Responses endpoint"
Assert-HttpsUrl -Value $ToolGatewayBaseUrl -Label "Tool Gateway URL"
if ($ModelUri -notmatch "aliceai-llm") {
    Write-Warning "The selected model is not the recommended Alice AI LLM family"
}
if ($ApplyGatewayRoute -and [string]::IsNullOrWhiteSpace($GatewaySpecPath)) {
    throw "ApplyGatewayRoute requires a reviewed complete GatewaySpecPath"
}
if ($ApplyGatewayRoute) {
    $gatewaySpec = Get-Content -LiteralPath $GatewaySpecPath -Raw
    if (
        $gatewaySpec -notmatch "/v1/agent/respond" -or
        $gatewaySpec -notmatch "bearerAuth" -or
        $gatewaySpec -match "security:\s*\[\s*\]"
    ) {
        throw "Reviewed Gateway specification must keep Bearer authentication on the agent route"
    }
}

$serviceAccounts = @(
    Invoke-YcJson @("iam", "service-account", "list", "--folder-id", $FolderId, "--format", "json")
)
$functions = @(
    Invoke-YcJson @("serverless", "function", "list", "--folder-id", $FolderId, "--format", "json")
)
$agentServiceAccount = Get-UniqueNamedResource $serviceAccounts $AgentServiceAccountName "service account"
$agentFunction = Get-UniqueNamedResource $functions $AgentFunctionName "function"

$plan = [ordered]@{
    folder_id = $FolderId
    model_uri = $ModelUri
    responses_endpoint = $ResponsesEndpoint
    tool_gateway_base_url = $ToolGatewayBaseUrl
    existing_gateway_id = $ExistingGatewayId
    existing_auth_secret = [ordered]@{
        id = $ExistingAuthSecretId
        version_id = $ExistingAuthSecretVersionId
        key = $ExistingAuthSecretKey
    }
    service_account = $AgentServiceAccountName
    function = $AgentFunctionName
    memory_mb = $FunctionMemoryMb
    timeout_seconds = $FunctionTimeoutSeconds
    max_model_rounds = $MaxModelRounds
    max_tool_calls = $MaxToolCalls
    provisioned_instances = 0
    update_gateway = [bool]$ApplyGatewayRoute
    apply = [bool]$Apply
}
$plan | ConvertTo-Json -Depth 6
if (-not $Apply) {
    return
}

if ($null -eq $agentServiceAccount) {
    Invoke-AsyncMutation @(
        "iam", "service-account", "create",
        "--name", $AgentServiceAccountName,
        "--folder-id", $FolderId,
        "--async", "--format", "json"
    ) | Out-Null
    $agentServiceAccount = Get-UniqueNamedResource @(
        Invoke-YcJson @("iam", "service-account", "list", "--folder-id", $FolderId, "--format", "json")
    ) $AgentServiceAccountName "service account"
}
if ($null -eq $agentFunction) {
    Invoke-AsyncMutation @(
        "serverless", "function", "create",
        "--name", $AgentFunctionName,
        "--folder-id", $FolderId,
        "--description", "WB Insight Responses API analytical agent",
        "--async", "--format", "json"
    ) | Out-Null
    $agentFunction = Get-UniqueNamedResource @(
        Invoke-YcJson @("serverless", "function", "list", "--folder-id", $FolderId, "--format", "json")
    ) $AgentFunctionName "function"
}

# Minimum runtime bindings:
# - agent SA: ai.languageModels.user on the folder;
# - agent SA: ai.assistants.editor on the folder for Responses API state;
# - agent SA: lockbox.payloadViewer on the existing auth secret;
# - Gateway invocation SA: functions.functionInvoker on the agent function.
Ensure-AccessBinding @("iam", "service-account") ([string]$agentServiceAccount.id) `
    "iam.serviceAccounts.user" "userAccount" $ExpectedSubjectId
Ensure-AccessBinding @("resource-manager", "folder") $FolderId `
    "ai.languageModels.user" "serviceAccount" ([string]$agentServiceAccount.id)
Ensure-AccessBinding @("resource-manager", "folder") $FolderId `
    "ai.assistants.editor" "serviceAccount" ([string]$agentServiceAccount.id)
Ensure-AccessBinding @("lockbox", "secret") $ExistingAuthSecretId `
    "lockbox.payloadViewer" "serviceAccount" ([string]$agentServiceAccount.id)
Ensure-AccessBinding @("serverless", "function") ([string]$agentFunction.id) `
    "functions.functionInvoker" "serviceAccount" $GatewayInvocationServiceAccountId

$versions = @(
    Invoke-YcJson @(
        "serverless", "function", "version", "list",
        "--function-id", [string]$agentFunction.id,
        "--format", "json"
    )
)
$sourceHash = Get-DeploymentSourceHash
$description = (
    "agent-source-sha256=$sourceHash;model=$ModelUri;" +
    "rounds=$MaxModelRounds;tools=$MaxToolCalls"
)
$matchingVersions = @($versions | Where-Object { $_.description -eq $description })
if ($matchingVersions.Count -gt 1) {
    throw "Refusing duplicate matching agent function versions"
}
if ($matchingVersions.Count -eq 0) {
    $staging = Join-Path ([IO.Path]::GetTempPath()) ("wb-ai-agent-" + [Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $staging | Out-Null
    try {
        Copy-Item -LiteralPath (Join-Path $repositoryRoot "src\wb_insight") -Destination (Join-Path $staging "wb_insight") -Recurse
        Copy-Item -LiteralPath $requirementsPath -Destination (Join-Path $staging "requirements.txt")
        Invoke-AsyncMutation @(
            "serverless", "function", "version", "create",
            "--function-id", [string]$agentFunction.id,
            "--runtime", "python312",
            "--entrypoint", "wb_insight.agent.handler.handler",
            "--memory", "$($FunctionMemoryMb)MB",
            "--execution-timeout", "$($FunctionTimeoutSeconds)s",
            "--service-account-id", [string]$agentServiceAccount.id,
            "--source-path", $staging,
            "--description", $description,
            "--environment", "WB_AI_MODEL_URI=$ModelUri",
            "--environment", "YC_AI_RESPONSES_ENDPOINT=$ResponsesEndpoint",
            "--environment", "WB_TOOL_API_GATEWAY_URL=$ToolGatewayBaseUrl",
            "--environment", "MAX_MODEL_ROUNDS=$MaxModelRounds",
            "--environment", "MAX_TOOL_CALLS=$MaxToolCalls",
            "--secret", (
                "id=$ExistingAuthSecretId,version-id=$ExistingAuthSecretVersionId," +
                "key=$ExistingAuthSecretKey,environment-variable=WB_TOOL_API_BEARER_TOKEN"
            ),
            "--async", "--format", "json"
        ) | Out-Null
    }
    finally {
        if (Test-Path -LiteralPath $staging) {
            Remove-Item -LiteralPath $staging -Recurse -Force
        }
    }
}

if ($ApplyGatewayRoute) {
    Invoke-AsyncMutation @(
        "serverless", "api-gateway", "update",
        "--id", $ExistingGatewayId,
        "--spec", ([IO.Path]::GetFullPath($GatewaySpecPath)),
        "--no-logging",
        "--async", "--format", "json"
    ) | Out-Null
}

$deployedVersions = @(
    Invoke-YcJson @(
        "serverless", "function", "version", "list",
        "--function-id", [string]$agentFunction.id,
        "--format", "json"
    )
)
$selectedVersions = @($deployedVersions | Where-Object { $_.description -eq $description })
if ($selectedVersions.Count -ne 1) {
    throw "Expected exactly one matching deployed function version"
}
[ordered]@{
    status = "complete"
    service_account_id = [string]$agentServiceAccount.id
    function_id = [string]$agentFunction.id
    function_version_id = [string]$selectedVersions[0].id
    operation_ids = @($mutationOperationIds)
} | ConvertTo-Json -Depth 4
