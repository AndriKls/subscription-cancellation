# The log group Lambda writes this function's output to. Lambda looks for it
# under this exact name. It is created here, so that it has a retention period
# and the function's role needs no permission to create log groups.
resource "aws_cloudwatch_log_group" "function" {
  name              = "/aws/lambda/${local.name}"
  retention_in_days = 30
}
