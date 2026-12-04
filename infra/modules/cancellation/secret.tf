# The key that encrypts this function's secret. It is a customer managed key,
# so reading the secret takes permission on the key as well as on the secret.
# No key policy is set: the key gets the default one, which leaves access to
# IAM policies in the account.
resource "aws_kms_key" "secret" {
  description         = "Encrypts the secret of ${local.name}"
  enable_key_rotation = true

  # Deleting the key would make the secret unreadable. A plan that would delete
  # or replace it while this block stays fails here. A revert that removes the
  # block is not stopped (README, Rollback).
  lifecycle {
    prevent_destroy = true
  }
}

# A readable name for the key.
resource "aws_kms_alias" "secret" {
  name          = "alias/${local.name}"
  target_key_id = aws_kms_key.secret.key_id
}

# The secret that holds the vendor API key and the webhook signing key. It is
# created without a value: the values are entered by hand after the first
# deploy, so they never reach this code or the Terraform state.
resource "aws_secretsmanager_secret" "function" {
  name       = local.name
  kms_key_id = aws_kms_key.secret.arn

  # Its values are entered by hand; a plan that would delete or replace it while
  # this block stays fails here.
  lifecycle {
    prevent_destroy = true
  }
}
