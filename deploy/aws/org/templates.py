#!/usr/bin/env python3
"""The AWS layout as code (security plan v4, part C): the CloudFormation templates WE deploy
once Vince's steps (``VINCE-AWS-STEPS.md``) have made the accounts, keys, roles, table, bucket,
signer and VPC. Nothing here creates an account, a key or a key policy (those are his steps,
so the two-person rule and the SCPs hold from the start); these stacks hold the functions
around them, each referring to what his steps made by parameter.

    python3 deploy/aws/org/templates.py      # writes deploy/aws/org/out/*.cfn.json

* ``crypto-door.cfn.json`` (PLX Crypto, deployed as PLX-CryptoChange): the record door Lambda
  (signed code only, in the no-internet VPC, the role ``plx-record-door``), its function URL
  with IAM auth, invoke rights for the Workbench API role only, two provisioned instances,
  logs kept a year, an alarm to the owner on every ``"alarm"`` line and on errors, and the rule
  forwarding KMS CloudTrail events on K1/K2 to Security Tooling's bus.
* ``security-tooling.cfn.json`` (PLX Security Tooling): the hourly Entra key copier and the key
  cutoff with its event bus (accepting the Crypto account only), counter table and alarm.
* ``m365-pickup.cfn.json`` (PLX M365): the pickup job's role ``plx-mail-pickup`` (GenerateDataKey
  only on K1; reads its certificate secret, which Vince makes in CloudShell so its private key
  never leaves the account) and the schedule (created DISABLED). Its code is part A's.

``tests/test_aws_org.py`` holds the invariants (IAM auth, one invoker, signed code, the names the
key policies and SCPs expect, size limits).
"""
from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
OUT = HERE / "out"
NAMES = json.loads((HERE / "names.json").read_text("utf-8"))   # the one place names live
RUNTIME = "python3.12"
OWNER_EMAIL = {"Type": "String", "Description": "where alarms go (the owner's address)"}


def sub(text: str) -> dict:
    return {"Fn::Sub": text}


def ref(name: str) -> dict:
    return {"Ref": name}


def alarm_on_metric(name: str, metric: str, namespace: str, topic: str) -> dict:
    return {"Type": "AWS::CloudWatch::Alarm", "Properties": {
        "AlarmName": name, "Namespace": namespace, "MetricName": metric, "Statistic": "Sum",
        "Period": 60, "EvaluationPeriods": 1, "Threshold": 1,
        "ComparisonOperator": "GreaterThanOrEqualToThreshold", "TreatMissingData": "notBreaching",
        "AlarmActions": [ref(topic)]}}


def crypto_door() -> dict:
    p = {
        "CodeBucket": {"Type": "String"}, "CodeKey": {"Type": "String"},
        "CodeSigningConfigArn": {"Type": "String"},
        "SubnetIds": {"Type": "List<AWS::EC2::Subnet::Id>"},
        "VpcId": {"Type": "AWS::EC2::VPC::Id"},
        "ApiRoleArn": {"Type": "String", "Default":
                       f"arn:aws:iam::{NAMES['prod_app_account']}:role/{NAMES['workbench_role']}",
                       "Description": "the Workbench server's own role (it keeps it)"},
        "K1Arn": {"Type": "String"}, "K2Arn": {"Type": "String"},
        "Entra": {"Type": "String", "Description": "JSON: tenant, audience, allowed_callers, "
                  "required_scope, max_lifetime_seconds"},
        "SecurityToolingBusArn": {"Type": "String"},
        "OwnerEmail": OWNER_EMAIL}
    r = {
        "DoorSecurityGroup": {"Type": "AWS::EC2::SecurityGroup", "Properties": {
            "GroupDescription": "record door: out to the VPC endpoints only",
            "VpcId": ref("VpcId"),
            "SecurityGroupEgress": [{"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
                                     "CidrIp": "10.0.0.0/8"}]}},
        "DoorLogs": {"Type": "AWS::Logs::LogGroup", "Properties": {
            "LogGroupName": f"/aws/lambda/{NAMES['door_function']}", "RetentionInDays": 365}},
        "Door": {"Type": "AWS::Lambda::Function", "DependsOn": ["DoorLogs"], "Properties": {
            "FunctionName": NAMES["door_function"], "Runtime": RUNTIME, "Architectures": ["arm64"],
            "Handler": "operating.record_door.handler.handler", "MemorySize": 512,
            "Timeout": 30, "Role": sub("arn:aws:iam::${AWS::AccountId}:role/" + NAMES["door_role"]),
            "Code": {"S3Bucket": ref("CodeBucket"), "S3Key": ref("CodeKey")},
            "CodeSigningConfigArn": ref("CodeSigningConfigArn"),
            "VpcConfig": {"SubnetIds": ref("SubnetIds"),
                          "SecurityGroupIds": [ref("DoorSecurityGroup")]},
            "ReservedConcurrentExecutions": 20,
            "Environment": {"Variables": {
                "PLX_DOOR_STATE_TABLE": NAMES["state_table"],
                "PLX_DOOR_KEKS": {"Fn::Sub": '{"K1": "${K1Arn}", "K2": "${K2Arn}"}'},
                "PLX_DOOR_JWKS_BUCKET": sub(NAMES["jwks_bucket_prefix"] + "${AWS::AccountId}"),
                "PLX_DOOR_JWKS_KEY": NAMES["jwks_object"],
                "PLX_DOOR_ENTRA": ref("Entra"),
                "PLX_DOOR_RESTRICTED_ROLE":
                    sub("arn:aws:iam::${AWS::AccountId}:role/" + NAMES["restricted_role"])}}}},
        "DoorVersion": {"Type": "AWS::Lambda::Version", "Properties": {
            "FunctionName": ref("Door")}},
        "DoorLive": {"Type": "AWS::Lambda::Alias", "Properties": {
            "FunctionName": ref("Door"), "Name": "live",
            "FunctionVersion": {"Fn::GetAtt": ["DoorVersion", "Version"]},
            "ProvisionedConcurrencyConfig": {"ProvisionedConcurrentExecutions": 2}}},
        "DoorUrl": {"Type": "AWS::Lambda::Url", "Properties": {
            "TargetFunctionArn": ref("DoorLive"), "AuthType": "AWS_IAM"}},
        "ApiMayCall": {"Type": "AWS::Lambda::Permission", "Properties": {
            "FunctionName": ref("DoorLive"), "Action": "lambda:InvokeFunctionUrl",
            "Principal": ref("ApiRoleArn"), "FunctionUrlAuthType": "AWS_IAM"}},
        "OwnerTopic": {"Type": "AWS::SNS::Topic", "Properties": {
            "TopicName": "plx-door-alarms",
            "Subscription": [{"Protocol": "email", "Endpoint": ref("OwnerEmail")}]}},
        "AlarmLines": {"Type": "AWS::Logs::MetricFilter", "DependsOn": ["DoorLogs"],
                       "Properties": {
            "LogGroupName": f"/aws/lambda/{NAMES['door_function']}", "FilterPattern": '{ $.alarm.name = "*" }',
            "MetricTransformations": [{"MetricNamespace": "PLX/Door", "MetricName": "Alarms",
                                       "MetricValue": "1"}]}},
        "AlarmToOwner": alarm_on_metric("plx-door-alarm", "Alarms", "PLX/Door", "OwnerTopic"),
        "ErrorsToOwner": {"Type": "AWS::CloudWatch::Alarm", "Properties": {
            "AlarmName": "plx-door-errors", "Namespace": "AWS/Lambda", "MetricName": "Errors",
            "Dimensions": [{"Name": "FunctionName", "Value": NAMES["door_function"]}],
            "Statistic": "Sum", "Period": 300, "EvaluationPeriods": 1, "Threshold": 1,
            "ComparisonOperator": "GreaterThanOrEqualToThreshold",
            "TreatMissingData": "notBreaching", "AlarmActions": [ref("OwnerTopic")]}},
        "KmsEventsToSecurityTooling": {"Type": "AWS::Events::Rule", "Properties": {
            "Name": "plx-kms-to-cutoff", "EventPattern": {
                "source": ["aws.kms"], "detail-type": ["AWS API Call via CloudTrail"],
                "resources": [ref("K1Arn"), ref("K2Arn")]},
            "Targets": [{"Id": "cutoff-bus", "Arn": ref("SecurityToolingBusArn"),
                         "RoleArn": {"Fn::GetAtt": ["ForwardRole", "Arn"]}}]}},
        "ForwardRole": {"Type": "AWS::IAM::Role", "Properties": {
            "RoleName": "plx-kms-event-forward",
            "AssumeRolePolicyDocument": {"Version": "2012-10-17", "Statement": [{
                "Effect": "Allow", "Principal": {"Service": "events.amazonaws.com"},
                "Action": "sts:AssumeRole"}]},
            "Policies": [{"PolicyName": "put", "PolicyDocument": {
                "Version": "2012-10-17", "Statement": [{
                    "Effect": "Allow", "Action": "events:PutEvents",
                    "Resource": ref("SecurityToolingBusArn")}]}}]}}}
    return {"AWSTemplateFormatVersion": "2010-09-09",
            "Description": "PLX record door (security plan v4): deployed as PLX-CryptoChange",
            "Parameters": p, "Resources": r,
            "Outputs": {"DoorUrl": {"Value": {"Fn::GetAtt": ["DoorUrl", "FunctionUrl"]}}}}


def lambda_role(name: str, statements: list) -> dict:
    return {"Type": "AWS::IAM::Role", "Properties": {
        "RoleName": name,
        "AssumeRolePolicyDocument": {"Version": "2012-10-17", "Statement": [{
            "Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
            "Action": "sts:AssumeRole"}]},
        "ManagedPolicyArns": ["arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"],
        "Policies": [{"PolicyName": "own", "PolicyDocument": {
            "Version": "2012-10-17", "Statement": statements}}]}}


def security_tooling() -> dict:
    p = {"CodeBucket": {"Type": "String"}, "CodeKey": {"Type": "String"},
         "CryptoAccountId": {"Type": "String"}, "TenantId": {"Type": "String"},
         "K1Arn": {"Type": "String"}, "K2Arn": {"Type": "String"},
         "BurstNormal": {"Type": "String", "Default": "",
                         "Description": "measured decrypts per 5 min; empty = burst rule unarmed"},
         "OwnerEmail": OWNER_EMAIL}
    fn = lambda name, handler, role, env, extra=None: {   # noqa: E731
        "Type": "AWS::Lambda::Function", "Properties": {
            "FunctionName": name, "Runtime": RUNTIME, "Architectures": ["arm64"],
            "Handler": handler, "MemorySize": 256, "Timeout": 30,
            "Role": {"Fn::GetAtt": [role, "Arn"]},
            "Code": {"S3Bucket": ref("CodeBucket"), "S3Key": ref("CodeKey")},
            "Environment": {"Variables": env}, **(extra or {})}}
    r = {
        "CopierRole": lambda_role("plx-jwks-copy", [{
            "Effect": "Allow", "Action": "s3:PutObject",
            "Resource": sub("arn:aws:s3:::" + NAMES["jwks_bucket_prefix"] + "${CryptoAccountId}/"
                            + NAMES["jwks_object"])}]),
        "Copier": fn("plx-jwks-copy", "operating.record_door.jwks_copy.handler", "CopierRole",
                     {"PLX_TENANT_ID": ref("TenantId"),
                      "PLX_JWKS_BUCKET": sub(NAMES["jwks_bucket_prefix"] + "${CryptoAccountId}")}),
        "Hourly": {"Type": "AWS::Events::Rule", "Properties": {
            "ScheduleExpression": "rate(1 hour)",
            "Targets": [{"Id": "copy", "Arn": {"Fn::GetAtt": ["Copier", "Arn"]}}]}},
        "HourlyMayInvoke": {"Type": "AWS::Lambda::Permission", "Properties": {
            "FunctionName": ref("Copier"), "Action": "lambda:InvokeFunction",
            "Principal": "events.amazonaws.com",
            "SourceArn": {"Fn::GetAtt": ["Hourly", "Arn"]}}},
        "CutoffTable": {"Type": "AWS::DynamoDB::Table", "Properties": {
            "TableName": NAMES["cutoff_table"], "BillingMode": "PAY_PER_REQUEST",
            "AttributeDefinitions": [{"AttributeName": "k", "AttributeType": "S"}],
            "KeySchema": [{"AttributeName": "k", "KeyType": "HASH"}],
            "TimeToLiveSpecification": {"AttributeName": "expires", "Enabled": True}}},
        "CutoffRole": lambda_role(NAMES["cutoff_role"], [
            {"Effect": "Allow", "Action": ["kms:DisableKey", "kms:DescribeKey"],
             "Resource": [ref("K1Arn"), ref("K2Arn")]},
            {"Effect": "Allow", "Action": ["dynamodb:GetItem", "dynamodb:UpdateItem",
                                           "dynamodb:ConditionCheckItem"],
             "Resource": {"Fn::GetAtt": ["CutoffTable", "Arn"]}}]),
        "Cutoff": fn("plx-key-cutoff", "operating.record_door.cutoff.handler", "CutoffRole",
                     {"PLX_CUTOFF": {"Fn::Sub": [
                         '{"keys": ["${K1Arn}", "${K2Arn}"], "state_table": "'
                         + NAMES["cutoff_table"] + '",'
                         ' "door_roles": ["arn:aws:iam::${CryptoAccountId}:role/'
                         + NAMES["door_role"] + '",'
                         ' "arn:aws:iam::${CryptoAccountId}:role/' + NAMES["restricted_role"]
                         + '"],'
                         ' "burst_normal": "${BurstNormal}", "burst_window_seconds": 300}',
                         {}]}},
                     {"ReservedConcurrentExecutions": 5}),
        "CutoffBus": {"Type": "AWS::Events::EventBus", "Properties": {"Name": "plx-kms-events"}},
        "CryptoMayPut": {"Type": "AWS::Events::EventBusPolicy", "Properties": {
            "EventBusName": ref("CutoffBus"), "StatementId": "crypto-account",
            "Statement": {"Effect": "Allow", "Principal": {"AWS": sub(
                "arn:aws:iam::${CryptoAccountId}:root")}, "Action": "events:PutEvents",
                "Resource": {"Fn::GetAtt": ["CutoffBus", "Arn"]}}}},
        "KmsEvents": {"Type": "AWS::Events::Rule", "Properties": {
            "EventBusName": ref("CutoffBus"),
            "EventPattern": {"source": ["aws.kms"]},
            "Targets": [{"Id": "cutoff", "Arn": {"Fn::GetAtt": ["Cutoff", "Arn"]}}]}},
        "KmsEventsMayInvoke": {"Type": "AWS::Lambda::Permission", "Properties": {
            "FunctionName": ref("Cutoff"), "Action": "lambda:InvokeFunction",
            "Principal": "events.amazonaws.com",
            "SourceArn": {"Fn::GetAtt": ["KmsEvents", "Arn"]}}},
        "OwnerTopic": {"Type": "AWS::SNS::Topic", "Properties": {
            "TopicName": "plx-security-alarms",
            "Subscription": [{"Protocol": "email", "Endpoint": ref("OwnerEmail")}]}},
        "CutoffLines": {"Type": "AWS::Logs::MetricFilter", "DependsOn": ["Cutoff"],
                        "Properties": {
            "LogGroupName": "/aws/lambda/plx-key-cutoff",
            "FilterPattern": '{ $.cutoff = "disable" }',
            "MetricTransformations": [{"MetricNamespace": "PLX/Cutoff",
                                       "MetricName": "Disables", "MetricValue": "1"}]}},
        "DisableToOwner": alarm_on_metric("plx-key-disabled", "Disables", "PLX/Cutoff",
                                          "OwnerTopic"),
        "CopierErrorsToOwner": {"Type": "AWS::CloudWatch::Alarm", "Properties": {
            "AlarmName": "plx-jwks-copy-errors", "Namespace": "AWS/Lambda",
            "MetricName": "Errors",
            "Dimensions": [{"Name": "FunctionName", "Value": "plx-jwks-copy"}],
            "Statistic": "Sum", "Period": 3600, "EvaluationPeriods": 1, "Threshold": 1,
            "ComparisonOperator": "GreaterThanOrEqualToThreshold",
            "TreatMissingData": "breaching", "AlarmActions": [ref("OwnerTopic")]}}}
    return {"AWSTemplateFormatVersion": "2010-09-09",
            "Description": "PLX Security Tooling: Entra key copier and KMS key cutoff",
            "Parameters": p, "Resources": r,
            "Outputs": {"BusArn": {"Value": {"Fn::GetAtt": ["CutoffBus", "Arn"]}}}}


def m365_pickup() -> dict:
    p = {"K1Arn": {"Type": "String"}, "CodeBucket": {"Type": "String"},
         "CodeKey": {"Type": "String"}, "OwnerEmail": OWNER_EMAIL}
    r = {
        "PickupRole": lambda_role(NAMES["pickup_role"], [
            {"Effect": "Allow", "Action": "secretsmanager:GetSecretValue",
             # made by Vince in CloudShell (VINCE-AWS-STEPS step 13), never by us
             "Resource": sub("arn:aws:secretsmanager:${AWS::Region}:${AWS::AccountId}:secret:"
                             "plx/mail-pickup/certificate-*")},
            {"Effect": "Allow", "Action": "kms:GenerateDataKey", "Resource": ref("K1Arn")}]),
        "Pickup": {"Type": "AWS::Lambda::Function", "Properties": {
            "FunctionName": "plx-mail-pickup", "Runtime": RUNTIME, "Architectures": ["arm64"],
            "Handler": "integrations.pickup.handler.handler", "MemorySize": 3008,
            "Timeout": 900, "Role": {"Fn::GetAtt": ["PickupRole", "Arn"]},
            "ReservedConcurrentExecutions": 4,
            "Code": {"S3Bucket": ref("CodeBucket"), "S3Key": ref("CodeKey")}}},
        "DailySweep": {"Type": "AWS::Events::Rule", "Properties": {
            "ScheduleExpression": "rate(1 day)", "State": "DISABLED",
            "Targets": [{"Id": "sweep", "Arn": {"Fn::GetAtt": ["Pickup", "Arn"]}}]}},
        "OwnerTopic": {"Type": "AWS::SNS::Topic", "Properties": {
            "TopicName": "plx-pickup-alarms",
            "Subscription": [{"Protocol": "email", "Endpoint": ref("OwnerEmail")}]}},
        "PickupErrors": {"Type": "AWS::CloudWatch::Alarm", "Properties": {
            "AlarmName": "plx-pickup-errors", "Namespace": "AWS/Lambda",
            "MetricName": "Errors",
            "Dimensions": [{"Name": "FunctionName", "Value": "plx-mail-pickup"}],
            "Statistic": "Sum", "Period": 3600, "EvaluationPeriods": 1, "Threshold": 1,
            "ComparisonOperator": "GreaterThanOrEqualToThreshold",
            "TreatMissingData": "notBreaching", "AlarmActions": [ref("OwnerTopic")]}}}
    return {"AWSTemplateFormatVersion": "2010-09-09",
            "Description": "PLX M365 account: mail pickup (encrypt-only, Exchange-scoped); "
                           "the schedule is created DISABLED",
            "Parameters": p, "Resources": r}


TEMPLATES = {"crypto-door.cfn.json": crypto_door, "security-tooling.cfn.json": security_tooling,
             "m365-pickup.cfn.json": m365_pickup}


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--resolve", type=Path, metavar="OUT_DIR",
                    help="fill the server role from instance metadata (or PLX_SERVER_ROLE) and write here; refuses if unresolved")
    args = ap.parse_args(argv)
    out = OUT
    if args.resolve:
        import server_role
        NAMES["workbench_role"] = server_role.resolve()
        out = args.resolve.resolve()
        if out == REPO or REPO in out.parents:
            raise SystemExit(f"--resolve OUT_DIR must be outside the repo ({REPO}): the resolved role name is never committed")
    out.mkdir(parents=True, exist_ok=True)
    for name, make in TEMPLATES.items():
        (out / name).write_text(json.dumps(make(), indent=1) + "\n", "utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
