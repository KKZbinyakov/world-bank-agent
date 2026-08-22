[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ExpectedCloudId,

    [Parameter(Mandatory = $true)]
    [string]$ExpectedFolderId,

    [Parameter(Mandatory = $true)]
    [string]$ImageUri,

    [Parameter(Mandatory = $true)]
    [string]$ValidationCidr,

    [Parameter(Mandatory = $true)]
    [string]$ClickHouseHost,

    [Parameter(Mandatory = $true)]
    [string]$LockboxSecretId,

    [Parameter(Mandatory = $true)]
    [string]$LockboxVersionId,

    [Parameter(Mandatory = $true)]
    [string]$LockboxKey,

    [string]$AdminCidr = "",
    [string]$NetworkName = "wb-insight-net",
    [string]$SubnetName = "wb-insight-a",
    [string]$Zone = "ru-central1-a",
    [string]$RuntimeServiceAccountName = "wb-tool-api-runtime",
    [string]$RegistryName = "wb-insight-registry",
    [string]$ClickHouseClusterName = "wb-insight-ch-dev-v2",
    [string]$ClickHouseSecurityGroupName = "wb-insight-clickhouse-sg",
    [string]$VmName = "wb-tool-api-vm",
    [string]$VmSecurityGroupName = "wb-tool-api-vm-sg",
    [string]$UbuntuImageFamily = "ubuntu-2404-lts",
    [ValidateRange(2, 4)]
    [int]$Cores = 2,
    [ValidateRange(2, 4)]
    [int]$MemoryGiB = 2,
    [ValidateSet(20, 50, 100)]
    [int]$CoreFraction = 20,
    [ValidateRange(20, 64)]
    [int]$BootDiskGiB = 20,
    [string]$StateDirectory = (
        Join-Path ([Environment]::GetFolderPath("UserProfile")) ".wb-insight\vm-deployment"
    ),
    [switch]$PlanOnly
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$script:OperationIds = [System.Collections.Generic.List[string]]::new()

function Invoke-YcJson {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)

    $raw = & yc @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "yc command failed: yc $($Arguments -join ' ')"
    }
    $text = $raw -join "`n"
    if ([string]::IsNullOrWhiteSpace($text)) {
        return $null
    }
    return $text | ConvertFrom-Json
}

function Wait-YcOperation {
    param(
        [Parameter(Mandatory = $true)][string]$OperationId,
        [int]$TimeoutMinutes = 15
    )

    $deadline = (Get-Date).AddMinutes($TimeoutMinutes)
    do {
        $operation = Invoke-YcJson @("operation", "get", $OperationId, "--format", "json")
        if ($operation.done) {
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

function Get-UniqueNamedResource {
    param(
        [Parameter(Mandatory = $true)][object[]]$Resources,
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$ResourceKind,
        [switch]$AllowMissing
    )

    $matches = @($Resources | Where-Object { $null -ne $_ -and $_.name -eq $Name })
    if ($matches.Count -gt 1) {
        throw "Refusing ambiguous $ResourceKind lookup: $($matches.Count) resources named '$Name'"
    }
    if ($matches.Count -eq 0) {
        if ($AllowMissing) {
            return $null
        }
        throw "$ResourceKind '$Name' was not found"
    }
    return $matches[0]
}

function Assert-RestrictedIpv4Cidr {
    param(
        [Parameter(Mandatory = $true)][string]$Cidr,
        [Parameter(Mandatory = $true)][string]$ParameterName
    )

    $parts = $Cidr.Split("/")
    $address = $null
    $prefix = 0
    if (
        $parts.Count -ne 2 -or
        -not [Net.IPAddress]::TryParse($parts[0], [ref]$address) -or
        $address.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork -or
        -not [int]::TryParse($parts[1], [ref]$prefix) -or
        $prefix -ne 32
    ) {
        throw "$ParameterName must be a single-address IPv4 /32 CIDR"
    }
    if ($Cidr -eq "0.0.0.0/0") {
        throw "$ParameterName must never be 0.0.0.0/0"
    }
}

function Assert-SafeConfigValue {
    param(
        [Parameter(Mandatory = $true)][string]$Value,
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$Pattern
    )

    if ($Value -match "[`r`n]" -or $Value -notmatch $Pattern) {
        throw "$Name contains unsupported characters"
    }
}

function Ensure-SecurityGroupRule {
    param(
        [Parameter(Mandatory = $true)][object]$SecurityGroup,
        [Parameter(Mandatory = $true)][string]$Description,
        [Parameter(Mandatory = $true)][ValidateSet("ingress", "egress")][string]$Direction,
        [Parameter(Mandatory = $true)][ValidateSet("tcp", "any")][string]$Protocol,
        [int]$FromPort = 0,
        [int]$ToPort = 0,
        [Parameter(Mandatory = $true)][string]$Cidr
    )

    if ($Protocol -eq "tcp" -and ($FromPort -lt 1 -or $ToPort -lt $FromPort)) {
        throw "TCP security group rule '$Description' has an invalid port range"
    }
    if ($Protocol -eq "any" -and ($FromPort -ne 0 -or $ToPort -ne 0)) {
        throw "Any-protocol security group rule '$Description' must not define ports"
    }

    $ruleParts = @(
        "description=$Description"
        "direction=$Direction"
        "protocol=$Protocol"
        "v4-cidrs=$Cidr"
    )
    if ($Protocol -eq "tcp") {
        $ruleParts += "from-port=$FromPort"
        $ruleParts += "to-port=$ToPort"
    }
    $ruleSpec = $ruleParts -join ","

    $existing = @($SecurityGroup.rules | Where-Object { $_.description -eq $Description })
    if ($existing.Count -gt 1) {
        throw "Security group rule '$Description' is duplicated"
    }
    if ($existing.Count -eq 1) {
        $rule = $existing[0]
        $portsProperty = $rule.PSObject.Properties["ports"]
        $actualFromPort = 0
        $actualToPort = 0
        if ($null -ne $portsProperty -and $null -ne $portsProperty.Value) {
            $fromProperty = $portsProperty.Value.PSObject.Properties["from_port"]
            $toProperty = $portsProperty.Value.PSObject.Properties["to_port"]
            if ($null -ne $fromProperty -and $null -ne $fromProperty.Value) {
                $actualFromPort = [int]$fromProperty.Value
            }
            if ($null -ne $toProperty -and $null -ne $toProperty.Value) {
                $actualToPort = [int]$toProperty.Value
            }
        }
        $actualCidrs = @($rule.cidr_blocks.v4_cidr_blocks)
        if (
            $rule.direction.ToString().ToLowerInvariant() -ne $Direction -or
            $rule.protocol_name.ToString().ToLowerInvariant() -ne $Protocol -or
            $actualFromPort -ne $FromPort -or
            $actualToPort -ne $ToPort -or
            $actualCidrs.Count -ne 1 -or
            $actualCidrs[0] -ne $Cidr
        ) {
            $operation = Invoke-YcJson @(
                "vpc", "security-group", "update-rules",
                "--id", $SecurityGroup.id,
                "--delete-rule-id", $rule.id,
                "--add-rule", $ruleSpec,
                "--async",
                "--format", "json"
            )
            $script:OperationIds.Add($operation.id)
            Wait-YcOperation -OperationId $operation.id | Out-Null
            return Invoke-YcJson @(
                "vpc", "security-group", "get", $SecurityGroup.id, "--format", "json"
            )
        }
        return $SecurityGroup
    }

    $operation = Invoke-YcJson @(
        "vpc", "security-group", "update-rules",
        "--id", $SecurityGroup.id,
        "--add-rule", $ruleSpec,
        "--async",
        "--format", "json"
    )
    $script:OperationIds.Add($operation.id)
    Wait-YcOperation -OperationId $operation.id | Out-Null
    return Invoke-YcJson @("vpc", "security-group", "get", $SecurityGroup.id, "--format", "json")
}

function Assert-NoWorldOpenIngress {
    param([Parameter(Mandatory = $true)][object]$SecurityGroup)

    $rulesProperty = $SecurityGroup.PSObject.Properties["rules"]
    if ($null -eq $rulesProperty -or $null -eq $rulesProperty.Value) {
        return
    }
    foreach ($rule in @($rulesProperty.Value)) {
        if ($rule.direction.ToString().ToLowerInvariant() -ne "ingress") {
            continue
        }
        $cidrProperty = $rule.PSObject.Properties["cidr_blocks"]
        if (
            $null -ne $cidrProperty -and
            $null -ne $cidrProperty.Value -and
            @($cidrProperty.Value.v4_cidr_blocks) -contains "0.0.0.0/0"
        ) {
            throw "Security group '$($SecurityGroup.name)' has forbidden world-open ingress"
        }
    }
}

Assert-RestrictedIpv4Cidr -Cidr $ValidationCidr -ParameterName "ValidationCidr"
if ($AdminCidr) {
    Assert-RestrictedIpv4Cidr -Cidr $AdminCidr -ParameterName "AdminCidr"
}
Assert-SafeConfigValue -Value $ImageUri -Name "ImageUri" -Pattern (
    "^cr\.yandex/[a-z0-9]+/[a-z0-9._/-]+" +
    "(@sha256:[0-9a-f]{64}|:[0-9a-f]{40})$"
)
Assert-SafeConfigValue -Value $ClickHouseHost -Name "ClickHouseHost" -Pattern "^[A-Za-z0-9.-]+$"
Assert-SafeConfigValue -Value $LockboxSecretId -Name "LockboxSecretId" -Pattern "^[a-z0-9]+$"
Assert-SafeConfigValue -Value $LockboxVersionId -Name "LockboxVersionId" -Pattern "^[a-z0-9]+$"
Assert-SafeConfigValue -Value $LockboxKey -Name "LockboxKey" -Pattern "^[A-Za-z0-9_.-]+$"

$configuredCloudId = (& yc config get cloud-id).Trim()
if ($LASTEXITCODE -ne 0) {
    throw "Unable to read the configured cloud ID"
}
$configuredFolderId = (& yc config get folder-id).Trim()
if ($LASTEXITCODE -ne 0) {
    throw "Unable to read the configured folder ID"
}
if ($configuredCloudId -ne $ExpectedCloudId -or $configuredFolderId -ne $ExpectedFolderId) {
    throw "Configured Yandex Cloud context does not match the expected cloud/folder"
}

$repositoryRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\.."))
$stateRoot = [IO.Path]::GetFullPath($StateDirectory)
if ($stateRoot.StartsWith($repositoryRoot, [StringComparison]::OrdinalIgnoreCase)) {
    throw "StateDirectory must be outside the Git repository"
}
New-Item -ItemType Directory -Path $stateRoot -Force | Out-Null

$networks = @(Invoke-YcJson @("vpc", "network", "list", "--folder-id", $ExpectedFolderId, "--format", "json"))
$network = Get-UniqueNamedResource -Resources $networks -Name $NetworkName -ResourceKind "network"
$subnets = @(Invoke-YcJson @("vpc", "subnet", "list", "--folder-id", $ExpectedFolderId, "--format", "json"))
$subnet = Get-UniqueNamedResource -Resources $subnets -Name $SubnetName -ResourceKind "subnet"
if ($subnet.network_id -ne $network.id -or $subnet.zone_id -ne $Zone) {
    throw "Subnet '$SubnetName' does not belong to the expected network and zone"
}
$subnetCidrs = @($subnet.v4_cidr_blocks)
if ($subnetCidrs.Count -ne 1) {
    throw "The application subnet must have exactly one IPv4 CIDR"
}

$serviceAccounts = @(
    Invoke-YcJson @("iam", "service-account", "list", "--folder-id", $ExpectedFolderId, "--format", "json")
)
$runtimeServiceAccount = Get-UniqueNamedResource `
    -Resources $serviceAccounts `
    -Name $RuntimeServiceAccountName `
    -ResourceKind "service account"
$registries = @(
    Invoke-YcJson @("container", "registry", "list", "--folder-id", $ExpectedFolderId, "--format", "json")
)
$registry = Get-UniqueNamedResource -Resources $registries -Name $RegistryName -ResourceKind "registry"
if (-not $ImageUri.StartsWith("cr.yandex/$($registry.id)/", [StringComparison]::Ordinal)) {
    throw "ImageUri does not belong to registry '$RegistryName'"
}

$clusters = @(
    Invoke-YcJson @(
        "managed-clickhouse", "cluster", "list",
        "--folder-id", $ExpectedFolderId,
        "--format", "json"
    )
)
$clickHouseCluster = Get-UniqueNamedResource `
    -Resources $clusters `
    -Name $ClickHouseClusterName `
    -ResourceKind "ClickHouse cluster"
if ($clickHouseCluster.status -ne "RUNNING" -or $clickHouseCluster.health -ne "ALIVE") {
    throw "ClickHouse cluster '$ClickHouseClusterName' is not RUNNING/ALIVE"
}
if ($clickHouseCluster.network_id -ne $network.id) {
    throw "ClickHouse cluster belongs to a different network"
}
$clickHouseHosts = @(
    Invoke-YcJson @(
        "managed-clickhouse", "hosts", "list",
        "--cluster-id", $clickHouseCluster.id,
        "--format", "json"
    )
)
if (@($clickHouseHosts | Where-Object { $_.assign_public_ip }).Count -ne 0) {
    throw "ClickHouse hosts must have public access disabled"
}
if (@($clickHouseHosts | Where-Object { $_.name -eq $ClickHouseHost }).Count -ne 1) {
    throw "ClickHouseHost must identify exactly one host on '$ClickHouseClusterName'"
}

$securityGroups = @(
    Invoke-YcJson @("vpc", "security-group", "list", "--folder-id", $ExpectedFolderId, "--format", "json")
)
$clickHouseSecurityGroup = Get-UniqueNamedResource `
    -Resources $securityGroups `
    -Name $ClickHouseSecurityGroupName `
    -ResourceKind "ClickHouse security group"
if ($clickHouseSecurityGroup.network_id -ne $network.id) {
    throw "ClickHouse security group belongs to a different network"
}
if (@($clickHouseCluster.security_group_ids) -notcontains $clickHouseSecurityGroup.id) {
    throw "ClickHouse security group is not attached to '$ClickHouseClusterName'"
}
$vmSecurityGroup = Get-UniqueNamedResource `
    -Resources $securityGroups `
    -Name $VmSecurityGroupName `
    -ResourceKind "VM security group" `
    -AllowMissing
if ($null -ne $vmSecurityGroup) {
    Assert-NoWorldOpenIngress -SecurityGroup $vmSecurityGroup
}

$instances = @(
    Invoke-YcJson @("compute", "instance", "list", "--folder-id", $ExpectedFolderId, "--format", "json")
)
$vmMatches = @($instances | Where-Object { $_.name -eq $VmName })
if ($vmMatches.Count -gt 1) {
    throw "Refusing to continue: duplicate VMs named '$VmName' exist"
}
$existingVm = if ($vmMatches.Count -eq 1) { $vmMatches[0] } else { $null }
$createdVm = $false
if ($null -ne $existingVm) {
    if ($null -eq $vmSecurityGroup) {
        throw "Existing VM cannot be reused because '$VmSecurityGroupName' is missing"
    }
    if (@($existingVm.network_interfaces).Count -ne 1) {
        throw "Existing VM must have exactly one network interface"
    }
    $existingVmSubnetId = $existingVm.network_interfaces[0].subnet_id
    $existingVmSecurityGroupIds = @($existingVm.network_interfaces[0].security_group_ids)
    if (
        $existingVm.zone_id -ne $Zone -or
        $existingVm.platform_id -ne "standard-v3" -or
        [int]$existingVm.resources.cores -ne $Cores -or
        [int64]$existingVm.resources.memory -ne ([int64]$MemoryGiB * 1GB) -or
        [int]$existingVm.resources.core_fraction -ne $CoreFraction -or
        $existingVm.service_account_id -ne $runtimeServiceAccount.id -or
        $existingVmSubnetId -ne $subnet.id -or
        $existingVmSecurityGroupIds -notcontains $vmSecurityGroup.id
    ) {
        throw "Existing VM differs from the required network/service-account contract"
    }
    if ($existingVm.status -ne "RUNNING") {
        throw "Existing VM must be RUNNING before security rules are reconciled"
    }
    $existingPrimaryAddress = $existingVm.network_interfaces[0].primary_v4_address
    $existingNatProperty = $existingPrimaryAddress.PSObject.Properties["one_to_one_nat"]
    if (
        $null -eq $existingNatProperty -or
        $null -eq $existingNatProperty.Value -or
        [string]::IsNullOrWhiteSpace([string]$existingNatProperty.Value.address)
    ) {
        throw "Existing VM lacks the required temporary validation public IPv4 address"
    }
}

$runtimeConfig = @(
    "WB_IMAGE_URI=$ImageUri"
    "WB_LOCKBOX_SECRET_ID=$LockboxSecretId"
    "WB_LOCKBOX_VERSION_ID=$LockboxVersionId"
    "WB_LOCKBOX_KEY=$LockboxKey"
    "CLICKHOUSE_HOST=$ClickHouseHost"
    "CLICKHOUSE_USER=wb_tool_api_v2"
) -join "`n"
$runtimeConfig += "`n"

$templatePath = Join-Path $repositoryRoot "deploy\vm\cloud-init.yaml.tpl"
$bootstrapPath = Join-Path $repositoryRoot "deploy\vm\bootstrap.sh"
$servicePath = Join-Path $repositoryRoot "deploy\vm\wb-tool-api.service"
$cloudInit = [IO.File]::ReadAllText($templatePath)
$cloudInit = $cloudInit.Replace(
    "__BOOTSTRAP_BASE64__",
    [Convert]::ToBase64String([IO.File]::ReadAllBytes($bootstrapPath))
)
$cloudInit = $cloudInit.Replace(
    "__SERVICE_BASE64__",
    [Convert]::ToBase64String([IO.File]::ReadAllBytes($servicePath))
)
$cloudInit = $cloudInit.Replace(
    "__RUNTIME_CONFIG_BASE64__",
    [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($runtimeConfig))
)
if ($cloudInit -match "__[A-Z0-9_]+__") {
    throw "Generated cloud-init still contains unresolved placeholders"
}
$cloudInitPath = Join-Path $stateRoot "cloud-init.yaml"
[IO.File]::WriteAllText($cloudInitPath, $cloudInit, [Text.UTF8Encoding]::new($false))

$plan = [ordered]@{
    vm_name = $VmName
    existing_vm = ($null -ne $existingVm)
    zone = $Zone
    platform = "standard-v3"
    cores = $Cores
    memory_gib = $MemoryGiB
    core_fraction_percent = $CoreFraction
    boot_disk_gib = $BootDiskGiB
    boot_disk_type = "network-hdd"
    preemptible = $false
    temporary_public_ipv4 = $true
    validation_cidr = $ValidationCidr
    admin_cidr = if ($AdminCidr) { $AdminCidr } else { $null }
    future_api_gateway_cidr = "198.19.0.0/16"
    clickhouse_source_cidr = $subnetCidrs[0]
    immutable_image = $ImageUri
    generated_cloud_init = $cloudInitPath
    billable_resources_if_created = @(
        "standard-v3 VM compute"
        "$BootDiskGiB GiB network-hdd"
        "temporary public IPv4"
        "outbound internet traffic"
    )
}
Write-Host "Planned billable resources and deployment configuration:"
$plan | ConvertTo-Json -Depth 5

if ($PlanOnly) {
    Write-Host "PlanOnly specified; no Yandex Cloud mutation was attempted."
    return
}

if ($null -eq $vmSecurityGroup) {
    $operation = Invoke-YcJson @(
        "vpc", "security-group", "create",
        "--folder-id", $ExpectedFolderId,
        "--name", $VmSecurityGroupName,
        "--description", "Restricted WB Tool API VM access",
        "--network-id", $network.id,
        "--async",
        "--format", "json"
    )
    $script:OperationIds.Add($operation.id)
    Wait-YcOperation -OperationId $operation.id | Out-Null
    $securityGroups = @(
        Invoke-YcJson @(
            "vpc", "security-group", "list",
            "--folder-id", $ExpectedFolderId,
            "--format", "json"
        )
    )
    $vmSecurityGroup = Get-UniqueNamedResource `
        -Resources $securityGroups `
        -Name $VmSecurityGroupName `
        -ResourceKind "VM security group"
}
if ($vmSecurityGroup.network_id -ne $network.id) {
    throw "VM security group belongs to a different network"
}
Assert-NoWorldOpenIngress -SecurityGroup $vmSecurityGroup

$vmSecurityGroup = Ensure-SecurityGroupRule `
    -SecurityGroup $vmSecurityGroup `
    -Description "allow-all-egress" `
    -Direction egress `
    -Protocol any `
    -Cidr "0.0.0.0/0"
$vmSecurityGroup = Ensure-SecurityGroupRule `
    -SecurityGroup $vmSecurityGroup `
    -Description "restricted-validation-8000" `
    -Direction ingress `
    -Protocol tcp `
    -FromPort 8000 `
    -ToPort 8000 `
    -Cidr $ValidationCidr
$vmSecurityGroup = Ensure-SecurityGroupRule `
    -SecurityGroup $vmSecurityGroup `
    -Description "future-api-gateway-8000" `
    -Direction ingress `
    -Protocol tcp `
    -FromPort 8000 `
    -ToPort 8000 `
    -Cidr "198.19.0.0/16"
if ($AdminCidr) {
    $vmSecurityGroup = Ensure-SecurityGroupRule `
        -SecurityGroup $vmSecurityGroup `
        -Description "restricted-admin-ssh" `
        -Direction ingress `
        -Protocol tcp `
        -FromPort 22 `
        -ToPort 22 `
        -Cidr $AdminCidr
}
$clickHouseSecurityGroup = Ensure-SecurityGroupRule `
    -SecurityGroup $clickHouseSecurityGroup `
    -Description "wb-tool-api-vm-clickhouse-8123" `
    -Direction ingress `
    -Protocol tcp `
    -FromPort 8123 `
    -ToPort 8123 `
    -Cidr $subnetCidrs[0]

if ($null -eq $existingVm) {
    $osImage = Invoke-YcJson @(
        "compute", "image", "get-latest-from-family",
        $UbuntuImageFamily,
        "--folder-id", "standard-images",
        "--format", "json"
    )
    $operation = Invoke-YcJson @(
        "compute", "instance", "create",
        "--folder-id", $ExpectedFolderId,
        "--name", $VmName,
        "--description", "WB Insight Tool API single-VM backend",
        "--zone", $Zone,
        "--platform", "standard-v3",
        "--cores", $Cores.ToString(),
        "--memory", "${MemoryGiB}GB",
        "--core-fraction", $CoreFraction.ToString(),
        "--create-boot-disk", (
            "image-id=$($osImage.id),type=network-hdd,size=$BootDiskGiB,auto-delete=true"
        ),
        "--network-interface", (
            "subnet-id=$($subnet.id),nat-ip-version=ipv4," +
            "security-group-ids=$($vmSecurityGroup.id)"
        ),
        "--service-account-id", $runtimeServiceAccount.id,
        "--metadata-from-file", "user-data=$cloudInitPath",
        "--metadata-options", (
            "gce-http-endpoint=enabled,gce-http-token=enabled," +
            "aws-v1-http-endpoint=disabled,aws-v1-http-token=disabled," +
            "aws-v2-http-endpoint=disabled,aws-v2-http-token=disabled"
        ),
        "--async",
        "--format", "json"
    )
    $script:OperationIds.Add($operation.id)
    Wait-YcOperation -OperationId $operation.id | Out-Null
    $existingVm = Invoke-YcJson @("compute", "instance", "get", $VmName, "--format", "json")
    $createdVm = $true
} else {
    Write-Warning (
        "Existing VM reused. Cloud-init is first-boot configuration and was not replayed; " +
        "validate the installed service and image separately."
    )
}

if ($existingVm.status -ne "RUNNING") {
    throw "VM '$VmName' is not RUNNING"
}
$primaryAddress = $existingVm.network_interfaces[0].primary_v4_address
$natProperty = $primaryAddress.PSObject.Properties["one_to_one_nat"]
if (
    $null -eq $natProperty -or
    $null -eq $natProperty.Value -or
    [string]::IsNullOrWhiteSpace([string]$natProperty.Value.address)
) {
    throw "VM '$VmName' does not have the temporary validation public IPv4 address"
}

$state = [ordered]@{
    generated_at_utc = [DateTime]::UtcNow.ToString("o")
    cloud_id = $ExpectedCloudId
    folder_id = $ExpectedFolderId
    vm = [ordered]@{
        id = $existingVm.id
        name = $existingVm.name
        status = $existingVm.status
        zone = $existingVm.zone_id
        private_ip = $existingVm.network_interfaces[0].primary_v4_address.address
        public_ip = $natProperty.Value.address
        security_group_id = $vmSecurityGroup.id
    }
    network_id = $network.id
    subnet_id = $subnet.id
    service_account_id = $runtimeServiceAccount.id
    registry_id = $registry.id
    clickhouse_cluster_id = $clickHouseCluster.id
    clickhouse_security_group_id = $clickHouseSecurityGroup.id
    lockbox_reference = [ordered]@{
        secret_id = $LockboxSecretId
        version_id = $LockboxVersionId
        key = $LockboxKey
    }
    requested_immutable_image = $ImageUri
    cloud_init_applied = $createdVm
    generated_cloud_init_sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $cloudInitPath).Hash
    operation_ids = @($script:OperationIds)
}
$statePath = Join-Path $stateRoot "vm-state.json"
$state | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $statePath -Encoding utf8
Write-Host "Deployment state written outside Git: $statePath"
