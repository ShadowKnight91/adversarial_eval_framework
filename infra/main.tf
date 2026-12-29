# Nova on AWS. `python infra/deploy.py` uses this file; see CLOUD.md.
#
#   internet -> function URL -> Lambda "nova" (the same image as on your own computer)
#                                 -> Bedrock     the language model
#                                 -> DynamoDB    conversations, refunds, LangGraph's checkpoints
#
# Everything here is paid per use. When nobody chats, only the stored image and data cost anything.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

variable "profile" {
  description = "Name of the AWS sign-in on this computer (aws login --profile ...)"
}

variable "region" {
  description = "Where everything runs"
}

variable "image" {
  description = "The container image, with its digest: exactly this one, not whatever has the same tag later"
}

variable "model" {
  description = "Bedrock's name of the language model"
}

variable "access_sha256" {
  description = "SHA-256 of the access code that everyone needs to log in"
}

variable "supervisor_sha256" {
  description = "SHA-256 of the supervisor's token"
}

variable "messages_per_day" {
  description = "Nova answers this many messages per day, from all customers together. 0 switches it off"
  type        = number
}

locals {
  # Lambda stops a run after this time. The run's reservation of its conversation ends at the same moment
  # (nova/dynamo.py), so the next run can go on where it stopped.
  turn_seconds = 60
}

provider "aws" {
  profile = var.profile
  region  = var.region
  default_tags {
    tags = { project = "nova" }
  }
}

data "aws_caller_identity" "me" {}

# ------------------------------------------------------------------------------ the image

resource "aws_ecr_repository" "nova" {
  name         = "nova"
  force_delete = true # `deploy.py destroy` also deletes the images
  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "nova" {
  repository = aws_ecr_repository.nova.name
  policy = jsonencode({ rules = [{
    rulePriority = 1
    description  = "Keep the last two images: the current one and the one to go back to"
    selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 2 }
    action       = { type = "expire" }
  }] })
}

# ------------------------------------------------------------------------------ what Nova remembers

resource "aws_dynamodb_table" "nova" { # described in nova/dynamo.py
  name         = "nova"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"
  range_key    = "sk"

  attribute {
    name = "pk"
    type = "S"
  }
  attribute {
    name = "sk"
    type = "S"
  }
  attribute {
    name = "unfinished"
    type = "S"
  }
  attribute {
    name = "at"
    type = "S"
  }

  global_secondary_index { # holds only the few conversations that have the attribute "unfinished"
    name            = "unfinished"
    projection_type = "ALL"
    key_schema {
      attribute_name = "unfinished"
      key_type       = "HASH"
    }
    key_schema {
      attribute_name = "at"
      key_type       = "RANGE"
    }
  }

  ttl {
    attribute_name = "expires"
    enabled        = true
  }
}

resource "aws_dynamodb_table" "checkpoints" { # the layout is LangGraph's
  name         = "nova-checkpoints"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "PK"
  range_key    = "SK"

  attribute {
    name = "PK"
    type = "S"
  }
  attribute {
    name = "SK"
    type = "S"
  }

  ttl {
    attribute_name = "ttl"
    enabled        = true
  }
}

# ------------------------------------------------------------------------------ what Nova may do

data "aws_iam_policy_document" "nova" {
  statement {
    sid       = "Remember"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query"]
    resources = [aws_dynamodb_table.nova.arn, "${aws_dynamodb_table.nova.arn}/index/unfinished"]
  }
  statement {
    sid       = "RememberCheckpoints"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query"]
    resources = [aws_dynamodb_table.checkpoints.arn]
  }
  statement {
    sid       = "UseTheModel"
    actions   = ["bedrock-mantle:CreateInference"]
    resources = ["arn:aws:bedrock-mantle:${var.region}:${data.aws_caller_identity.me.account_id}:project/default"]
    condition { # this one and no other
      test     = "StringEquals"
      variable = "bedrock-mantle:Model"
      values   = [var.model]
    }
  }
  statement { # Nova makes the key itself, out of the credentials that Lambda gives it, and it soon expires
    sid       = "UseTheModelWithAKey"
    actions   = ["bedrock-mantle:CallWithBearerToken"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "bedrock-mantle:BearerTokenType"
      values   = ["SHORT_TERM"]
    }
  }
  statement {
    sid       = "WriteTheLog"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.nova.arn}:*"]
  }
}

resource "aws_iam_role" "nova" {
  name = "nova"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "nova" {
  name   = "nova"
  role   = aws_iam_role.nova.id
  policy = data.aws_iam_policy_document.nova.json
}

# ------------------------------------------------------------------------------ the service

resource "aws_cloudwatch_log_group" "nova" {
  name              = "/aws/lambda/nova"
  retention_in_days = 14
}

resource "aws_lambda_function" "nova" {
  function_name = "nova"
  role          = aws_iam_role.nova.arn
  package_type  = "Image"
  image_uri     = var.image
  memory_size   = 2048 # more memory also means more processor, which makes the first answer faster
  timeout       = local.turn_seconds

  image_config {
    command = ["python", "-m", "nova.aws"]
  }

  environment {
    variables = {
      NOVA_MODEL             = var.model
      NOVA_TABLE             = aws_dynamodb_table.nova.name
      NOVA_CHECKPOINT_TABLE  = aws_dynamodb_table.checkpoints.name
      NOVA_TURN_SECONDS      = local.turn_seconds
      NOVA_MESSAGES_PER_DAY  = var.messages_per_day
      NOVA_ACCESS_SHA256     = var.access_sha256
      NOVA_SUPERVISOR_SHA256 = var.supervisor_sha256

      # For the Lambda Web Adapter, which turns Lambda's events into requests to the API
      AWS_LWA_HOST                 = "127.0.0.1"
      AWS_LWA_PORT                 = 8000
      AWS_LWA_READINESS_CHECK_PATH = "/health"
      AWS_LWA_ASYNC_INIT           = true
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.nova.name
  }

  depends_on = [aws_iam_role_policy.nova]
}

resource "aws_lambda_function_url" "nova" {
  function_name      = aws_lambda_function.nova.function_name
  authorization_type = "NONE" # everyone can reach it, but Nova itself asks for the access code
  # With "NONE", Terraform also adds the two permissions that a public address needs.
}

output "url" {
  value = trimsuffix(aws_lambda_function_url.nova.function_url, "/")
}

output "repository" {
  value = aws_ecr_repository.nova.repository_url
}
