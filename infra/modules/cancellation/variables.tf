# Every difference between environments is one of these inputs. The module
# looks nothing up: what already exists is named here by the caller.

variable "environment" {
  description = "Environment name: dev, staging or prod. Part of every resource name."
  type        = string
}

variable "region" {
  description = "AWS region of the environment. Used in the conditions that tie decryption to one service."
  type        = string
}

variable "package_path" {
  description = "Path to the function's deployment package, built by scripts/build.sh."
  type        = string
}

variable "table_name" {
  description = "Name of the existing subscriptions table."
  type        = string
}

variable "table_arn" {
  description = "ARN of the existing subscriptions table."
  type        = string
}

variable "vendor_index_name" {
  description = "Name of the table's existing global secondary index on vendor_id."
  type        = string
}

variable "table_kms_key_arn" {
  description = "ARN of the existing customer managed KMS key that encrypts the table."
  type        = string
}

variable "api_id" {
  description = "ID of the existing HTTP API the routes are added to."
  type        = string
}

variable "api_execution_arn" {
  description = "Execution ARN of the existing HTTP API, without a stage or route."
  type        = string
}

variable "jwt_issuer" {
  description = "Issuer URL of the access tokens the JWT authorizer accepts."
  type        = string
}

variable "jwt_audience" {
  description = "Audience the access tokens must carry."
  type        = string
}

variable "vendor_base_url" {
  description = "Base URL of the billing vendor's API, without a trailing slash."
  type        = string
}

variable "cancellation_enabled" {
  description = "The feature flag: whether the cancel route accepts requests."
  type        = bool
}
