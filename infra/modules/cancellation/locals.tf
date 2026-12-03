locals {
  # The one name the function, its role, its secret, the key's alias and the
  # log group are all derived from, so that they cannot drift apart.
  name = "subscription-cancellation-${var.environment}"
}
