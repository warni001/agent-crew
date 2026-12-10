// Parameter file for infra/main.bicep. Values come from the environment
// where they vary per deployer; the rest are the defaults for this
// project. deploy.sh sources a repo-root .env first (never committed),
// so CLAUDE_ORGANIZATION_NAME and friends can live there.

using './main.bicep'

param baseName = 'agent-crew'
param location = 'westus3'
param claudeLocation = 'eastus2'
param deployModels = true
// Model capacities (thousands of TPM) come from the environment (or a
// repo-root .env, sourced by deploy.sh): set a capacity there to keep it
// across re-runs — a capacity raised only live by CLI is reset by the
// next deploy run. GPT_SOL_CAPACITY default 500 is the live Sol capacity
// (raised Nov 28); GPT_MINI_CAPACITY default 200; CLAUDE_CAPACITY
// default 10; GPT_LUNA_CAPACITY default 500, mirroring Sol (the Luna
// pool is 1M TPM, portal Dec 5, 2026); GPT_ASTRA_CAPACITY default 500,
// mirroring Sol and Luna.
// readEnvironmentVariable only returns strings, so the defaults are
// string literals wrapped in int().
param gptMiniCapacity = int(readEnvironmentVariable('GPT_MINI_CAPACITY', '200'))
param gptSolCapacity = int(readEnvironmentVariable('GPT_SOL_CAPACITY', '500'))
param gptLunaCapacity = int(readEnvironmentVariable('GPT_LUNA_CAPACITY', '500'))
param gptAstraCapacity = int(readEnvironmentVariable('GPT_ASTRA_CAPACITY', '500'))
param claudeCapacity = int(readEnvironmentVariable('CLAUDE_CAPACITY', '10'))
param claudeModelVersion = '1'

// Role models and reasoning effort come from the environment the same
// way (deploy.sh sources a repo-root .env). Empty auditor/effort
// values mean "follow the reviewer" (crew/config.py); the unset-blanks
// handling in deploy.sh does not apply here — these are strings, and
// '' is a meaningful default, not a failed int() conversion.
param crewModelReviewer = readEnvironmentVariable('CREW_MODEL_REVIEWER', 'gpt-6-2-sol')
param crewModelAuditor = readEnvironmentVariable('CREW_MODEL_AUDITOR', '')
param crewModelReviewerEffort = readEnvironmentVariable('CREW_MODEL_REVIEWER_EFFORT', '')
param crewModelAuditorEffort = readEnvironmentVariable('CREW_MODEL_AUDITOR_EFFORT', '')

// deploy.sh supplies the verified commit image and a unique suffix.
// Without these inputs the placeholder image and no custom suffix apply.
param containerImage = readEnvironmentVariable('CREW_CONTAINER_IMAGE', 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest')
param containerRevisionSuffix = readEnvironmentVariable('CREW_CONTAINER_REVISION_SUFFIX', '')
param githubAppId = readEnvironmentVariable('CREW_GITHUB_APP_ID', '')
param githubAppInstallationId = readEnvironmentVariable('CREW_GITHUB_APP_INSTALLATION_ID', '')

// Empty means the Claude deployment is skipped (warn-and-skip). The
// attestation has to name the real organization — set
// CLAUDE_ORGANIZATION_NAME before deploying if Claude is wanted.
param claudeOrganizationName = readEnvironmentVariable('CLAUDE_ORGANIZATION_NAME', '')
param claudeCountryCode = readEnvironmentVariable('CLAUDE_COUNTRY_CODE', 'US')
param claudeIndustry = readEnvironmentVariable('CLAUDE_INDUSTRY', 'technology')

// Object ID of the deploy service principal, for the ledger Table
// Data Reader grant (rollback watch reads the Table). It also feeds
// the legacy Blob Data Reader grant, unused since the Table cutover
// (Nov 30, 2026). deploy.sh exports it as DEPLOY_SP_OID. Empty means
// no assignment is created.
param deployServicePrincipalId = readEnvironmentVariable('DEPLOY_SP_OID', '')
