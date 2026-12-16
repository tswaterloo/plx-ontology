#!/usr/bin/env python3
"""The AWS side of the doors as one CloudFormation template: one KMS key per data class with
a key policy that only named roles may use, separate roles for the app, the operator door and
restores, and CloudTrail alarms that tell a routine key refresh from a bulk decrypt or a
stranger. Nothing here calls AWS; an AWS administrator uploads the file
(docs/data-protection-doors.md item 3 lists every click).

    python3 deploy/ops/doors/aws_template.py            # print the template
    python3 deploy/ops/doors/aws_template.py --write    # refresh deploy/ops/doors/aws/plx-doors.cfn.json

The classes and the encryption-context keys come from operating/crypto (defined once there);
a test fails when the committed file differs from what this prints.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from operating.crypto.classes import DataClass  # noqa: E402
from operating.crypto.keys import wrap_context  # noqa: E402

OUT = HERE / "aws" / "plx-doors.cfn.json"
CONTEXT_KEYS = sorted(wrap_context(DataClass.COMMS, "s", "p", b"\0" * 16))
# The v1 per-class keys. The Restricted class (K2, opened only by the per-grant Restricted role
# with a grant_id session tag: operating/crypto_service/grants.py) is not in this template: its
# key policy is written with the v3 K1/K2/K3 policies and needs a named human's approval.
# Restricted (K2) and Confidential (the record door's K1 class, security plan v4) are not in
# this one-account v1 template: their keys are in the v4 Crypto account's template
# (deploy/aws/org, ``crypto.cfn.json``)
TEMPLATE_CLASSES = [c for c in DataClass if c not in (DataClass.RESTRICTED,
                                                        DataClass.CONFIDENTIAL)]
SYMMETRIC = [c for c in TEMPLATE_CLASSES if c is not DataClass.BACKUP]
ROLE_NAMES = {"app": "plx-workbench-app", "operator": "plx-operator-door", "restore": "plx-restore"}
# key administration without any use of the key: administrators manage, never decrypt
ADMIN_ACTIONS = ["kms:Create*", "kms:Describe*", "kms:Enable*", "kms:List*", "kms:Put*",
                 "kms:Update*", "kms:Revoke*", "kms:Disable*", "kms:Get*", "kms:Delete*",
                 "kms:TagResource", "kms:UntagResource", "kms:ScheduleKeyDeletion",
                 "kms:CancelKeyDeletion", "kms:RotateKeyOnDemand"]
USE_ACTIONS = ["kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey*", "kms:ReEncrypt*"]
APP_CRYPTO = ["kms:Decrypt", "kms:GenerateDataKey", "kms:ReEncryptFrom", "kms:ReEncryptTo"]
APP_SYMMETRIC = APP_CRYPTO + ["kms:DescribeKey"]


def cap(c: DataClass) -> str:
    return c.value.capitalize()


def key_id(c: DataClass) -> str:
    return f"{cap(c)}Key"


def role_arn(which: str) -> dict:
    return {"Fn::Sub": f"arn:${{AWS::Partition}}:iam::${{AWS::AccountId}}:role/{ROLE_NAMES[which]}"}


def network_guard() -> dict:
    """Requests count only from the box: through the KMS VPC endpoint, or from its fixed IP."""
    return {"Fn::If": ["UseVpce",
                       {"StringEquals": {"aws:SourceVpce": {"Ref": "KmsVpceId"}}},
                       {"IpAddress": {"aws:SourceIp": {"Fn::Sub": "${BoxEgressIp}/32"}}}]}


def merged(*conditions: dict) -> dict:
    """A statement's Condition from several blocks (Fn::If blocks stay whole under their own
    operator, so the guard is written into each branch)."""
    plain = {}
    for block in conditions:
        for op, body in block.items():
            plain.setdefault(op, {}).update(body)
    return plain


def guarded(plain: dict) -> dict:
    return {"Fn::If": ["UseVpce",
                       merged(plain, {"StringEquals": {"aws:SourceVpce": {"Ref": "KmsVpceId"}}}),
                       merged(plain, {"IpAddress": {"aws:SourceIp": {"Fn::Sub": "${BoxEgressIp}/32"}}})]}


def context_conditions(c: DataClass) -> dict:
    return {"StringEquals": {f"kms:EncryptionContext:plx:class": c.value},
            "ForAllValues:StringEquals": {"kms:EncryptionContextKeys": CONTEXT_KEYS},
            "Null": {"kms:EncryptionContext:plx:class": "false"}}


def admin_statement() -> dict:
    return {"Sid": "KeyAdministrationNeverUse", "Effect": "Allow",
            "Principal": {"AWS": [{"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:root"},
                                  {"Ref": "KeyAdminArn"}]},
            "Action": ADMIN_ACTIONS, "Resource": "*"}


def deny_others(allowed: list) -> dict:
    return {"Sid": "NobodyElseUsesTheKey", "Effect": "Deny", "Principal": {"AWS": "*"},
            "Action": USE_ACTIONS, "Resource": "*",
            "Condition": {"ArnNotEquals": {"aws:PrincipalArn": allowed}}}


def deny_grants() -> dict:
    return {"Sid": "NoGrants", "Effect": "Deny", "Principal": {"AWS": "*"},
            "Action": ["kms:CreateGrant"], "Resource": "*"}


def symmetric_key(c: DataClass) -> dict:
    statements = [
        admin_statement(),
        {"Sid": "AppUsesItsClassFromTheBox", "Effect": "Allow",
         "Principal": {"AWS": role_arn("app")}, "Action": APP_CRYPTO, "Resource": "*",
         "Condition": guarded(context_conditions(c))},
        {"Sid": "AppDescribesTheKeyFromTheBox", "Effect": "Allow",
         "Principal": {"AWS": role_arn("app")}, "Action": ["kms:DescribeKey"], "Resource": "*",
         "Condition": network_guard()},
        {"Fn::If": ["OperatorDoorOpen",
                    {"Sid": "OperatorDoorDecryptsFromTheBox", "Effect": "Allow",
                     "Principal": {"AWS": role_arn("operator")},
                     "Action": ["kms:Decrypt"], "Resource": "*",
                     "Condition": guarded(context_conditions(c))},
                    {"Ref": "AWS::NoValue"}]},
        deny_others({"Fn::If": ["OperatorDoorOpen", [role_arn("app"), role_arn("operator")],
                                [role_arn("app")]]}),
        deny_grants()]
    return {"Type": "AWS::KMS::Key", "DeletionPolicy": "Retain", "UpdateReplacePolicy": "Retain",
            "DependsOn": ["AppRole", "OperatorRole"],
            "Properties": {"Description": f"PLX {c.value} class key (one key per class)",
                           "KeySpec": "SYMMETRIC_DEFAULT", "KeyUsage": "ENCRYPT_DECRYPT",
                           "EnableKeyRotation": True, "PendingWindowInDays": 30,
                           "KeyPolicy": {"Version": "2012-10-17", "Statement": statements}}}


def backup_key() -> dict:
    opener = {"Fn::If": ["BackupOpenedByApp", role_arn("app"), role_arn("restore")]}
    statements = [
        admin_statement(),
        {"Sid": "AppReadsThePublicKey", "Effect": "Allow", "Principal": {"AWS": role_arn("app")},
         "Action": ["kms:GetPublicKey", "kms:DescribeKey"], "Resource": "*"},
        {"Sid": "OnlyTheOpenerDecrypts", "Effect": "Allow", "Principal": {"AWS": opener},
         "Action": ["kms:Decrypt"], "Resource": "*",
         "Condition": {"StringEquals": {"kms:EncryptionAlgorithm": "RSAES_OAEP_SHA_256"}}},
        deny_others([opener]),
        deny_grants()]
    return {"Type": "AWS::KMS::Key", "DeletionPolicy": "Retain", "UpdateReplacePolicy": "Retain",
            "DependsOn": ["AppRole", "RestoreRole"],
            "Properties": {"Description": "PLX backup class key (writers seal with the public half)",
                           "KeySpec": "RSA_4096", "KeyUsage": "ENCRYPT_DECRYPT",
                           "PendingWindowInDays": 30,
                           "KeyPolicy": {"Version": "2012-10-17", "Statement": statements}}}


def _policy(name: str, role: str, statements: list) -> dict:
    """A role's permissions as their own resource: the roles exist before the keys (KMS refuses
    a key policy naming a role that does not exist), the permissions after them."""
    return {"Type": "AWS::IAM::RolePolicy", "Properties": {
        "RoleName": {"Ref": role}, "PolicyName": name,
        "PolicyDocument": {"Version": "2012-10-17", "Statement": statements}}}


def _trust(principal: dict, condition: dict | None = None) -> dict:
    statement = {"Effect": "Allow", "Principal": principal, "Action": "sts:AssumeRole"}
    if condition:
        statement["Condition"] = condition
    return {"Version": "2012-10-17", "Statement": [statement]}


def roles() -> dict:
    sym = [{"Fn::GetAtt": [key_id(c), "Arn"]} for c in SYMMETRIC]
    backup = {"Fn::GetAtt": [key_id(DataClass.BACKUP), "Arn"]}
    root = {"AWS": {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:root"}}
    return {
        "AppRole": {"Type": "AWS::IAM::Role", "Properties": {
            "RoleName": ROLE_NAMES["app"],
            "Description": "The Workbench server (instance profile). Reached only by root and the "
                           "API's user on the box (doors.py imds).",
            "AssumeRolePolicyDocument": _trust({"Service": "ec2.amazonaws.com"})}},
        "AppPolicy": _policy("plx-app", "AppRole", [
            {"Sid": "ClassKeys", "Effect": "Allow", "Action": APP_SYMMETRIC,
             "Resource": sym, "Condition": network_guard()},
            {"Sid": "BackupPublicKey", "Effect": "Allow",
             "Action": ["kms:GetPublicKey", "kms:DescribeKey"], "Resource": backup},
            {"Fn::If": ["BackupOpenedByApp",
                        {"Sid": "BackupOpen", "Effect": "Allow", "Action": "kms:Decrypt",
                         "Resource": backup, "Condition": network_guard()},
                        {"Ref": "AWS::NoValue"}]},
            {"Sid": "Secrets", "Effect": "Allow", "Action": "secretsmanager:GetSecretValue",
             "Resource": {"Fn::Sub": "arn:${AWS::Partition}:secretsmanager:${AWS::Region}:"
                                     "${AWS::AccountId}:secret:plx/*"}}]),
        "AppInstanceProfile": {"Type": "AWS::IAM::InstanceProfile", "Properties": {
            "InstanceProfileName": ROLE_NAMES["app"], "Roles": [{"Ref": "AppRole"}]}},
        "OperatorUser": {"Type": "AWS::IAM::User", "Properties": {
            "UserName": ROLE_NAMES["operator"],
            "Policies": [{"PolicyName": "assume-operator-door", "PolicyDocument": {
                "Version": "2012-10-17", "Statement": [
                    {"Effect": "Allow", "Action": "sts:AssumeRole",
                     "Resource": role_arn("operator"), "Condition": network_guard()}]}}]}},
        "OperatorRole": {"Type": "AWS::IAM::Role", "Properties": {
            "RoleName": ROLE_NAMES["operator"], "MaxSessionDuration": 3600,
            "Description": "The operator door (developers and coding agents, every read logged). "
                           "Closed by OperatorDoorOpen=false.",
            "AssumeRolePolicyDocument": _trust({"AWS": {"Fn::GetAtt": ["OperatorUser", "Arn"]}},
                                               network_guard())}},
        "OperatorPolicy": _policy("operator-door", "OperatorRole", [
            {"Effect": "Allow", "Action": ["kms:Decrypt", "kms:DescribeKey"],
             "Resource": sym, "Condition": network_guard()}]),
        "RestoreRole": {"Type": "AWS::IAM::Role", "Properties": {
            "RoleName": ROLE_NAMES["restore"], "MaxSessionDuration": 3600,
            "Description": "Opens sealed backups at restore time only; a person with MFA assumes it.",
            "AssumeRolePolicyDocument": _trust(root, {"Bool": {"aws:MultiFactorAuthPresent": "true"}})}},
        "RestorePolicy": _policy("restore", "RestoreRole", [
            {"Effect": "Allow", "Action": "kms:Decrypt", "Resource": backup}]),
    }


def _filter_or(field: str, values: list) -> str:
    return "(" + " || ".join(f'{field} = "{v}"' for v in values) + ")"


def _issuer(which: str) -> str:
    return f"arn:${{AWS::Partition}}:iam::${{AWS::AccountId}}:role/{ROLE_NAMES[which]}"


ISSUER = "$.userIdentity.sessionContext.sessionIssuer.arn"
KEY_EVENTS = '($.eventSource = "kms.amazonaws.com")'
ON_OUR_KEYS = "(" + " || ".join(f'$.resources[0].ARN = "${{{key_id(c)}.Arn}}"'
                                for c in TEMPLATE_CLASSES) + ")"
CRYPTO = _filter_or("$.eventName", ["Decrypt", "Encrypt", "GenerateDataKey*", "ReEncrypt*"])
CHANGES = {
    "KeyOrTrailChanged": ["PutKeyPolicy", "ScheduleKeyDeletion", "DisableKey", "CreateGrant",
                          "UpdateAlias", "DeleteAlias", "ImportKeyMaterial", "StopLogging",
                          "DeleteTrail", "UpdateTrail", "PutEventSelectors"],
    "HostDoorChanged": ["ModifyInstanceMetadataOptions", "AssociateIamInstanceProfile",
                        "ReplaceIamInstanceProfileAssociation", "UpdateAssumeRolePolicy",
                        "PutRolePolicy", "AttachRolePolicy", "CreateAccessKey"],
    "BreakGlassUsed": ["StartSession", "SendCommand", "SendSerialConsoleSSHPublicKey"],
}


def alarms() -> dict:
    """name -> (filter pattern as a Fn::Sub string, threshold reference, what it means)."""
    out = {
        "KeyUsedByAnotherPrincipal": (
            f"{{ {KEY_EVENTS} && {ON_OUR_KEYS} && {CRYPTO} && ({ISSUER} != \"{_issuer('app')}\") "
            f"&& ({ISSUER} != \"{_issuer('operator')}\") && ({ISSUER} != \"{_issuer('restore')}\") }}",
            0, "a key was used by a principal that is not the app, the door or restore"),
        "OperatorDoorUsed": (
            f"{{ {KEY_EVENTS} && ({ISSUER} = \"{_issuer('operator')}\") }}", 0,
            "the operator door decrypted (expected during the agents' window, never after it)"),
        "RestoreRoleUsed": (
            f"{{ ({ISSUER} = \"{_issuer('restore')}\") }}", 0, "the restore role was used"),
        "KeyAccessDenied": (
            f"{{ {KEY_EVENTS} && ($.errorCode = \"AccessDenied*\") }}", 0,
            "KMS refused a call: credentials used off the box, a closed door, or a probe"),
        "AppRoleUsedOffTheBox": (
            "${OffBoxPattern}", 0, "the app's credentials were used from somewhere other than the box"),
    }
    for name, events in CHANGES.items():
        out[name] = (f"{{ {_filter_or('$.eventName', events)} }}", 0, "a door changed: " +
                     ", ".join(events))
    for c in SYMMETRIC:
        out[f"BulkDecrypt{cap(c)}"] = (
            f"{{ ($.eventName = \"Decrypt\") && ({ISSUER} = \"{_issuer('app')}\") && "
            f"($.resources[0].ARN = \"${{{key_id(c)}.Arn}}\") }}",
            {"Ref": f"RoutineDecryptsPer5Min{cap(c)}"},
            f"the app decrypted more {c.value} keys in 5 minutes than its routine refresh does")
    return out


def monitoring() -> dict:
    res: dict = {
        "AlertTopic": {"Type": "AWS::SNS::Topic", "Properties": {"TopicName": "plx-doors-alerts"}},
        "AlertEmailSubscription": {"Type": "AWS::SNS::Subscription", "Properties": {
            "Protocol": "email", "Endpoint": {"Ref": "AlertEmail"}, "TopicArn": {"Ref": "AlertTopic"}}},
        "TrailBucket": {"Type": "AWS::S3::Bucket", "Condition": "MakeTrail",
                        "DeletionPolicy": "Retain", "UpdateReplacePolicy": "Retain",
                        "Properties": {"PublicAccessBlockConfiguration": {
                            "BlockPublicAcls": True, "BlockPublicPolicy": True,
                            "IgnorePublicAcls": True, "RestrictPublicBuckets": True},
                            "BucketEncryption": {"ServerSideEncryptionConfiguration": [
                                {"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}}},
        "TrailBucketPolicy": {"Type": "AWS::S3::BucketPolicy", "Condition": "MakeTrail",
                              "Properties": {"Bucket": {"Ref": "TrailBucket"}, "PolicyDocument": {
                                  "Version": "2012-10-17", "Statement": [
                                      {"Effect": "Allow",
                                       "Principal": {"Service": "cloudtrail.amazonaws.com"},
                                       "Action": "s3:GetBucketAcl",
                                       "Resource": {"Fn::GetAtt": ["TrailBucket", "Arn"]}},
                                      {"Effect": "Allow",
                                       "Principal": {"Service": "cloudtrail.amazonaws.com"},
                                       "Action": "s3:PutObject",
                                       "Resource": {"Fn::Sub": "${TrailBucket.Arn}/AWSLogs/${AWS::AccountId}/*"},
                                       "Condition": {"StringEquals": {
                                           "s3:x-amz-acl": "bucket-owner-full-control"}}}]}}},
        "TrailLogGroup": {"Type": "AWS::Logs::LogGroup", "Condition": "MakeTrail",
                          "Properties": {"LogGroupName": {"Ref": "TrailLogGroupName"},
                                         "RetentionInDays": 365}},
        "TrailToLogsRole": {"Type": "AWS::IAM::Role", "Condition": "MakeTrail", "Properties": {
            "AssumeRolePolicyDocument": {"Version": "2012-10-17", "Statement": [
                {"Effect": "Allow", "Principal": {"Service": "cloudtrail.amazonaws.com"},
                 "Action": "sts:AssumeRole"}]},
            "Policies": [{"PolicyName": "logs", "PolicyDocument": {"Version": "2012-10-17",
                "Statement": [{"Effect": "Allow",
                               "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                               "Resource": {"Fn::GetAtt": ["TrailLogGroup", "Arn"]}}]}}]}},
        "Trail": {"Type": "AWS::CloudTrail::Trail", "Condition": "MakeTrail",
                  "DependsOn": ["TrailBucketPolicy"], "Properties": {
                      "TrailName": "plx-doors", "IsLogging": True, "IsMultiRegionTrail": True,
                      "IncludeGlobalServiceEvents": True, "EnableLogFileValidation": True,
                      "S3BucketName": {"Ref": "TrailBucket"},
                      "CloudWatchLogsLogGroupArn": {"Fn::GetAtt": ["TrailLogGroup", "Arn"]},
                      "CloudWatchLogsRoleArn": {"Fn::GetAtt": ["TrailToLogsRole", "Arn"]},
                      "EventSelectors": [{"ReadWriteType": "All",
                                          "IncludeManagementEvents": True}]}},
    }
    for name, (pattern, threshold, meaning) in alarms().items():
        sub = {"Fn::Sub": pattern} if "${" in pattern else pattern
        if pattern == "${OffBoxPattern}":
            sub = {"Fn::If": ["UseVpce",
                              {"Fn::Sub": f"{{ ({ISSUER} = \"{_issuer('app')}\") && "
                                          "($.vpcEndpointId != \"${KmsVpceId}\") && "
                                          "($.eventSource = \"kms.amazonaws.com\") }"},
                              {"Fn::Sub": f"{{ ({ISSUER} = \"{_issuer('app')}\") && "
                                          "($.sourceIPAddress != \"${BoxEgressIp}\") }"}]}
        res[f"{name}Filter"] = {"Type": "AWS::Logs::MetricFilter", "Properties": {
            "LogGroupName": {"Fn::If": ["MakeTrail", {"Ref": "TrailLogGroup"},
                                        {"Ref": "TrailLogGroupName"}]},
            "FilterPattern": sub,
            "MetricTransformations": [{"MetricNamespace": "PLX/Doors", "MetricName": name,
                                       "MetricValue": "1", "DefaultValue": 0}]}}
        res[f"{name}Alarm"] = {"Type": "AWS::CloudWatch::Alarm", "Properties": {
            "AlarmName": f"plx-doors-{name}", "AlarmDescription": meaning,
            "Namespace": "PLX/Doors", "MetricName": name, "Statistic": "Sum", "Period": 300,
            "EvaluationPeriods": 1, "Threshold": threshold,
            "ComparisonOperator": "GreaterThanThreshold", "TreatMissingData": "notBreaching",
            "AlarmActions": [{"Ref": "AlertTopic"}]}}
    return res


def template() -> dict:
    params = {
        "NetworkGuard": {"Type": "String", "AllowedValues": ["vpce", "sourceip"],
                         "Description": "vpce: KMS is reached through an interface VPC endpoint "
                                        "(recommended); sourceip: through the box's fixed public IP"},
        "KmsVpceId": {"Type": "String", "Default": "",
                      "Description": "vpce-... of the KMS interface endpoint (NetworkGuard=vpce)"},
        "BoxEgressIp": {"Type": "String", "Default": "",
                        "Description": "the box's Elastic IP, e.g. 203.0.113.7 (NetworkGuard=sourceip)"},
        "KeyAdminArn": {"Type": "String",
                        "Description": "the IAM user or role that administers the keys; it can "
                                       "never decrypt"},
        "OperatorDoorOpen": {"Type": "String", "AllowedValues": ["true", "false"],
                             "Default": "true",
                             "Description": "false closes the operator door in every key policy"},
        "BackupOpenedBy": {"Type": "String", "AllowedValues": ["restore-role", "app-role"],
                           "Default": "restore-role",
                           "Description": "who may open sealed backups "
                                          "(devloop/DECISIONS/open-doors-1201-restore-role.md)"},
        "AlertEmail": {"Type": "String", "Description": "where the door alarms go"},
        "MakeTrail": {"Type": "String", "AllowedValues": ["true", "false"], "Default": "true",
                      "Description": "false when the account already has a trail that sends "
                                     "read and write management events to TrailLogGroupName"},
        "TrailLogGroupName": {"Type": "String", "Default": "plx-doors-cloudtrail"},
    }
    for c in SYMMETRIC:
        params[f"RoutineDecryptsPer5Min{cap(c)}"] = {
            "Type": "Number", "MinValue": 1,
            "Description": f"the most {c.value} Decrypt calls the app makes in 5 minutes when "
                           "nothing unusual happens (measured from 14 days of CloudTrail; no "
                           "default on purpose)"}
    conditions = {
        "UseVpce": {"Fn::Equals": [{"Ref": "NetworkGuard"}, "vpce"]},
        "OperatorDoorOpen": {"Fn::Equals": [{"Ref": "OperatorDoorOpen"}, "true"]},
        "BackupOpenedByApp": {"Fn::Equals": [{"Ref": "BackupOpenedBy"}, "app-role"]},
        "MakeTrail": {"Fn::Equals": [{"Ref": "MakeTrail"}, "true"]},
    }
    resources: dict = {key_id(c): symmetric_key(c) for c in SYMMETRIC}
    resources[key_id(DataClass.BACKUP)] = backup_key()
    for c in TEMPLATE_CLASSES:
        resources[f"{key_id(c)}Alias"] = {"Type": "AWS::KMS::Alias", "Properties": {
            "AliasName": f"alias/plx-{c.value}", "TargetKeyId": {"Ref": key_id(c)}}}
    resources.update(roles())
    resources.update(monitoring())
    outputs = {f"{key_id(c)}Arn": {"Value": {"Fn::GetAtt": [key_id(c), "Arn"]}} for c in TEMPLATE_CLASSES}
    outputs["InstanceProfile"] = {"Value": {"Ref": "AppInstanceProfile"}}
    return {"AWSTemplateFormatVersion": "2010-09-09",
            "Description": "PLX Workbench doors: class keys, app/operator/restore roles, alarms",
            "Parameters": params, "Conditions": conditions, "Resources": resources,
            "Outputs": outputs}


def text() -> str:
    return json.dumps(template(), indent=1, sort_keys=True, separators=(",", ":")) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--write", action="store_true")
    args = ap.parse_args(argv)
    if args.write:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(text())
        print(f"wrote {OUT}")
    else:
        sys.stdout.write(text())
    return 0


if __name__ == "__main__":
    sys.exit(main())
