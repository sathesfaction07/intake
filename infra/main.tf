# Intake on Google Cloud: an inbox bucket, a notification topic, a push subscription with a
# dead-letter topic, the Cloud Run worker, route topics, and Firestore for document state.
#
# Validated in CI (`terraform validate`), never applied by this repository: the portfolio
# runs at zero cost. The timing variables default to the values in src/intake/config.py, and
# a test keeps them equal.

terraform {
  required_version = ">= 1.6"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

data "google_project" "this" {}

locals {
  pubsub_agent = "service-${data.google_project.this.number}@gcp-sa-pubsub.iam.gserviceaccount.com"
  gcs_agent    = "service-${data.google_project.this.number}@gs-project-accounts.iam.gserviceaccount.com"
  routes       = toset(["auto", "review", "rejected"])
}

resource "google_project_service" "apis" {
  for_each = toset([
    "run.googleapis.com",
    "pubsub.googleapis.com",
    "storage.googleapis.com",
    "firestore.googleapis.com",
    "artifactregistry.googleapis.com",
    "aiplatform.googleapis.com",
  ])
  service            = each.value
  disable_on_destroy = false
}

# -- where documents arrive ------------------------------------------------------------------
resource "google_storage_bucket" "inbox" {
  name                        = "${var.project_id}-intake-inbox"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  versioning {
    enabled = true # a re-upload is a new generation, and so a new document
  }
  lifecycle_rule {
    condition {
      age = var.retention_days
    }
    action {
      type = "Delete"
    }
  }
}

resource "google_pubsub_topic" "uploads" {
  name       = "intake-uploads"
  depends_on = [google_project_service.apis]
}

resource "google_pubsub_topic_iam_member" "gcs_publishes" {
  topic  = google_pubsub_topic.uploads.id
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:${local.gcs_agent}"
}

resource "google_storage_notification" "uploads" {
  bucket         = google_storage_bucket.inbox.name
  topic          = google_pubsub_topic.uploads.id
  payload_format = "JSON_API_V1"
  event_types    = ["OBJECT_FINALIZE"]
  depends_on     = [google_pubsub_topic_iam_member.gcs_publishes]
}

# -- retries and the dead-letter queue ---------------------------------------------------------
resource "google_pubsub_topic" "dead_letter" {
  name = "intake-dead-letter"
}

resource "google_pubsub_subscription" "dead_letter_hold" {
  name                       = "intake-dead-letter-hold"
  topic                      = google_pubsub_topic.dead_letter.id
  message_retention_duration = "604800s" # a week to investigate and replay
}

resource "google_pubsub_subscription" "worker" {
  name                 = "intake-worker"
  topic                = google_pubsub_topic.uploads.id
  ack_deadline_seconds = var.ack_deadline_seconds

  push_config {
    push_endpoint = google_cloud_run_v2_service.worker.uri
    oidc_token {
      service_account_email = google_service_account.pusher.email
    }
  }
  retry_policy {
    minimum_backoff = "${var.min_backoff_seconds}s"
    maximum_backoff = "${var.max_backoff_seconds}s"
  }
  dead_letter_policy {
    dead_letter_topic     = google_pubsub_topic.dead_letter.id
    max_delivery_attempts = var.max_delivery_attempts
  }
}

# Pub/Sub's own agent must be able to forward to the dead-letter topic and ack the source.
resource "google_pubsub_topic_iam_member" "dlq_publish" {
  topic  = google_pubsub_topic.dead_letter.id
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:${local.pubsub_agent}"
}

resource "google_pubsub_subscription_iam_member" "dlq_ack" {
  subscription = google_pubsub_subscription.worker.id
  role         = "roles/pubsub.subscriber"
  member       = "serviceAccount:${local.pubsub_agent}"
}

# -- where decisions go -------------------------------------------------------------------------
resource "google_pubsub_topic" "routes" {
  for_each = local.routes
  name     = "intake-${each.value}"
}

# -- state ------------------------------------------------------------------------------------
resource "google_firestore_database" "state" {
  name        = "(default)"
  location_id = var.region
  type        = "FIRESTORE_NATIVE"
  depends_on  = [google_project_service.apis]
}

# -- the worker -------------------------------------------------------------------------------
resource "google_service_account" "worker" {
  account_id   = "intake-worker"
  display_name = "Intake worker"
}

resource "google_service_account" "pusher" {
  account_id   = "intake-pusher"
  display_name = "Pub/Sub push identity for the intake worker"
}

resource "google_storage_bucket_iam_member" "worker_reads_inbox" {
  bucket = google_storage_bucket.inbox.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.worker.email}"
}

resource "google_project_iam_member" "worker_state" {
  project = var.project_id
  role    = "roles/datastore.user"
  member  = "serviceAccount:${google_service_account.worker.email}"
}

# Gemini on Vertex AI reads the documents, as the worker's own identity: no API key exists.
resource "google_project_iam_member" "worker_reads_with_gemini" {
  project = var.project_id
  role    = "roles/aiplatform.user"
  member  = "serviceAccount:${google_service_account.worker.email}"
}

resource "google_pubsub_topic_iam_member" "worker_routes" {
  for_each = local.routes
  topic    = google_pubsub_topic.routes[each.value].id
  role     = "roles/pubsub.publisher"
  member   = "serviceAccount:${google_service_account.worker.email}"
}

resource "google_cloud_run_v2_service" "worker" {
  name     = "intake-worker"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_INTERNAL_ONLY" # only Pub/Sub push reaches it

  template {
    service_account                  = google_service_account.worker.email
    timeout                          = "${var.processing_timeout_seconds}s"
    max_instance_request_concurrency = var.max_in_flight
    scaling {
      min_instance_count = 0
      max_instance_count = var.max_instances
    }
    containers {
      image = "${var.region}-docker.pkg.dev/${var.project_id}/intake/worker:${var.image_tag}"
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "INTAKE_MAX_IN_FLIGHT"
        value = tostring(var.max_in_flight)
      }
      env {
        name  = "INTAKE_EXTRACTOR"
        value = "gemini"
      }
      env {
        name  = "INTAKE_MODEL"
        value = var.extraction_model
      }
      env {
        name  = "INTAKE_VERTEX_LOCATION"
        value = var.region
      }
      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi"
        }
      }
    }
  }
  depends_on = [google_project_service.apis]
}

resource "google_cloud_run_v2_service_iam_member" "pusher_invokes" {
  name     = google_cloud_run_v2_service.worker.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.pusher.email}"
}
