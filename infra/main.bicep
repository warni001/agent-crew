// Agent Crew — Azure infrastructure.
//
// Deploys into an existing resource group (see deploy.sh, which creates
// the group first — the Contributor role assignment for the deploy
// service principal needs the group to exist):
//   Key Vault (RBAC, purge protection) — holds the crew's GitHub token,
//     added by deploy.sh after the vault exists. No secrets are committed
//     here or in the template.
//   Two Azure AI Foundry accounts (AIServices, S0), one per model family,
//     because the families do not share a region:
//     - GPT account in the resource-group region: gpt-5.4-mini, Data
//       Zone Standard, version 2026-03-17 (200K TPM Data Zone, verified
//       live Nov 27), plus gpt-6.2-sol, Global Standard, version
//       2026-11-17 (1M TPM pool, verified live Nov 27 — subscription
//       allocation, not the deployment ceiling; the trial deployment
//       provisioned and answered the same day; the 0 TPM reading from
//       Nov 26-27 is stale), plus gpt-6.2-astra, Global Standard,
//       version 2026-11-17 (verified in the westus3 model catalog
//       Dec 10, 2026; not a crew role — deployed for one-off reviews).
//       All four crew roles run on Sol; mini stays deployed as the
//       fallback and for mini-chat.
//     - Claude account in eastus2: claude-sonnet-5-5, Global Standard.
//       Verified against the Claude on Foundry starter kit: eastus2 hosts
//       all three Claude families.
//   Container Apps environment + one container app (minReplicas 0 —
//     it scales to zero and wakes on a webhook delivery) that runs
//     the crew. It starts on a public placeholder image; the crew's
//     own image now ships from GHCR (see README).
//   Log Analytics workspace for Container Apps.
//   Storage account (Hot, LRS) holding the run ledger in the
//     CrewLedgerEvents table, so a deploy restart no longer wipes
//     it. The container app's identity gets Storage Table Data
//     Contributor on the table; the deploy SP gets Table Data
//     Reader. The table URL reaches the app as
//     CREW_LEDGER_TABLE_URL. Cost is fractions of a cent at this
//     scale (kilobytes, a handful of writes per task).
//   Managed identities: the container app's SystemAssigned identity is
//     the receiver's identity — it reads only its two vault secrets
//     (the crew GitHub token and the webhook secret), writes the
//     ledger Table, and starts the work Job. It holds no model access
//     and no reviewer credential; those stay with the work Job's
//     identity, which is the crew's full runtime identity.
//
// Crew limits stop agent work in code; there is no kill switch or
// automatic resource-group deletion.
//
// Every model name and version below was checked against a real source
// (see README for the list). Nothing here is guessed. Quota is the
// likeliest blocker at deploy time: a model deployment fails if the
// subscription has no TPM quota for that model in that region. Pass
// deployModels=false to deploy the infrastructure without the model
// deployments, get quota, then re-run. deployMini/deploySol/
// deployLuna/deployAstra skip one GPT deployment each (deploy.sh
// passes them when that model already matches the template); Sonnet
// has no per-model toggle and follows deployModels only.

targetScope = 'resourceGroup'

@description('Base name for resources; a unique suffix is appended where global uniqueness is required.')
param baseName string = 'agent-crew'

@description('Azure region for the resource group and most resources.')
param location string = resourceGroup().location

@description('Azure region for the Claude Foundry account. eastus2 hosts all three Claude families, so the families live in different regions; the GPT account stays in westus3, where its quota was verified.')
param claudeLocation string = 'eastus2'

@description('Set false to deploy the infrastructure without model deployments (use when TPM quota is not granted yet), then re-run with true.')
param deployModels bool = true

@description('Set false to skip the gpt-5.4-mini deployment while deploying the other models (deploy.sh passes this when mini already matches the template). deployModels still gates all model deployments.')
param deployMini bool = true

@description('Set false to skip the gpt-6.2-sol deployment while deploying the other models (deploy.sh passes this when Sol already matches the template). deployModels still gates all model deployments.')
param deploySol bool = true

@description('Set false to skip the gpt-6-luna deployment while deploying the other models (deploy.sh passes this when Luna already matches the template). deployModels still gates all model deployments.')
param deployLuna bool = true

@description('Set false to skip the gpt-6.2-astra deployment while deploying the other models (deploy.sh passes this when Astra already matches the template). deployModels still gates all model deployments.')
param deployAstra bool = true

@description('Data Zone Standard capacity (thousands of TPM) for the gpt-5.4-mini deployment.')
param gptMiniCapacity int = 10

@description('Global Standard capacity (thousands of TPM) for the gpt-6.2-sol deployment. The bicepparam default is the live capacity (500, raised by CLI Nov 28).')
param gptSolCapacity int = 10

@description('Global Standard capacity (thousands of TPM) for the gpt-6-luna deployment. The bicepparam default is 500, mirroring Sol: the Luna pool is 1M TPM (portal, Dec 5, 2026) and Sol\'s old 100K cap was the bottleneck behind 44.51% rate limiting, not the pool.')
param gptLunaCapacity int = 10

@description('Global Standard capacity (thousands of TPM) for the gpt-6.2-astra deployment. The bicepparam default is 500, mirroring Sol and Luna. Not a crew role — deployed for one-off reviews.')
param gptAstraCapacity int = 10

@description('Global Standard capacity (thousands of TPM) for the Sonnet deployment.')
param claudeCapacity int = 10

@description('Claude model version. Default 1 matches the Claude on Foundry starter kit. The portal model card lists the hosting option per version: if version 1 lands the Anthropic-hosted variant instead of the Azure-hosted one, redeploy with 2.')
param claudeModelVersion string = '1'

@description('Deployment name for the reviewer role (env CREW_MODEL_REVIEWER).')
param crewModelReviewer string = 'gpt-6-2-sol'

@description('Deployment name for the audit turn (env CREW_MODEL_AUDITOR). Empty means the auditor follows the reviewer (crew/config.py).')
param crewModelAuditor string = ''

@description('Responses API reasoning effort for the reviewer (env CREW_MODEL_REVIEWER_EFFORT: none/low/medium/high/xhigh/max). Empty means no reasoning option.')
param crewModelReviewerEffort string = ''

@description('Responses API reasoning effort for the audit turn (env CREW_MODEL_AUDITOR_EFFORT). Empty means the auditor follows the reviewer.')
param crewModelAuditorEffort string = ''

@description('Organization name sent to Anthropic as the marketplace attestation for Claude. Empty means the Claude deployment is skipped (warn-and-skip): the attestation has to name the real organization, and there is no default to invent.')
param claudeOrganizationName string = ''

@description('Country code sent to Anthropic as the marketplace attestation for Claude.')
param claudeCountryCode string = 'US'

@description('Industry sent to Anthropic as the marketplace attestation for Claude.')
param claudeIndustry string = 'technology'

@description('Object ID of the deploy service principal (github-agent-crew-deploy). When set, it gets Storage Table Data Reader on the CrewLedgerEvents table, so the deploy workflow can read the run ledger for the post-deploy health watch (scripts/rollback_watch.py). It also gets the legacy Storage Blob Data Reader on the ledger storage account, unused since the Table cutover (Nov 30, 2026). Empty means no assignment is created — grant the role once with az role assignment create instead.')
param deployServicePrincipalId string = ''

@description('Container image for the crew app. Default is the public placeholder (bootstrap only); deploy.sh passes the sha-tagged crew image so a re-run keeps the crew running instead of restoring the placeholder.')
param containerImage string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'

@description('Revision suffix for the crew app. Empty means Azure generates the revision name; set it to name the revision.')
param containerRevisionSuffix string = ''

@description('Cron for the liveness Job (crew --liveness): the sparse run that restarts a batch whose execution died. Cadence is set at review — this default (every 30 minutes) is the value to confirm, not a measured need.')
param livenessCron string = '*/30 * * * *'

var suffix = uniqueString(resourceGroup().id)
var vaultName = 'kv-${replace(baseName, '-', '')}-${take(suffix, 8)}'
var gptAccountName = 'foundry-gpt-${take(suffix, 8)}'
var gptProjectName = 'crew'
// The project endpoint is set on the container app; crew/config.py
// derives the classic Azure OpenAI chat endpoint from it (or from the
// Cognitive Services account endpoint) when AZURE_OPENAI_ENDPOINT is
// unset. Chat calls go to the classic endpoint, not this one — the
// project endpoint returns hollow 200s (proven live Nov 19).
var gptProjectEndpoint = 'https://${gptAccountName}.services.ai.azure.com/api/projects/${gptProjectName}'
var claudeAccountName = 'foundry-claude-${take(suffix, 8)}'
var logAnalyticsName = 'log-${baseName}'
var containerEnvName = 'cae-${baseName}'
var containerAppName = 'ca-${baseName}'
var crewJobName = 'ca-${baseName}-job'
var livenessJobName = 'ca-${baseName}-liveness'
var smokeJobName = 'ca-${baseName}-smoke'
var sandboxJobName = 'ca-${baseName}-sandbox'
var mailboxName = 'sandbox'

@description('GitHub App ID, or empty to leave sandbox credentials unconfigured.')
param githubAppId string = ''
@description('GitHub App installation ID for this repo.')
param githubAppInstallationId string = ''
var configureSandbox = !empty(githubAppId) && !empty(githubAppInstallationId)
var storageAccountName = 'st${replace(baseName, '-', '')}${take(suffix, 8)}'
var ledgerBlobUrl = 'https://${storageAccountName}.blob.${environment().suffixes.storage}/ledger/crew-ledger.jsonl'
var ledgerTableName = 'CrewLedgerEvents'
var ledgerTableUrl = 'https://${storageAccountName}.table.${environment().suffixes.storage}/${ledgerTableName}'
var tableContributor = '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'
var tableReader = '76199698-9eea-4c19-bc75-cec21354c6b6'

// Built-in role definition IDs.
var keyVaultSecretsUserRoleId = '4633458b-17de-408a-b874-0445c86b69e6'
var cognitiveServicesUserRoleId = 'a97b65f3-24c7-4388-baec-2e87135dc908'
var contributorRoleId = 'b24988ac-6180-42a0-ab88-20f7382dd24c'
var storageBlobDataContributorRoleId = 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'

// Key Vault: RBAC authorization, purge protection on. No secrets are
// created by this template; deploy.sh stores the GitHub token after
// the vault exists.
resource vault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: vaultName
  location: location
  properties: {
    tenantId: subscription().tenantId
    sku: {
      family: 'A'
      name: 'standard'
    }
    enableRbacAuthorization: true
    enablePurgeProtection: true
    enabledForDeployment: false
    enabledForTemplateDeployment: false
    enabledForDiskEncryption: false
  }
}

resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: logAnalyticsName
  location: location
  properties: {
    sku: {
      name: 'PerGB2018'
    }
    retentionInDays: 30
  }
}

// Foundry account for the GPT models. Kind AIServices, SKU S0, shape
// copied from the Claude on Foundry starter kit (same resource family).
resource gptAccount 'Microsoft.CognitiveServices/accounts@2025-10-01-preview' = {
  name: gptAccountName
  location: location
  kind: 'AIServices'
  sku: {
    name: 'S0'
  }
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    customSubDomainName: gptAccountName
    allowProjectManagement: true
    publicNetworkAccess: 'Enabled'
    disableLocalAuth: false
  }
}

// Diagnostic settings mirror the hand-wired live setting
// (foundry-to-loganalytics, created Nov 29): Foundry request logs go to
// the workspace so attempts — including 429s, which consume no tokens
// and so never appear in usage — are queryable per attempt. Same name
// and same three categories so deploy.sh adopts the live setting
// instead of creating a second one. Trace / ManagedNetworkEvent stay
// off; metrics stay off (the 429 rate is already a platform metric).
resource gptDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'foundry-to-loganalytics'
  scope: gptAccount
  properties: {
    workspaceId: logAnalytics.id
    logs: [
      {
        category: 'Audit'
        enabled: true
      }
      {
        category: 'RequestResponse'
        enabled: true
      }
      {
        category: 'AzureOpenAIRequestUsage'
        enabled: true
      }
    ]
    metrics: [
      {
        category: 'AllMetrics'
        enabled: false
      }
    ]
  }
}

resource gptProject 'Microsoft.CognitiveServices/accounts/projects@2025-10-01-preview' = {
  parent: gptAccount
  name: gptProjectName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {}
}

// Model name and version verified against the live model list
// (az cognitiveservices model list, westus3, Nov 27): gpt-5.4-mini,
// version 2026-03-17, DataZoneStandard in the SKU list. Mini stays
// deployed as the fallback (and for mini-chat); the crew runs on Sol.
resource miniDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-10-01-preview' = if (deployModels && deployMini) {
  parent: gptAccount
  name: 'gpt-5-4-mini'
  sku: {
    name: 'DataZoneStandard'
    capacity: gptMiniCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'gpt-5.4-mini'
      version: '2026-03-17'
    }
    versionUpgradeOption: 'OnceCurrentVersionExpired'
  }
  dependsOn: [
    gptProject
  ]
}

// gpt-6.2-sol, Global Standard, version 2026-11-17. Verified live
// Nov 27: the Foundry portal shows a 1M TPM shared pool on this
// subscription (subscription allocation, not the deployment ceiling —
// the deployment capacity is 500), and a trial deployment
// (gpt-6-2-sol-test, capacity 10) provisioned and answered the same
// day. All four crew roles run on this deployment (see crew/config.py
// defaults).
resource solDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-10-01-preview' = if (deployModels && deploySol) {
  parent: gptAccount
  name: 'gpt-6-2-sol'
  sku: {
    name: 'GlobalStandard'
    capacity: gptSolCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'gpt-6.2-sol'
      version: '2026-11-17'
    }
    versionUpgradeOption: 'OnceCurrentVersionExpired'
  }
  // Serial chain, not parallel: the Cognitive Services RP takes one
  // write at a time per parent account, so parallel PUTs race and the
  // losers fail with RequestConflict. Each GPT deployment waits for
  // the previous one, so one run installs all four in order.
  dependsOn: [
    miniDeployment
  ]
}

// gpt-6-luna, Global Standard, version 2026-09-22. Verified live
// Dec 5: the Foundry portal shows a 1M TPM shared pool on this
// subscription (0 allocated), and the deployment capacity is 500.
// The reviewer and auditor roles run on this deployment (see
// crew/config.py: CREW_MODEL_REVIEWER, CREW_MODEL_AUDITOR).
resource lunaDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-10-01-preview' = if (deployModels && deployLuna) {
  parent: gptAccount
  name: 'gpt-6-luna'
  sku: {
    name: 'GlobalStandard'
    capacity: gptLunaCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'gpt-6-luna'
      version: '2026-09-22'
    }
    versionUpgradeOption: 'OnceCurrentVersionExpired'
  }
  dependsOn: [
    solDeployment
  ]
}

// gpt-6.2-astra, Global Standard, version 2026-11-17. Verified in
// the westus3 model catalog Dec 10, 2026 (GenerallyAvailable).
// Not a crew role — deployed for one-off reviews. Subscription quota
// for Astra in westus3 could not be confirmed from the CLI
// (az cognitiveservices usage list returns empty; az quota list shows
// no Astra rows): if the subscription has no Astra quota, this
// deployment fails and the fallback is deployModels=false or a quota
// request.
resource astraDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-10-01-preview' = if (deployModels && deployAstra) {
  parent: gptAccount
  name: 'gpt-6-2-astra'
  sku: {
    name: 'GlobalStandard'
    capacity: gptAstraCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'gpt-6.2-astra'
      version: '2026-11-17'
    }
    versionUpgradeOption: 'OnceCurrentVersionExpired'
  }
  dependsOn: [
    lunaDeployment
  ]
}

// Foundry account for Claude. Separate account in eastus2 because the
// Claude families are hosted there (starter kit region matrix); the
// GPT account stays in westus3, where its quota was verified.
resource claudeAccount 'Microsoft.CognitiveServices/accounts@2025-10-01-preview' = {
  name: claudeAccountName
  location: claudeLocation
  kind: 'AIServices'
  sku: {
    name: 'S0'
  }
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    customSubDomainName: claudeAccountName
    allowProjectManagement: true
    publicNetworkAccess: 'Enabled'
    disableLocalAuth: false
  }
}

resource claudeProject 'Microsoft.CognitiveServices/accounts/projects@2025-10-01-preview' = {
  parent: claudeAccount
  name: 'crew'
  location: claudeLocation
  identity: {
    type: 'SystemAssigned'
  }
  properties: {}
}

// Model ID verified against the Claude on Foundry starter kit and the
// Anthropic Foundry guide: claude-sonnet-5-5, Global Standard only.
// The modelProviderData block is the marketplace attestation; the
// Cognitive Services RP uses it to auto-sign the Anthropic offer, so
// there is no manual click-through. Skipped when the organization name
// is empty — the attestation has to name the real organization.
// Note: Claude requires an Enterprise or MCA-E subscription per the
// Anthropic Commercial Terms linked from the starter kit. On any other
// subscription type this deployment is the most likely to fail; that
// is a subscription-eligibility question, not a template bug.
resource sonnetDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-10-01-preview' = if (deployModels && !empty(claudeOrganizationName)) {
  parent: claudeAccount
  name: 'claude-sonnet-5-5'
  sku: {
    name: 'GlobalStandard'
    capacity: claudeCapacity
  }
  properties: {
    model: {
      format: 'Anthropic'
      name: 'claude-sonnet-5-5'
      version: claudeModelVersion
    }
    modelProviderData: {
      organizationName: claudeOrganizationName
      countryCode: claudeCountryCode
      industry: claudeIndustry
    }
    versionUpgradeOption: 'OnceNewDefaultVersionAvailable'
    raiPolicyName: 'Microsoft.DefaultV2'
  }
  dependsOn: [
    claudeProject
  ]
}

// Storage account for the run ledger. The live ledger is the
// CrewLedgerEvents table; the `ledger` blob container holds only the
// frozen pre-cutover history (crew-ledger.jsonl, Nov 30, 2026).
// Hot tier, LRS — the ledger is kilobytes; there is no reason to pay
// for anything else. Public blob access is off; the crew reaches the
// table with Entra ID.
resource ledgerStorage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: storageAccountName
  location: location
  kind: 'StorageV2'
  sku: {
    name: 'Standard_LRS'
  }
  properties: {
    accessTier: 'Hot'
    allowBlobPublicAccess: false
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
  }
}

resource ledgerContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  name: '${ledgerStorage.name}/default/ledger'
  properties: {
    publicAccess: 'None'
  }
}

// Container Apps: the crew's runtime. The app is the webhook
// receiver (crew --receiver): ingress on, zero replicas when idle,
// woken by a delivery. It starts on a public placeholder image —
// the crew's own image now ships from GHCR, and public images pull
// anonymously, so no registry credentials are needed.
resource ledgerTable 'Microsoft.Storage/storageAccounts/tableServices/tables@2023-05-01' = {
  name: '${ledgerStorage.name}/default/${ledgerTableName}'
}

// credential is needed for the replacement image.
resource containerEnv 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: containerEnvName
  location: location
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logAnalytics.properties.customerId
        sharedKey: logAnalytics.listKeys().primarySharedKey
      }
    }
  }
}

// The environment's appLogsConfiguration already points at the
// workspace, yet the workspace returns zero ContainerAppConsoleLogs
// rows over 12h while the container emits console output live — the
// gap is ingestion-side, not a missing source. This diagnostic setting
// is the second channel into the same tables; after the next deploy.sh
// run, a real query decides whether it was the gap.
resource containerEnvDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'cae-to-loganalytics'
  scope: containerEnv
  properties: {
    workspaceId: logAnalytics.id
    logs: [
      {
        category: 'ContainerAppConsoleLogs'
        enabled: true
      }
      {
        category: 'ContainerAppSystemLogs'
        enabled: true
      }
    ]
    metrics: [
      {
        category: 'AllMetrics'
        enabled: false
      }
    ]
  }
}

resource crewApp 'Microsoft.App/containerApps@2024-03-01' = {
  name: containerAppName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    managedEnvironmentId: containerEnv.id
    configuration: {
      activeRevisionsMode: 'Single'
      // Ingress on: GitHub delivers webhooks to the receiver, and
      // the built-in HTTP scaler wakes the app from zero replicas
      // on a delivery. The receiver listens on targetPort 8080 —
      // port 80 is privileged and the container runs as non-root
      // appuser, so the receiver could never bind it (PermissionError
      // on every startup, crash loop, no healthy replica).
      ingress: {
        external: true
        targetPort: 8080
        transport: 'auto'
      }
      // The crew's GitHub token, read from the vault at runtime by the
      // app's own identity (Key Vault Secrets User, granted below).
      // No token value is ever in this template or in the image.
      secrets: [
        {
          name: 'githubtoken'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/foundry-agent-crew-gh-pat-repo'
          identity: 'system'
        }
        {
          // The GitHub webhook HMAC secret. deploy.sh ensures it
          // in the vault before this deployment runs (creating it
          // with openssl when absent); on a true first bootstrap
          // with no vault yet, re-run deploy.sh so its
          // pre-deployment step creates the secret first — this
          // deployment fails on the missing secret.
          name: 'webhooksecret'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/github-webhook-secret'
          identity: 'system'
        }
      ]
    }
    template: {
      revisionSuffix: empty(containerRevisionSuffix) ? null : containerRevisionSuffix
      containers: [
        {
          name: 'crew'
          image: containerImage
          // args, not command: the image entrypoint
          // (/app/entrypoint.sh) stays in place and execs this argv,
          // so the git setup still runs. command would replace the
          // entrypoint outright.
          args: [
            'python'
            '-m'
            'crew'
            '--receiver'
          ]
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: [
            {
              name: 'KEY_VAULT_URL'
              value: vault.properties.vaultUri
            }
            {
              name: 'FOUNDRY_GPT_ENDPOINT'
              value: gptAccount.properties.endpoint
            }
            {
              // The endpoint the crew actually uses: config prefers
              // FOUNDRY_PROJECT_ENDPOINT over the account endpoint.
              name: 'FOUNDRY_PROJECT_ENDPOINT'
              value: gptProjectEndpoint
            }
            {
              name: 'CREW_LEDGER_TABLE_URL'
              value: ledgerTableUrl
            }
            {
              name: 'FOUNDRY_CLAUDE_ENDPOINT'
              value: claudeAccount.properties.endpoint
            }
            {
              // The crew config reads GITHUB_TOKEN; the gh CLI reads
              // GH_TOKEN. Both come from the same vault secret.
              name: 'GITHUB_TOKEN'
              secretRef: 'githubtoken'
            }
            {
              name: 'GH_TOKEN'
              secretRef: 'githubtoken'
            }
            {
              // The webhook HMAC secret, from the vault. The
              // receiver refuses every delivery without it.
              name: 'CREW_WEBHOOK_SECRET'
              secretRef: 'webhooksecret'
            }
            {
              // The receiver port. 8080, not 80: the container
              // runs as non-root appuser and cannot bind a
              // privileged port. The ingress targetPort matches.
              name: 'CREW_RECEIVER_PORT'
              value: '8080'
            }
            {
              // Where the receiver starts the Job: the Job's name,
              // and the subscription and resource group it lives in.
              name: 'CREW_JOB_NAME'
              value: crewJobName
            }
            {
              name: 'CREW_AZURE_SUBSCRIPTION_ID'
              value: subscription().subscriptionId
            }
            {
              name: 'CREW_AZURE_RESOURCE_GROUP'
              value: resourceGroup().name
            }
          ]
        }
      ]
      scale: {
        minReplicas: 0
        maxReplicas: 1
        rules: [
          {
            // The built-in HTTP scaler: wake from zero on a delivery.
            // concurrentRequests 100 is the platform default, not a
            // tuned value — one replica handles the ack either way.
            name: 'http-scale'
            http: {
              metadata: {
                concurrentRequests: '100'
              }
            }
          }
        ]
      }
    }
  }
}

// The work Job: one execution per admitted batch (crew --run-batch).
// Manual trigger — the receiver and the liveness Job start it via
// the ARM Jobs API. Same image and env as the app (it runs the same
// task pipeline), minus the webhook secret, which only the receiver
// needs. Its own identity gets the same grants as the app's, plus
// Contributor on itself so a batch can hand off to the next Job.
resource crewJob 'Microsoft.App/jobs@2024-03-01' = {
  name: crewJobName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    environmentId: containerEnv.id
    configuration: {
      triggerType: 'Manual'
      manualTriggerConfig: {
        parallelism: 1
        replicaCompletionCount: 1
      }
      // replicaTimeout is required by the Jobs schema. 86400 is the
      // platform maximum, not a tuned limit: the per-task caps (59
      // minutes) are the real bound, and a batch of several tasks
      // must never be cut off by this ceiling first.
      replicaTimeout: 86400
      secrets: [
        {
          name: 'githubtoken'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/foundry-agent-crew-gh-pat-repo'
          identity: 'system'
        }
        {
          name: 'reviewergithubtoken'
          keyVaultUrl: '${vault.properties.vaultUri}secrets/ReviewerGitHubToken'
          identity: 'system'
        }
        ... (configureSandbox ? [
          {
            name: 'agent-crew-gh-private-app-key'
            keyVaultUrl: '${vault.properties.vaultUri}secrets/agent-crew-gh-private-app-key'
            identity: 'system'
          }
        ] : [])
      ]
    }
    template: {
      containers: [
        {
          name: 'crew'
          image: containerImage
          args: [
            'python'
            '-m'
            'crew'
            '--run-batch'
          ]
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: [
            {
              name: 'KEY_VAULT_URL'
              value: vault.properties.vaultUri
            }
            {
              name: 'FOUNDRY_GPT_ENDPOINT'
              value: gptAccount.properties.endpoint
            }
            {
              name: 'FOUNDRY_PROJECT_ENDPOINT'
              value: gptProjectEndpoint
            }
            {
              name: 'CREW_LEDGER_TABLE_URL'
              value: ledgerTableUrl
            }
            {
              name: 'FOUNDRY_CLAUDE_ENDPOINT'
              value: claudeAccount.properties.endpoint
            }
            {
              name: 'GITHUB_TOKEN'
              secretRef: 'githubtoken'
            }
            {
              name: 'GH_TOKEN'
              secretRef: 'githubtoken'
            }
            {
              name: 'REVIEWER_GITHUB_TOKEN'
              secretRef: 'reviewergithubtoken'
            }
            ... (configureSandbox ? [
              { name: 'CREW_SANDBOX_JOB_NAME', value: sandboxJobName }
              { name: 'CREW_SANDBOX_MAILBOX_URL', value: '${mailboxStorage.properties.primaryEndpoints.blob}${mailboxName}' }
              { name: 'CREW_GITHUB_APP_ID', value: githubAppId }
              { name: 'CREW_GITHUB_APP_INSTALLATION_ID', value: githubAppInstallationId }
              { name: 'CREW_GITHUB_APP_PRIVATE_KEY', secretRef: 'agent-crew-gh-private-app-key' }
            ] : [])
            {
              name: 'CREW_JOB_NAME'
              value: crewJobName
            }
            {
              name: 'CREW_AZURE_SUBSCRIPTION_ID'
              value: subscription().subscriptionId
            }
            {
              name: 'CREW_AZURE_RESOURCE_GROUP'
              value: resourceGroup().name
            }
            {
              name: 'CREW_MODEL_REVIEWER'
              value: crewModelReviewer
            }
            {
              name: 'CREW_MODEL_AUDITOR'
              value: crewModelAuditor
            }
            {
              name: 'CREW_MODEL_REVIEWER_EFFORT'
              value: crewModelReviewerEffort
            }
            {
              name: 'CREW_MODEL_AUDITOR_EFFORT'
              value: crewModelAuditorEffort
            }
          ]
        }
      ]
    }
  }
}

// Manual only: no identity, shared mounts, secrets or ingress. The batch
// supplies a SHA-pinned image and two per-execution Blob capabilities.
resource sandboxJob 'Microsoft.App/jobs@2024-03-01' = {
  name: sandboxJobName
  location: location
  properties: {
    environmentId: containerEnv.id
    configuration: {
      triggerType: 'Manual'
      manualTriggerConfig: {
        parallelism: 1
        replicaCompletionCount: 1
      }
      replicaRetryLimit: 0
      replicaTimeout: 3600
    }
    template: {
      containers: [
        {
          name: 'sandbox'
          image: containerImage
          command: [ 'false' ]
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
        }
      ]
    }
  }
}

resource sandboxJobAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(sandboxJob.id, crewJob.id, contributorRoleId)
  scope: sandboxJob
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', contributorRoleId)
    principalId: crewJob.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource mailboxStorage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: 'sb${take(suffix, 13)}'
  location: location
  kind: 'StorageV2'
  sku: {
    name: 'Standard_LRS'
  }
  properties: {
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
  }
}

resource mailbox 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  name: '${mailboxStorage.name}/default/${mailboxName}'
  properties: {
    publicAccess: 'None'
  }
}

// Account scope is required for user delegation; this account has no ledger.
resource mailboxAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(mailboxStorage.id, crewJob.id, storageBlobDataContributorRoleId)
  scope: mailboxStorage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', storageBlobDataContributorRoleId)
    principalId: crewJob.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

// The liveness Job: a sparse scheduled run (crew --liveness) that
// restarts a batch whose execution died. It touches only the Table
// and the Jobs API, so it carries no GitHub token, no reviewer token,
// and no model endpoint.
resource livenessJob 'Microsoft.App/jobs@2024-03-01' = {
  name: livenessJobName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    environmentId: containerEnv.id
    configuration: {
      triggerType: 'Schedule'
      scheduleTriggerConfig: {
        cronExpression: livenessCron
        parallelism: 1
        replicaCompletionCount: 1
      }
      // Same ceiling as the work Job: the liveness run is short, but
      // the schema requires the property and the maximum costs nothing.
      replicaTimeout: 86400
    }
    template: {
      containers: [
        {
          name: 'crew'
          image: containerImage
          args: [
            'python'
            '-m'
            'crew'
            '--liveness'
          ]
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: [
            {
              name: 'CREW_LEDGER_TABLE_URL'
              value: ledgerTableUrl
            }
            {
              name: 'CREW_JOB_NAME'
              value: crewJobName
            }
            {
              name: 'CREW_AZURE_SUBSCRIPTION_ID'
              value: subscription().subscriptionId
            }
            {
              name: 'CREW_AZURE_RESOURCE_GROUP'
              value: resourceGroup().name
            }
          ]
        }
      ]
    }
  }
}

// The smoke Job: a manual run (crew --smoke) that makes one token
// unit of work and writes a `smoke` ledger event. The deploy watch
// starts it against a new revision; a Succeeded execution plus a
// fresh smoke event is the proof the new image works. It needs the
// model endpoint and the Table, but no GitHub token and no Job
// start — it never touches those.
resource smokeJob 'Microsoft.App/jobs@2024-03-01' = {
  name: smokeJobName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    environmentId: containerEnv.id
    configuration: {
      triggerType: 'Manual'
      manualTriggerConfig: {
        parallelism: 1
        replicaCompletionCount: 1
      }
      // Same ceiling as the other Jobs: the schema requires the
      // property and the maximum costs nothing — a smoke run is
      // seconds.
      replicaTimeout: 86400
    }
    template: {
      containers: [
        {
          name: 'crew'
          image: containerImage
          args: [
            'python'
            '-m'
            'crew'
            '--smoke'
          ]
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: [
            {
              name: 'FOUNDRY_GPT_ENDPOINT'
              value: gptAccount.properties.endpoint
            }
            {
              name: 'FOUNDRY_PROJECT_ENDPOINT'
              value: gptProjectEndpoint
            }
            {
              name: 'CREW_LEDGER_TABLE_URL'
              value: ledgerTableUrl
            }
          ]
        }
      ]
    }
  }
}

// The container app is the receiver, and its SystemAssigned identity
// is the receiver's identity — not the crew's runtime identity.
// Least privilege, checked against what the receiver path actually
// does (crew/receiver.py, webhook.py, dispatch.py, jobs.py): admit
// a delivery to the ledger Table, verify the HMAC with the webhook
// secret, check the issue is open with the crew GitHub token, and
// start the work Job. It never calls a model and never posts a
// review, so it holds no Cognitive Services access and no reviewer
// credential. Its secret reads are scoped to the two secrets it
// references — the reviewer token stays readable only by the work
// Job's identity. Its Job-start grant is Contributor scoped to the
// work Job alone, the same shape as the liveness Job's start grant;
// the resource-group-wide Contributor it used to hold is gone.
// The two secrets, as existing resources so the assignments below
// can scope to them instead of the whole vault. deploy.sh ensures
// the webhook secret before the deployment runs; the crew token
// already lives in the vault (stored by deploy.sh's post-deployment
// step on the run that created it).
resource webhookSecret 'Microsoft.KeyVault/vaults/secrets@2023-07-01' existing = {
  parent: vault
  name: 'github-webhook-secret'
}

resource githubTokenSecret 'Microsoft.KeyVault/vaults/secrets@2023-07-01' existing = {
  parent: vault
  name: 'foundry-agent-crew-gh-pat-repo'
}

resource crewAppWebhookSecretAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(webhookSecret.id, crewApp.id, keyVaultSecretsUserRoleId)
  scope: webhookSecret
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', keyVaultSecretsUserRoleId)
    principalId: crewApp.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource crewAppGithubTokenSecretAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(githubTokenSecret.id, crewApp.id, keyVaultSecretsUserRoleId)
  scope: githubTokenSecret
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', keyVaultSecretsUserRoleId)
    principalId: crewApp.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource crewAppJobStartAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(crewJob.id, crewApp.id, contributorRoleId)
  scope: crewJob
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', contributorRoleId)
    principalId: crewApp.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

output keyVaultUrl string = vault.properties.vaultUri
output keyVaultName string = vault.name
output gptAccountName string = gptAccount.name
output gptEndpoint string = gptAccount.properties.endpoint
output gptProjectEndpoint string = gptProjectEndpoint
output claudeAccountName string = claudeAccount.name
resource crewTableAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(ledgerTable.id, crewApp.id, tableContributor)
  scope: ledgerTable
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', tableContributor)
    principalId: crewApp.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

// The work Job's identity: the crew's full runtime grants (Key Vault
// Secrets User on the whole vault, models on both Foundry accounts,
// Table), plus Contributor on the Job itself so a batch can hand off
// to the next Job. The receiver (app) holds Contributor on this Job
// too, so it can start it — that grant is scoped to this Job, not
// the resource group.
resource crewJobVaultAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(vault.id, crewJob.id, keyVaultSecretsUserRoleId)
  scope: vault
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', keyVaultSecretsUserRoleId)
    principalId: crewJob.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource crewJobGptAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(gptAccount.id, crewJob.id, cognitiveServicesUserRoleId)
  scope: gptAccount
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', cognitiveServicesUserRoleId)
    principalId: crewJob.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource crewJobTableAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(ledgerTable.id, crewJob.id, tableContributor)
  scope: ledgerTable
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', tableContributor)
    principalId: crewJob.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource crewJobSelfAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(crewJob.id, crewJob.id, contributorRoleId)
  scope: crewJob
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', contributorRoleId)
    principalId: crewJob.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

// The liveness Job's identity: Table access (it reads and resets
// dispatch state) and Contributor on the work Job (it starts it).
// No vault, no models, no GitHub — it never touches those.
resource livenessJobTableAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(ledgerTable.id, livenessJob.id, tableContributor)
  scope: ledgerTable
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', tableContributor)
    principalId: livenessJob.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource livenessJobStartAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(crewJob.id, livenessJob.id, contributorRoleId)
  scope: crewJob
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', contributorRoleId)
    principalId: livenessJob.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

// The smoke Job's identity: Table access (it writes the smoke
// event) and Cognitive Services User on the Foundry account (the
// one token unit of work). No vault, no GitHub, no Job start.
resource smokeJobTableAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(ledgerTable.id, smokeJob.id, tableContributor)
  scope: ledgerTable
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', tableContributor)
    principalId: smokeJob.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource smokeJobGptAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(gptAccount.id, smokeJob.id, cognitiveServicesUserRoleId)
  scope: gptAccount
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', cognitiveServicesUserRoleId)
    principalId: smokeJob.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource deployTableAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(deployServicePrincipalId)) {
  name: guid(ledgerTable.id, deployServicePrincipalId, tableReader)
  scope: ledgerTable
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', tableReader)
    principalId: deployServicePrincipalId
    principalType: 'ServicePrincipal'
  }
}

output claudeEndpoint string = claudeAccount.properties.endpoint
output containerAppName string = crewApp.name
output crewJobName string = crewJob.name
output livenessJobName string = livenessJob.name
output smokeJobName string = smokeJob.name
output ledgerStorageAccountName string = ledgerStorage.name
output ledgerBlobUrl string = ledgerBlobUrl
output ledgerTableUrl string = ledgerTableUrl
