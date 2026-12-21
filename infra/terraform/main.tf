locals {
  required_apis = [
    "artifactregistry.googleapis.com",
    "bigquery.googleapis.com",
    "cloudbilling.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "cloudscheduler.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "serviceusage.googleapis.com",
    "storage.googleapis.com",
    "sts.googleapis.com",
  ]

  deployer_project_roles = [
    "roles/artifactregistry.writer",
    "roles/iam.serviceAccountUser",
    "roles/run.admin",
    "roles/iam.serviceAccountTokenCreator",
  ]

  # Read-only roles for the planner SA used by `terraform plan` in CI
  # (#29). The planner must be able to *read* every resource type the
  # plan touches (IAM, secrets, Cloud Run, etc.) but never mutate them.
  planner_project_roles = [
    "roles/viewer",
    "roles/iam.securityReviewer",
    "roles/secretmanager.viewer",
  ]

  webhook_secret_ids = {
    for key, _ in var.bots : key => "telegram-webhook-secret-${key}"
  }
}

# --------------------------------------------------------------------------- #
# Project APIs
# --------------------------------------------------------------------------- #

resource "google_project_service" "enabled" {
  for_each = toset(local.required_apis)

  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

# --------------------------------------------------------------------------- #
# Artifact Registry (Docker)
# --------------------------------------------------------------------------- #

resource "google_artifact_registry_repository" "docker" {
  project       = var.project_id
  location      = var.region
  repository_id = var.artifact_repo_name
  description   = "Docker images for the Something Dashboard Telegram bot."
  format        = "DOCKER"

  depends_on = [google_project_service.enabled]
}

# --------------------------------------------------------------------------- #
# GCS bucket for Telegram-uploaded files
# --------------------------------------------------------------------------- #

resource "google_storage_bucket" "telegram_files" {
  project                     = var.project_id
  name                        = var.telegram_files_bucket_name
  location                    = var.region
  uniform_bucket_level_access = true
  force_destroy               = false
  public_access_prevention    = "enforced"

  depends_on = [google_project_service.enabled]
}

# --------------------------------------------------------------------------- #
# GCS bucket for the persistent OpenAI context (#26)
# --------------------------------------------------------------------------- #

resource "google_storage_bucket" "openai_context" {
  project                     = var.project_id
  name                        = var.openai_context_bucket_name
  location                    = var.region
  uniform_bucket_level_access = true
  force_destroy               = false
  public_access_prevention    = "enforced"

  versioning {
    enabled = true
  }

  depends_on = [google_project_service.enabled]
}

# --------------------------------------------------------------------------- #
# Service accounts
# --------------------------------------------------------------------------- #

resource "google_service_account" "cloudrun" {
  project      = var.project_id
  account_id   = "something-bot-cloudrun-sa"
  display_name = "Something Dashboard bot — Cloud Run runtime"
  description  = "Runtime identity for the Cloud Run service. Reads secrets and writes to BigQuery / GCS."

  depends_on = [google_project_service.enabled]
}

resource "google_service_account" "deployer" {
  project      = var.project_id
  account_id   = "something-bot-deployer-sa"
  display_name = "Something Dashboard bot — GitHub Actions deployer"
  description  = "Assumed by GitHub Actions via Workload Identity Federation to push images and deploy Cloud Run."

  depends_on = [google_project_service.enabled]
}

resource "google_service_account" "planner" {
  project      = var.project_id
  account_id   = "something-bot-planner-sa"
  display_name = "Something Dashboard bot — GitHub Actions Terraform planner"
  description  = "Assumed by GitHub Actions via WIF to run read-only `terraform plan` (#29). Strictly read-only — see locals.planner_project_roles."

  depends_on = [google_project_service.enabled]
}

# --------------------------------------------------------------------------- #
# Workload Identity Federation for GitHub Actions
# --------------------------------------------------------------------------- #

resource "google_iam_workload_identity_pool" "github" {
  project                   = var.project_id
  workload_identity_pool_id = "github-pool"
  display_name              = "GitHub Actions pool"
  description               = "OIDC pool for GitHub Actions deployments of something-bot."

  depends_on = [google_project_service.enabled]
}

resource "google_iam_workload_identity_pool_provider" "github" {
  project                            = var.project_id
  workload_identity_pool_id          = google_iam_workload_identity_pool.github.workload_identity_pool_id
  workload_identity_pool_provider_id = "github-provider"
  display_name                       = "GitHub Actions OIDC"

  attribute_mapping = {
    "google.subject"             = "assertion.sub"
    "attribute.repository"       = "assertion.repository"
    "attribute.repository_owner" = "assertion.repository_owner"
    "attribute.ref"              = "assertion.ref"
  }

  attribute_condition = "assertion.repository == \"${var.github_repo}\""

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account_iam_member" "deployer_wif" {
  service_account_id = google_service_account.deployer.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github.name}/attribute.repository/${var.github_repo}"
}

resource "google_project_iam_member" "deployer" {
  for_each = toset(local.deployer_project_roles)

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.deployer.email}"
}

resource "google_service_account_iam_member" "planner_wif" {
  service_account_id = google_service_account.planner.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github.name}/attribute.repository/${var.github_repo}"
}

resource "google_project_iam_member" "planner" {
  for_each = toset(local.planner_project_roles)

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.planner.email}"
}

# --------------------------------------------------------------------------- #
# Secret Manager — existing secrets referenced as data sources
# --------------------------------------------------------------------------- #

data "google_secret_manager_secret" "telegram_bot_token" {
  for_each = var.bots

  project   = var.project_id
  secret_id = each.value.telegram_bot_token_secret_name
}

data "google_secret_manager_secret" "telegram_qa_users" {
  for_each = var.bots

  project   = var.project_id
  secret_id = each.value.telegram_qa_users_secret_name
}

data "google_secret_manager_secret" "openai_api_key" {
  project   = var.project_id
  secret_id = var.openai_api_key_secret_name
}

data "google_secret_manager_secret" "postgres_dsn" {
  project   = var.project_id
  secret_id = var.postgres_dsn_secret_name
}

data "google_secret_manager_secret" "postgres_instance" {
  project   = var.project_id
  secret_id = var.postgres_instance_secret_name
}

data "google_secret_manager_secret" "something_group_chat_id" {
  project   = var.project_id
  secret_id = var.something_group_chat_id_secret_name
}

data "google_secret_manager_secret" "google_oauth_secret_json" {
  project   = var.project_id
  secret_id = var.google_oauth_secret_json_secret_name
}

data "google_secret_manager_secret" "google_oauth_client_id" {
  project   = var.project_id
  secret_id = var.google_oauth_client_id_secret_name
}

data "google_secret_manager_secret" "gsc_oauth_refresh_token" {
  project   = var.project_id
  secret_id = var.gsc_oauth_refresh_token_secret_name
}

# --------------------------------------------------------------------------- #
# Secret Manager — webhook secret placeholder per bot (value injected out-of-band)
# --------------------------------------------------------------------------- #

resource "google_secret_manager_secret" "telegram_webhook_secret" {
  for_each = var.bots

  project   = var.project_id
  secret_id = local.webhook_secret_ids[each.key]

  replication {
    auto {}
  }

  depends_on = [google_project_service.enabled]
}

# Shared bearer token for hand-invoked jobs (`GET /jobs/<name>?token=…`).
# Placeholder only — add the version out-of-band, never in Terraform state:
#   openssl rand -hex 32 | gcloud secrets versions add manual-job-token \
#     --project=<project> --data-file=-
resource "google_secret_manager_secret" "manual_job_token" {
  project   = var.project_id
  secret_id = "manual-job-token"

  replication {
    auto {}
  }

  depends_on = [google_project_service.enabled]
}

# ElevenLabs API key for the parody-roast TTS. Placeholder only — add the
# version out-of-band, never in Terraform state:
#   printf '%s' "<key>" | gcloud secrets versions add ELEVENLABS_API_KEY \
#     --project=<project> --data-file=-
# deploy.yml only maps it into Cloud Run once a version exists; until then
# the app falls back to OpenAI TTS.
resource "google_secret_manager_secret" "elevenlabs_api_key" {
  project   = var.project_id
  secret_id = "ELEVENLABS_API_KEY"

  replication {
    auto {}
  }

  depends_on = [google_project_service.enabled]
}

# Optional remote download backend settings. Placeholders only — add
# versions out-of-band, never in Terraform state:
#   printf '%s' "<value>" | gcloud secrets versions add <SECRET_ID> \
#     --project=<project> --data-file=-
# deploy.yml maps each one into Cloud Run only once a version exists; with
# DOWNLOADER_API_URL unmapped the bot keeps its built-in downloader.
locals {
  optional_downloader_secrets = toset([
    "DOWNLOADER_API_URL",
    "DOWNLOADER_API_TOKEN",
    "DOWNLOADER_CF_ACCESS_CLIENT_ID",
    "DOWNLOADER_CF_ACCESS_CLIENT_SECRET",
    "ADMIN_NOTIFY_CHAT_ID",
  ])
}

resource "google_secret_manager_secret" "optional_downloader" {
  for_each = local.optional_downloader_secrets

  project   = var.project_id
  secret_id = each.value

  replication {
    auto {}
  }

  depends_on = [google_project_service.enabled]
}

# --------------------------------------------------------------------------- #
# Secret access for the Cloud Run runtime service account
# --------------------------------------------------------------------------- #

resource "google_secret_manager_secret_iam_member" "cloudrun_bot_token" {
  for_each = var.bots

  project   = var.project_id
  secret_id = data.google_secret_manager_secret.telegram_bot_token[each.key].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.cloudrun.email}"
}

resource "google_secret_manager_secret_iam_member" "cloudrun_qa_users" {
  for_each = var.bots

  project   = var.project_id
  secret_id = data.google_secret_manager_secret.telegram_qa_users[each.key].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.cloudrun.email}"
}

resource "google_secret_manager_secret_iam_member" "cloudrun_webhook_secret" {
  for_each = var.bots

  project   = var.project_id
  secret_id = google_secret_manager_secret.telegram_webhook_secret[each.key].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.cloudrun.email}"
}

resource "google_secret_manager_secret_iam_member" "cloudrun_manual_job_token" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.manual_job_token.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.cloudrun.email}"
}

resource "google_secret_manager_secret_iam_member" "cloudrun_openai" {
  project   = var.project_id
  secret_id = data.google_secret_manager_secret.openai_api_key.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.cloudrun.email}"
}

resource "google_secret_manager_secret_iam_member" "cloudrun_elevenlabs" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.elevenlabs_api_key.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.cloudrun.email}"
}

# deploy.yml probes this secret to decide whether to map it into Cloud Run.
resource "google_secret_manager_secret_iam_member" "deployer_elevenlabs" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.elevenlabs_api_key.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.deployer.email}"
}

resource "google_secret_manager_secret_iam_member" "cloudrun_optional_downloader" {
  for_each = google_secret_manager_secret.optional_downloader

  project   = var.project_id
  secret_id = each.value.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.cloudrun.email}"
}

# deploy.yml probes these secrets to decide whether to map them into Cloud Run.
resource "google_secret_manager_secret_iam_member" "deployer_optional_downloader" {
  for_each = google_secret_manager_secret.optional_downloader

  project   = var.project_id
  secret_id = each.value.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.deployer.email}"
}

resource "google_secret_manager_secret_iam_member" "cloudrun_postgres_dsn" {
  project   = var.project_id
  secret_id = data.google_secret_manager_secret.postgres_dsn.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.cloudrun.email}"
}

resource "google_secret_manager_secret_iam_member" "cloudrun_postgres_instance" {
  project   = var.project_id
  secret_id = data.google_secret_manager_secret.postgres_instance.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.cloudrun.email}"
}

resource "google_secret_manager_secret_iam_member" "cloudrun_something_group_chat_id" {
  project   = var.project_id
  secret_id = data.google_secret_manager_secret.something_group_chat_id.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.cloudrun.email}"
}

resource "google_secret_manager_secret_iam_member" "cloudrun_google_oauth_secret_json" {
  project   = var.project_id
  secret_id = data.google_secret_manager_secret.google_oauth_secret_json.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.cloudrun.email}"
}

resource "google_secret_manager_secret_iam_member" "cloudrun_google_oauth_client_id" {
  project   = var.project_id
  secret_id = data.google_secret_manager_secret.google_oauth_client_id.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.cloudrun.email}"
}

resource "google_secret_manager_secret_iam_member" "cloudrun_gsc_oauth_refresh_token" {
  project   = var.project_id
  secret_id = data.google_secret_manager_secret.gsc_oauth_refresh_token.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.cloudrun.email}"
}

# --------------------------------------------------------------------------- #
# Secret access for the deployer service account
#
# The deployer SA runs operational GitHub Actions workflows via WIF. The
# "Set Telegram webhook" workflow needs to read the bot token and webhook
# secret to call Telegram's setWebhook from the runner — least-privilege
# binding on exactly those two secrets per bot, not the OpenAI key.
# --------------------------------------------------------------------------- #

resource "google_secret_manager_secret_iam_member" "deployer_bot_token" {
  for_each = var.bots

  project   = var.project_id
  secret_id = data.google_secret_manager_secret.telegram_bot_token[each.key].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.deployer.email}"
}

resource "google_secret_manager_secret_iam_member" "deployer_webhook_secret" {
  for_each = var.bots

  project   = var.project_id
  secret_id = google_secret_manager_secret.telegram_webhook_secret[each.key].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.deployer.email}"
}

# The deploy workflow reads POSTGRES_INSTANCE on the runner so it can pass
# the Cloud SQL connection name to `gcloud run deploy --add-cloudsql-instances`.
# Bind the deployer SA explicitly rather than the runtime SA's binding above
# so the two identities stay independently revocable.
resource "google_secret_manager_secret_iam_member" "deployer_postgres_instance" {
  project   = var.project_id
  secret_id = data.google_secret_manager_secret.postgres_instance.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.deployer.email}"
}

# --------------------------------------------------------------------------- #
# GCS bucket access for the Cloud Run runtime service account
# --------------------------------------------------------------------------- #

resource "google_storage_bucket_iam_member" "cloudrun_files" {
  bucket = google_storage_bucket.telegram_files.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.cloudrun.email}"
}

resource "google_storage_bucket_iam_member" "cloudrun_openai_context" {
  bucket = google_storage_bucket.openai_context.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.cloudrun.email}"
}

# --------------------------------------------------------------------------- #
# Cloud Run service (placeholder image; CI replaces it)
# --------------------------------------------------------------------------- #

resource "google_cloud_run_v2_service" "main" {
  project  = var.project_id
  name     = var.cloudrun_service_name
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  template {
    service_account                  = google_service_account.cloudrun.email
    timeout                          = "${var.cloudrun_settings.timeout_seconds}s"
    max_instance_request_concurrency = var.cloudrun_settings.concurrency

    scaling {
      min_instance_count = var.cloudrun_settings.min_instances
      max_instance_count = var.cloudrun_settings.max_instances
    }

    containers {
      image = var.cloudrun_image_placeholder

      resources {
        limits = {
          cpu    = var.cloudrun_settings.cpu
          memory = var.cloudrun_settings.memory
        }
        # CPU stays allocated after the response is flushed so background
        # asyncio tasks survive (file download → GCS upload). See decision
        # 0002. Cost impact at our concurrency is in the noise.
        cpu_idle = false
      }

      env {
        name  = "GCP_PROJECT_ID"
        value = var.project_id
      }
    }
  }

  traffic {
    type    = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST"
    percent = 100
  }

  lifecycle {
    # Image, env vars, and the Cloud SQL socket mount are owned by the deploy
    # workflow (gcloud run deploy --image / --set-secrets /
    # --add-cloudsql-instances in .github/workflows/deploy.yml). Without these
    # ignores, every `terraform apply` would strip the secret env vars the
    # workflow injects (TELEGRAM_WEBHOOK_SECRET, TELEGRAM_BOT_TOKEN,
    # TELEGRAM_QA_USERS) and the next revision would crash on boot — and would
    # unmount /cloudsql/<conn>, cutting Postgres off until the next deploy.
    ignore_changes = [
      template[0].containers[0].image,
      template[0].containers[0].env,
      template[0].containers[0].volume_mounts,
      template[0].volumes,
    ]
  }

  depends_on = [
    google_project_service.enabled,
    google_secret_manager_secret_iam_member.cloudrun_bot_token,
    google_secret_manager_secret_iam_member.cloudrun_qa_users,
    google_secret_manager_secret_iam_member.cloudrun_webhook_secret,
    google_secret_manager_secret_iam_member.cloudrun_openai,
    google_secret_manager_secret_iam_member.cloudrun_elevenlabs,
    google_secret_manager_secret_iam_member.cloudrun_optional_downloader,
    google_secret_manager_secret_iam_member.cloudrun_postgres_dsn,
    google_secret_manager_secret_iam_member.cloudrun_postgres_instance,
    google_secret_manager_secret_iam_member.cloudrun_something_group_chat_id,
    google_secret_manager_secret_iam_member.cloudrun_google_oauth_secret_json,
    google_secret_manager_secret_iam_member.cloudrun_google_oauth_client_id,
    google_secret_manager_secret_iam_member.cloudrun_gsc_oauth_refresh_token,
    google_storage_bucket_iam_member.cloudrun_files,
  ]
}

resource "google_cloud_run_v2_service_iam_member" "public" {
  project  = google_cloud_run_v2_service.main.project
  location = google_cloud_run_v2_service.main.location
  name     = google_cloud_run_v2_service.main.name
  role     = "roles/run.invoker"
  member   = "allUsers"
}
