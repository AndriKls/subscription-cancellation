# What this feature adds to the existing HTTP API. The API itself and its
# stage, which deploys changes automatically, belong to the platform.

# The gateway checks the token before the function runs. It finds the signing
# keys through the issuer, and accepts a token only with this issuer and this
# audience. A request it rejects never reaches the function.
resource "aws_apigatewayv2_authorizer" "jwt" {
  api_id           = var.api_id
  name             = "subscription-cancellation-jwt"
  authorizer_type  = "JWT"
  identity_sources = ["$request.header.Authorization"]

  jwt_configuration {
    issuer   = var.jwt_issuer
    audience = [var.jwt_audience]
  }
}

# How the API hands a request to the function: as a proxy, in payload format
# 2.0, which is the event shape the function's code reads.
resource "aws_apigatewayv2_integration" "function" {
  api_id           = var.api_id
  integration_type = "AWS_PROXY"
  integration_uri  = aws_lambda_function.function.invoke_arn
  # How the API calls Lambda, which is always a POST. It is not the method of
  # the client's request: the GET route is handed over the same way.
  integration_method     = "POST"
  payload_format_version = "2.0"
}

# The two user routes. Both require a token that the authorizer accepts.
resource "aws_apigatewayv2_route" "cancel" {
  api_id             = var.api_id
  route_key          = "POST /subscriptions/{subscriptionId}/cancel"
  target             = "integrations/${aws_apigatewayv2_integration.function.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.jwt.id
}

resource "aws_apigatewayv2_route" "state" {
  api_id             = var.api_id
  route_key          = "GET /subscriptions/{subscriptionId}/cancellation"
  target             = "integrations/${aws_apigatewayv2_integration.function.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.jwt.id
}

# The vendor's webhook. It has no authorizer, because the vendor has no token:
# the function verifies the signature of the body instead.
resource "aws_apigatewayv2_route" "webhook" {
  api_id             = var.api_id
  route_key          = "POST /webhooks/billing/cancellation"
  target             = "integrations/${aws_apigatewayv2_integration.function.id}"
  authorization_type = "NONE"
}

# Lets this API, and nothing else, invoke the function: any stage and any
# route of this one API.
resource "aws_lambda_permission" "api" {
  statement_id  = "AllowInvokeFromHttpApi"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.function.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${var.api_execution_arn}/*/*"
}
