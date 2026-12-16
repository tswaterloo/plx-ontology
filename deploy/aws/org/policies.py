#!/usr/bin/env python3
"""The SCPs, RCPs, KMS key policies and role policies of the AWS layout (security plan v4,
part C), written to ``policies/*.json`` from ``names.json`` (the one place role, account and
resource names live). The checklist pastes these files (``build_checklist.py``) and the tests
check them; ``<ORG_ID>``-style placeholders stay for the values Vince's steps create.

    python3 deploy/aws/org/policies.py
"""
from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
NAMES = json.loads((HERE / "names.json").read_text("utf-8"))
OUT = HERE / "policies"

CRYPTO = "<CRYPTO_ACCOUNT_ID>"
M365 = "<M365_ACCOUNT_ID>"
TOOLING = "<SECURITY_TOOLING_ACCOUNT_ID>"
PROD = NAMES["prod_app_account"]
REGION = NAMES["region"]
CC = ("arn:aws:iam::*:role/aws-reserved/sso.amazonaws.com/*AWSReservedSSO_"
      f"{NAMES['crypto_change_permission_set']}_*")
SVC = "arn:aws:iam::*:role/aws-service-role/*"


def role(account: str, key: str) -> str:
    return f"arn:aws:iam::{account}:role/{NAMES[key]}"


CONTEXT = {"ForAllValues:StringEquals": {"kms:EncryptionContextKeys": ["class", "month",
                                                                      "purpose"]}}
ADMIN = ["kms:Create*", "kms:Describe*", "kms:Enable*", "kms:List*", "kms:Put*", "kms:Update*",
         "kms:Revoke*", "kms:Disable*", "kms:Get*", "kms:Delete*", "kms:TagResource",
         "kms:UntagResource", "kms:ScheduleKeyDeletion", "kms:CancelKeyDeletion",
         "kms:RotateKeyOnDemand"]


def key_policy(decrypter: str, writers: list[str], grant_only: bool) -> dict:
    decrypt = {"Sid": "DecryptOnlyUnderAGrant" if grant_only else "DecryptOnlyClassMonthPurpose",
               "Effect": "Allow", "Principal": {"AWS": [decrypter]}, "Action": "kms:Decrypt",
               "Resource": "*",
               "Condition": {**CONTEXT, "Null": {"kms:EncryptionContext:class": "false",
                                                 **({"aws:PrincipalTag/grant_id": "false"}
                                                    if grant_only else {})}}}
    return {"Version": "2012-10-17", "Id": "plx", "Statement": [
        {"Sid": "KeyAdministrationNeverUse", "Effect": "Allow",
         "Principal": {"AWS": f"arn:aws:iam::{CRYPTO}:root"}, "Action": ADMIN, "Resource": "*",
         "Condition": {"ArnLike": {"aws:PrincipalArn": CC.replace("*:role", f"{CRYPTO}:role", 1)}}},
        {"Sid": "Cutoff", "Effect": "Allow", "Principal": {"AWS": role(TOOLING, "cutoff_role")},
         "Action": ["kms:DisableKey", "kms:DescribeKey"], "Resource": "*"},
        decrypt,
        {"Sid": "WritersGenerateOnly", "Effect": "Allow", "Principal": {"AWS": writers},
         "Action": ["kms:GenerateDataKey", "kms:DescribeKey"], "Resource": "*",
         "Condition": CONTEXT},
        {"Sid": "RewrapEncryptOnly", "Effect": "Allow",
         "Principal": {"AWS": role(PROD, "rewrap_role")},
         "Action": ["kms:Encrypt", "kms:DescribeKey"], "Resource": "*", "Condition": CONTEXT}]}


def documents() -> dict[str, dict]:
    except_cc = {"ArnNotLike": {"aws:PrincipalArn": [CC]}}
    return {
        "scp-plx-baseline.json": {"Version": "2012-10-17", "Statement": [
            {"Sid": "NoLeavingTheOrg", "Effect": "Deny",
             "Action": "organizations:LeaveOrganization", "Resource": "*"},
            {"Sid": "NoRootUser", "Effect": "Deny", "Action": "*", "Resource": "*",
             "Condition": {"StringLike": {"aws:PrincipalArn": "arn:aws:iam::*:root"}}},
            {"Sid": "NoLoggingChanges", "Effect": "Deny", "Action": [
                "cloudtrail:StopLogging", "cloudtrail:DeleteTrail", "cloudtrail:UpdateTrail",
                "cloudtrail:PutEventSelectors", "cloudtrail:PutInsightSelectors",
                "guardduty:DeleteDetector", "guardduty:UpdateDetector",
                "guardduty:DisassociateFromAdministratorAccount",
                "guardduty:DisassociateFromMasterAccount", "guardduty:StopMonitoringMembers",
                "config:DeleteConfigurationRecorder", "config:StopConfigurationRecorder",
                "config:DeleteDeliveryChannel"], "Resource": "*"},
            {"Sid": "NoIamUsersOrAccessKeys", "Effect": "Deny", "Action": [
                "iam:CreateUser", "iam:CreateAccessKey", "iam:CreateLoginProfile"],
             "Resource": "*"},
            {"Sid": "OneRegion", "Effect": "Deny", "NotAction": [
                "iam:*", "organizations:*", "sts:*", "sso:*", "account:*", "support:*",
                "budgets:*", "ce:*", "cur:*", "health:*", "trustedadvisor:*", "route53:*",
                "route53domains:*", "cloudfront:*", "waf:*", "wafv2:*", "shield:*",
                "globalaccelerator:*", "pricing:*", "billing:*", "aws-portal:*", "tax:*",
                "payments:*", "freetier:*", "notifications:*"], "Resource": "*",
             "Condition": {"StringNotEquals": {"aws:RequestedRegion": REGION}}}]},
        "scp-plx-crypto-lock.json": {"Version": "2012-10-17", "Statement": [
            {"Sid": "KeyChangesOnlyByCryptoChange", "Effect": "Deny", "Action": [
                "kms:CreateKey", "kms:PutKeyPolicy", "kms:CreateGrant", "kms:RevokeGrant",
                "kms:RetireGrant", "kms:ScheduleKeyDeletion", "kms:CancelKeyDeletion",
                "kms:EnableKey", "kms:CreateAlias", "kms:UpdateAlias", "kms:DeleteAlias",
                "kms:DisableKeyRotation", "kms:ImportKeyMaterial",
                "kms:DeleteImportedKeyMaterial", "kms:ReplicateKey", "kms:UpdatePrimaryRegion",
                "kms:TagResource", "kms:UntagResource"], "Resource": "*",
             "Condition": except_cc},
            {"Sid": "KeyDisableOnlyByCryptoChangeOrCutoff", "Effect": "Deny",
             "Action": "kms:DisableKey", "Resource": "*", "Condition": {"ArnNotLike": {
                 "aws:PrincipalArn": [CC, f"arn:aws:iam::*:role/{NAMES['cutoff_role']}"]}}},
            {"Sid": "DoorCodeOnlyByCryptoChange", "Effect": "Deny", "Action": [
                "lambda:CreateFunction", "lambda:DeleteFunction", "lambda:UpdateFunctionCode",
                "lambda:UpdateFunctionConfiguration", "lambda:PublishVersion",
                "lambda:CreateAlias", "lambda:UpdateAlias", "lambda:DeleteAlias",
                "lambda:AddPermission", "lambda:RemovePermission",
                "lambda:CreateFunctionUrlConfig", "lambda:UpdateFunctionUrlConfig",
                "lambda:DeleteFunctionUrlConfig", "lambda:PutFunctionCodeSigningConfig",
                "lambda:DeleteFunctionCodeSigningConfig", "lambda:CreateCodeSigningConfig",
                "lambda:UpdateCodeSigningConfig", "lambda:DeleteCodeSigningConfig",
                "lambda:PutFunctionConcurrency", "lambda:PutRuntimeManagementConfig",
                "lambda:CreateEventSourceMapping", "lambda:UpdateEventSourceMapping"],
             "Resource": "*", "Condition": except_cc},
            {"Sid": "RolesOnlyByCryptoChange", "Effect": "Deny", "Action": [
                "iam:CreateRole", "iam:DeleteRole", "iam:UpdateRole",
                "iam:UpdateAssumeRolePolicy", "iam:PutRolePolicy", "iam:DeleteRolePolicy",
                "iam:AttachRolePolicy", "iam:DetachRolePolicy", "iam:PutRolePermissionsBoundary",
                "iam:DeleteRolePermissionsBoundary", "iam:CreatePolicy",
                "iam:CreatePolicyVersion", "iam:DeletePolicy", "iam:DeletePolicyVersion",
                "iam:SetDefaultPolicyVersion", "iam:PassRole", "iam:TagRole", "iam:UntagRole"],
             "Resource": "*", "Condition": {"ArnNotLike": {"aws:PrincipalArn": [CC, SVC]}}},
            {"Sid": "LogsStay", "Effect": "Deny", "Action": [
                "logs:DeleteLogGroup", "logs:DeleteLogStream", "logs:PutRetentionPolicy",
                "logs:DeleteRetentionPolicy", "logs:DeleteSubscriptionFilter",
                "logs:DisassociateKmsKey"], "Resource": "*", "Condition": except_cc},
            {"Sid": "StateTableStays", "Effect": "Deny", "Action": [
                "dynamodb:DeleteTable", "dynamodb:UpdateTable", "dynamodb:UpdateTimeToLive",
                "dynamodb:DeleteResourcePolicy", "dynamodb:PutResourcePolicy",
                "dynamodb:RestoreTableToPointInTime"], "Resource": "*",
             "Condition": except_cc}]},
        "scp-plx-crypto-no-internet.json": {"Version": "2012-10-17", "Statement": [
            {"Sid": "NoInternetPath", "Effect": "Deny", "Action": [
                "ec2:CreateInternetGateway", "ec2:AttachInternetGateway",
                "ec2:CreateEgressOnlyInternetGateway", "ec2:CreateNatGateway",
                "ec2:CreateVpcPeeringConnection", "ec2:AcceptVpcPeeringConnection",
                "ec2:CreateTransitGatewayVpcAttachment", "ec2:AllocateAddress",
                "ec2:AssociateAddress", "ec2:CreateVpnGateway", "ec2:AttachVpnGateway",
                "globalaccelerator:*"], "Resource": "*"},
            {"Sid": "NoPublicFunctionUrl", "Effect": "Deny", "Action": [
                "lambda:CreateFunctionUrlConfig", "lambda:UpdateFunctionUrlConfig"],
             "Resource": "*",
             "Condition": {"StringNotEquals": {"lambda:FunctionUrlAuthType": "AWS_IAM"}}}]},
        "rcp-plx-crypto-keys.json": {"Version": "2012-10-17", "Statement": [
            {"Sid": "KeysOnlyForOurOrg", "Effect": "Deny", "Principal": "*", "Action": "kms:*",
             "Resource": "*", "Condition": {
                 "StringNotEqualsIfExists": {"aws:PrincipalOrgID": "<ORG_ID>"},
                 "BoolIfExists": {"aws:PrincipalIsAWSService": "false"}}},
            {"Sid": "DecryptOnlyByTheDoor", "Effect": "Deny", "Principal": "*",
             "Action": ["kms:Decrypt", "kms:ReEncryptFrom"], "Resource": "*", "Condition": {
                 "ArnNotLike": {"aws:PrincipalArn": [role(CRYPTO, "door_role"),
                                                     role(CRYPTO, "restricted_role")]},
                 "BoolIfExists": {"aws:PrincipalIsAWSService": "false"}}}]},
        "rcp-plx-m365-secrets.json": {"Version": "2012-10-17", "Statement": [
            {"Sid": "PickupCertificateOnlyForPickup", "Effect": "Deny", "Principal": "*",
             "Action": "secretsmanager:GetSecretValue", "Resource": "*", "Condition": {
                 "ArnNotLike": {"aws:PrincipalArn": role(M365, "pickup_role")},
                 "BoolIfExists": {"aws:PrincipalIsAWSService": "false"}}},
            {"Sid": "SecretsOnlyForOurOrg", "Effect": "Deny", "Principal": "*",
             "Action": "secretsmanager:*", "Resource": "*", "Condition": {
                 "StringNotEqualsIfExists": {"aws:PrincipalOrgID": "<ORG_ID>"},
                 "BoolIfExists": {"aws:PrincipalIsAWSService": "false"}}}]},
        "kms-k1-policy.json": key_policy(role(CRYPTO, "door_role"),
                                         [role(PROD, "workbench_role"), role(M365, "pickup_role")],
                                         grant_only=False),
        "kms-k2-policy.json": key_policy(role(CRYPTO, "restricted_role"),
                                         [role(PROD, "workbench_role")], grant_only=True),
        "role-plx-record-door-trust.json": {"Version": "2012-10-17", "Statement": [{
            "Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
            "Action": "sts:AssumeRole",
            "Condition": {"StringEquals": {"aws:SourceAccount": CRYPTO}}}]},
        "role-plx-record-door-permissions.json": {"Version": "2012-10-17", "Statement": [
            {"Sid": "State", "Effect": "Allow", "Action": [
                "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem",
                "dynamodb:UpdateItem", "dynamodb:ConditionCheckItem", "dynamodb:Scan"],
             "Resource": f"arn:aws:dynamodb:{REGION}:{CRYPTO}:table/{NAMES['state_table']}"},
            {"Sid": "SigningKeysCopy", "Effect": "Allow", "Action": "s3:GetObject",
             "Resource": f"arn:aws:s3:::{NAMES['jwks_bucket_prefix']}{CRYPTO}/"
                         f"{NAMES['jwks_object']}"},
            {"Sid": "RestrictedPerGrant", "Effect": "Allow",
             "Action": ["sts:AssumeRole", "sts:TagSession"],
             "Resource": role(CRYPTO, "restricted_role")},
            {"Sid": "Logs", "Effect": "Allow", "Action": [
                "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
             "Resource": f"arn:aws:logs:{REGION}:{CRYPTO}:log-group:/aws/lambda/"
                         f"{NAMES['door_function']}*"},
            {"Sid": "VpcNetworking", "Effect": "Allow", "Action": [
                "ec2:CreateNetworkInterface", "ec2:DescribeNetworkInterfaces",
                "ec2:DeleteNetworkInterface", "ec2:AssignPrivateIpAddresses",
                "ec2:UnassignPrivateIpAddresses"], "Resource": "*"}]},
        "role-plx-door-restricted-trust.json": {"Version": "2012-10-17", "Statement": [{
            "Effect": "Allow", "Principal": {"AWS": role(CRYPTO, "door_role")},
            "Action": ["sts:AssumeRole", "sts:TagSession"],
            "Condition": {"Null": {"aws:RequestTag/grant_id": "false"},
                          "ForAllValues:StringEquals": {"aws:TagKeys": ["grant_id"]}}}]},
        "role-workbench-inline.json": {"Version": "2012-10-17", "Statement": [
            {"Sid": "CallTheRecordDoor", "Effect": "Allow", "Action": "lambda:InvokeFunctionUrl",
             "Resource": f"arn:aws:lambda:{REGION}:{CRYPTO}:function:{NAMES['door_function']}*",
             "Condition": {"StringEquals": {"lambda:FunctionUrlAuthType": "AWS_IAM"}}},
            {"Sid": "SealOnlyNeverDecrypt", "Effect": "Allow", "Action": "kms:GenerateDataKey",
             "Resource": ["<K1_ARN>", "<K2_ARN>"]}]},
        "role-rewrap-inline.json": {"Version": "2012-10-17", "Statement": [
            {"Sid": "RewrapOnceEncryptOnly", "Effect": "Allow", "Action": "kms:Encrypt",
             "Resource": ["<K1_ARN>", "<K2_ARN>"]}]},
    }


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
    if not args.resolve:
        for old in out.glob("*.json"):
            old.unlink()
    for name, doc in documents().items():
        (out / name).write_text(json.dumps(doc, indent=1) + "\n", "utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
