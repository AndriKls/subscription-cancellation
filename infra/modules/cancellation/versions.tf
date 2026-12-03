# The provider this module's resources come from. The minimum version is set
# by the environment that calls the module, in its main.tf.
terraform {
  required_providers {
    aws = {
      source = "hashicorp/aws"
    }
  }
}
