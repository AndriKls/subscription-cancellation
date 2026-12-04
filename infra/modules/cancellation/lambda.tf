# The function that serves all three routes and reads the retry queue.
resource "aws_lambda_function" "function" {
  function_name = local.name
  role          = aws_iam_role.function.arn
  runtime       = "python3.14"
  handler       = "handler.handler"
  # Under the HTTP API's fixed limit of 30 seconds, and under the 30 seconds
  # after which a second cancel request may call the vendor again. The retry
  # queue's visibility timeout (sqs.tf) must stay at least six times this.
  timeout     = 25
  memory_size = 256

  # The package built by scripts/build.sh. The hash makes Terraform update the
  # function's code whenever the package changes.
  filename         = var.package_path
  source_code_hash = filebase64sha256(var.package_path)

  environment {
    variables = {
      # The feature flag. The function treats any value other than "true" as off.
      CANCELLATION_ENABLED = tostring(var.cancellation_enabled)
      TABLE_NAME           = var.table_name
      VENDOR_INDEX_NAME    = var.vendor_index_name
      # The secret's ARN, never its value.
      SECRET_ID       = aws_secretsmanager_secret.function.arn
      VENDOR_BASE_URL = var.vendor_base_url
      RETRY_QUEUE_URL = aws_sqs_queue.retry.url
    }
  }

  # The role has no permission to create a log group, and without its policy
  # it could do nothing. Both must be in place before the function can be invoked.
  depends_on = [
    aws_cloudwatch_log_group.function,
    aws_iam_role_policy.function,
  ]
}
