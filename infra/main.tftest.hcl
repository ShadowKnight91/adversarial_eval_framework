# Checks the setup without an AWS account: Terraform plans it with an imitation of AWS.
#
#   terraform -chdir=infra init && terraform -chdir=infra test

mock_provider "aws" {
  override_data {
    target = data.aws_caller_identity.me
    values = { account_id = "123456789012" }
  }
  override_data { # the imitation cannot turn the rights into JSON; they are checked below, one by one
    target = data.aws_iam_policy_document.nova
    values = { json = "{}" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/nova" }
  }
  mock_resource "aws_dynamodb_table" {
    defaults = { arn = "arn:aws:dynamodb:us-east-2:123456789012:table/one-of-two" }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-2:123456789012:log-group:/aws/lambda/nova" }
  }
}

variables {
  profile           = "nova"
  region            = "us-east-2"
  image             = "123456789012.dkr.ecr.us-east-2.amazonaws.com/nova@sha256:0"
  model             = "openai.gpt-oss-20b"
  access_sha256     = "a"
  supervisor_sha256 = "b"
  messages_per_day  = 300
}

run "service" {
  command = plan

  assert {
    condition     = tostring(aws_lambda_function.nova.timeout) == aws_lambda_function.nova.environment[0].variables.NOVA_TURN_SECONDS
    error_message = "A conversation has to be free again exactly when Lambda stops the run."
  }

  assert {
    condition     = aws_cloudwatch_log_group.nova.retention_in_days <= 14
    error_message = "Logs are kept for two weeks at most."
  }

  assert {
    condition     = aws_dynamodb_table.nova.billing_mode == "PAY_PER_REQUEST" && aws_dynamodb_table.checkpoints.billing_mode == "PAY_PER_REQUEST"
    error_message = "Nothing may cost money while nobody uses it."
  }

  assert {
    condition     = aws_dynamodb_table.nova.ttl[0].attribute_name == "expires" && aws_dynamodb_table.checkpoints.ttl[0].attribute_name == "ttl"
    error_message = "Old conversations have to disappear by themselves."
  }
}

run "rights" {
  command = apply # only in the imitation: the names of the tables are not known before

  assert {
    condition = toset(flatten(data.aws_iam_policy_document.nova.statement[*].actions)) == toset([
      "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query", "dynamodb:UpdateItem",
      "bedrock-mantle:CreateInference", "bedrock-mantle:CallWithBearerToken",
      "logs:CreateLogStream", "logs:PutLogEvents",
    ])
    error_message = "Nova got a right that it did not have before. Does it need it?"
  }

  assert {
    condition = toset(flatten(data.aws_iam_policy_document.nova.statement[*].resources)) == toset([
      "arn:aws:dynamodb:us-east-2:123456789012:table/one-of-two",
      "arn:aws:dynamodb:us-east-2:123456789012:table/one-of-two/index/unfinished",
      "arn:aws:bedrock-mantle:us-east-2:123456789012:project/default",
      "*", # only for the key itself; what can be done with it is limited by the line above
      "arn:aws:logs:us-east-2:123456789012:log-group:/aws/lambda/nova:*",
    ])
    error_message = "Every right is limited to Nova's own tables, its model and its log."
  }

  assert {
    condition = toset([for c in flatten(data.aws_iam_policy_document.nova.statement[*].condition) : "${c.variable} ${one(c.values)}"]) == toset([
      "bedrock-mantle:Model openai.gpt-oss-20b", "bedrock-mantle:BearerTokenType SHORT_TERM",
    ])
    error_message = "Nova may use one model, with keys that expire soon."
  }
}
