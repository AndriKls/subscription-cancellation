# The role the function runs as. Only the Lambda service may assume it.
resource "aws_iam_role" "function" {
  name = local.name

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Action    = "sts:AssumeRole"
        Principal = { Service = "lambda.amazonaws.com" }
      },
    ]
  })
}

# Everything the function may do, and nothing else: this is the role's only
# policy, and no managed policy is attached. No statement has "*" as an action
# or as a whole resource.
resource "aws_iam_role_policy" "function" {
  name = "subscription-cancellation"
  role = aws_iam_role.function.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Read one subscription record by its key and update it conditionally.
        Sid      = "ReadAndUpdateSubscriptionRecords"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
        Resource = var.table_arn
      },
      {
        # Find a record by vendor_id for the webhook. The index only: the
        # table itself cannot be queried or scanned.
        Sid      = "FindRecordByVendorId"
        Effect   = "Allow"
        Action   = "dynamodb:Query"
        Resource = "${var.table_arn}/index/${var.vendor_index_name}"
      },
      {
        # DynamoDB decrypts the table with its key in the caller's name. The
        # condition allows that and refuses a direct call to KMS.
        Sid       = "DecryptTableThroughDynamoDb"
        Effect    = "Allow"
        Action    = "kms:Decrypt"
        Resource  = var.table_kms_key_arn
        Condition = { StringEquals = { "kms:ViaService" = "dynamodb.${var.region}.amazonaws.com" } }
      },
      {
        # Read this function's own secret, and no other.
        Sid      = "ReadOwnSecret"
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = aws_secretsmanager_secret.function.arn
      },
      {
        # Secrets Manager decrypts the secret with its key in the caller's
        # name. The condition allows that and refuses a direct call to KMS.
        Sid       = "DecryptSecretThroughSecretsManager"
        Effect    = "Allow"
        Action    = "kms:Decrypt"
        Resource  = aws_kms_key.secret.arn
        Condition = { StringEquals = { "kms:ViaService" = "secretsmanager.${var.region}.amazonaws.com" } }
      },
      {
        # Put a subscription on this function's own retry queue.
        Sid      = "ScheduleRetry"
        Effect   = "Allow"
        Action   = "sqs:SendMessage"
        Resource = aws_sqs_queue.retry.arn
      },
      {
        # Let Lambda read the same queue for the function: receive a message,
        # delete it once handled, and read the queue's attributes.
        # https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-configure.html
        Sid      = "ReadRetryQueue"
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
        Resource = aws_sqs_queue.retry.arn
      },
      {
        # Write log lines to the streams of this function's own log group.
        # The stream name is the only wildcard in the policy: Lambda names
        # the streams, and both actions are authorised against a stream.
        Sid      = "WriteOwnLogStreams"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.function.arn}:log-stream:*"
      },
    ]
  })
}
