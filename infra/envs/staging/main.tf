terraform {
  # 1.11 is the first version in which S3 state locking with use_lockfile is generally available.
  required_version = ">= 1.11"

  required_providers {
    aws = {
      source = "hashicorp/aws"
      # 6.21.0 is the first version that knows the python3.14 runtime.
      version = ">= 6.21.0"
    }
  }
}

provider "aws" {
  region = "eu-north-1"
}

# The values for resources that already exist are placeholders in the right
# format. The platform owner replaces them with the real ones.
module "cancellation" {
  source = "../../modules/cancellation"

  environment          = "staging"
  region               = "eu-north-1"
  package_path         = "${path.module}/../../../build/function.zip"
  table_name           = "subscriptions"
  table_arn            = "arn:aws:dynamodb:eu-north-1:222222222222:table/subscriptions"
  vendor_index_name    = "vendor_id-index"
  table_kms_key_arn    = "arn:aws:kms:eu-north-1:222222222222:key/00000000-0000-0000-0000-000000000001"
  api_id               = "stgapi0001"
  api_execution_arn    = "arn:aws:execute-api:eu-north-1:222222222222:stgapi0001"
  jwt_issuer           = "https://auth.staging.example.com"
  jwt_audience         = "https://api.staging.example.com"
  vendor_base_url      = "https://billing-vendor.example"
  cancellation_enabled = true
}
