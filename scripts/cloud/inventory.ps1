[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ExpectedCloudId,

    [Parameter(Mandatory = $true)]
    [string]$ExpectedFolderId,

    [string]$NetworkName = "wb-insight-net",
    [string]$SubnetName = "wb-insight-a",
    [string]$VmName = "wb-tool-api-vm",
    [string]$VmSecurityGroupName = "wb-tool-api-vm-sg",
    [string]$ClickHouseClusterName = "wb-insight-ch-dev-v2",
    [string]$ClickHouseSecurityGroupName = "wb-insight-clickhouse-sg",
    [string]$RegistryName = "wb-insight-registry",
    [string]$RuntimeServiceAccountName = "wb-tool-api-runtime"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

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

function Select-Named {
    param(
        [Parameter(Mandatory = $true)][object[]]$Resources,
        [Parameter(Mandatory = $true)][string]$Name
    )

    return @($Resources | Where-Object { $null -ne $_ -and $_.name -eq $Name })
}

function Get-OptionalPropertyValue {
    param(
        [Parameter(Mandatory = $true)][object]$Object,
        [Parameter(Mandatory = $true)][string]$Name
    )

    $property = $Object.PSObject.Properties[$Name]
    if ($null -eq $property) {
        return $null
    }
    return $property.Value
}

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

$networks = @(Invoke-YcJson @("vpc", "network", "list", "--folder-id", $ExpectedFolderId, "--format", "json"))
$subnets = @(Invoke-YcJson @("vpc", "subnet", "list", "--folder-id", $ExpectedFolderId, "--format", "json"))
$securityGroups = @(
    Invoke-YcJson @("vpc", "security-group", "list", "--folder-id", $ExpectedFolderId, "--format", "json")
)
$instances = @(
    Invoke-YcJson @("compute", "instance", "list", "--folder-id", $ExpectedFolderId, "--format", "json")
)
$clusters = @(
    Invoke-YcJson @(
        "managed-clickhouse", "cluster", "list",
        "--folder-id", $ExpectedFolderId,
        "--format", "json"
    )
)
$registries = @(
    Invoke-YcJson @("container", "registry", "list", "--folder-id", $ExpectedFolderId, "--format", "json")
)
$serviceAccounts = @(
    Invoke-YcJson @("iam", "service-account", "list", "--folder-id", $ExpectedFolderId, "--format", "json")
)

$vmMatches = Select-Named -Resources $instances -Name $VmName
$vmInventory = @(
    $vmMatches | ForEach-Object {
        [ordered]@{
            id = $_.id
            name = $_.name
            status = $_.status
            zone = $_.zone_id
            platform = $_.platform_id
            cores = $_.resources.cores
            memory_bytes = $_.resources.memory
            core_fraction = $_.resources.core_fraction
            service_account_id = $_.service_account_id
            subnet_id = $_.network_interfaces[0].subnet_id
            private_ip = $_.network_interfaces[0].primary_v4_address.address
            public_ip = $_.network_interfaces[0].primary_v4_address.one_to_one_nat.address
            security_group_ids = @($_.network_interfaces[0].security_group_ids)
        }
    }
)

$clusterMatches = Select-Named -Resources $clusters -Name $ClickHouseClusterName
$clusterInventory = @()
foreach ($cluster in $clusterMatches) {
    $clusterHosts = @(
        Invoke-YcJson @(
            "managed-clickhouse", "hosts", "list",
            "--cluster-id", $cluster.id,
            "--format", "json"
        )
    )
    $clusterInventory += [ordered]@{
        id = $cluster.id
        name = $cluster.name
        status = $cluster.status
        health = $cluster.health
        network_id = $cluster.network_id
        security_group_ids = @($cluster.security_group_ids)
        hosts = @(
            $clusterHosts | ForEach-Object {
                [ordered]@{
                    name = $_.name
                    zone = $_.zone_id
                    health = $_.health
                    subnet_id = $_.subnet_id
                    assign_public_ip = [bool]$_.assign_public_ip
                    public_ip = Get-OptionalPropertyValue -Object $_ -Name "public_ip"
                }
            }
        )
    }
}

$inventory = [ordered]@{
    inspected_at_utc = [DateTime]::UtcNow.ToString("o")
    cloud_id = $configuredCloudId
    folder_id = $configuredFolderId
    network = @(Select-Named -Resources $networks -Name $NetworkName)
    subnet = @(Select-Named -Resources $subnets -Name $SubnetName)
    vm = $vmInventory
    vm_security_group = @(
        Select-Named -Resources $securityGroups -Name $VmSecurityGroupName
    )
    clickhouse = $clusterInventory
    clickhouse_security_group = @(
        Select-Named -Resources $securityGroups -Name $ClickHouseSecurityGroupName
    )
    registry = @(Select-Named -Resources $registries -Name $RegistryName)
    runtime_service_account = @(
        Select-Named -Resources $serviceAccounts -Name $RuntimeServiceAccountName
    )
}

$inventory | ConvertTo-Json -Depth 12
