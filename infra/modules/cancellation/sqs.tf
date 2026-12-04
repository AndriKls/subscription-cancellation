# The retry queue. Cancel puts a subscription on it whenever it leaves the
# record active with a marker, and the same function reads it back and calls
# the vendor again until the outcome is known.

locals {
  # The wait before each attempt: 5 minutes, written here and nowhere else.
  # It must stay under the 10 minutes for which a marker reads pending
  # (PENDING_TTL_S in src/cancellation/state.py), so that the record keeps
  # reading pending between attempts, and above the 30 seconds during which a
  # marker blocks a vendor call (RETRY_AFTER_S in src/cancellation/store.py),
  # or every attempt would find its own last marker too young and skip the
  # vendor. AWS asks for a visibility timeout of at least six times the
  # function's 25-second timeout, 150 seconds. tests/test_timing.py checks
  # this order.
  # https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-configure.html
  retry_interval_s = 300
  # How long the attempts go on when they run on time: 24 hours, 288 attempts.
  retry_window_s = 86400
}

resource "aws_sqs_queue" "retry" {
  name = "${local.name}-retry"
  # A new message stays hidden for one interval, and so does a message after
  # each attempt that reports it as failed.
  delay_seconds              = local.retry_interval_s
  visibility_timeout_seconds = local.retry_interval_s
  # Four days: a message that is not received at all, because the reader is
  # broken, expires here and never reaches the dead-letter queue.
  message_retention_seconds = 345600
  sqs_managed_sse_enabled   = true

  # SQS counts receives, not time. When the attempts run on time, the
  # 288th receive comes after about 24 hours.
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.retry_dead_letter.arn
    maxReceiveCount     = local.retry_window_s / local.retry_interval_s
  })

  # Deleting the queue would drop the cancellations waiting in it. A plan that
  # would delete or replace it while this block stays fails here. A revert that
  # removes the block is not stopped (README, Rollback).
  lifecycle {
    prevent_destroy = true
  }
}

# Where a cancellation goes when the attempts run out. It is kept 14 days,
# counted from when cancel first sent it, so about 13 days here.
# https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html
resource "aws_sqs_queue" "retry_dead_letter" {
  name                      = "${local.name}-retry-dlq"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true

  # It holds the cancellations whose attempts ran out; a plan that would delete
  # or replace it while this block stays fails here.
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_lambda_event_source_mapping" "retry" {
  event_source_arn = aws_sqs_queue.retry.arn
  function_name    = aws_lambda_function.function.arn
  batch_size       = 1
  # The function names the messages to try again instead of failing the whole
  # batch. Without this, Lambda would delete every message after one attempt.
  # https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-errorhandling.html
  function_response_types = ["ReportBatchItemFailures"]

  # At most five attempts at a time, so that during a vendor outage the
  # retries leave capacity for the user routes and the webhook, and their load
  # on the vendor stays small. The rest wait in the queue.
  # https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-scaling.html
  scaling_config {
    maximum_concurrency = 5
  }

  # Lambda reads the queue with the function's role, so its policy comes first.
  depends_on = [aws_iam_role_policy.function]
}
