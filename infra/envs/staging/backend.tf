# Where this environment's state lives. use_lockfile turns state locking on
# with a lock file in the same bucket.
terraform {
  backend "s3" {
    bucket       = "example-terraform-state-staging"
    key          = "subscription-cancellation/terraform.tfstate"
    region       = "eu-north-1"
    use_lockfile = true
  }
}
