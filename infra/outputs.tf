output "inbox_bucket" {
  value = google_storage_bucket.inbox.name
}

output "worker_url" {
  value = google_cloud_run_v2_service.worker.uri
}
