# PLX Workbench security setup: Vince's steps

These are the steps only PLX can do, because they need PLX's own AWS and Microsoft admin
sign-ins. Do them in this order. Each step gives a time estimate, what to click, and what it
unblocks. The code that runs on top of them is already written and tested, and it stays
switched off until these steps are done and the owner has checked it.

It splits into two sittings: AWS (steps 1 to 10) and Microsoft 365 (steps 11 to 13). Steps 11 to 13 don't depend on the AWS
steps and can be done first.

**Facts used below**
- The AWS account the Workbench runs in today: **479557894611**, region **us-east-1 (N. Virginia)**.
  Everything new goes in us-east-1 too.
- The Microsoft 365 tenant: `dc28356c-e440-4a9e-b8e6-e40967bfee06`.
- Wherever a JSON block has `<ORG_ID>`, `<CRYPTO_ACCOUNT_ID>`, `<M365_ACCOUNT_ID>` or
  `<SECURITY_TOOLING_ACCOUNT_ID>`, replace it with the real value. You'll see each one on
  screen in the step that creates it. Write them down as you go: send us the four values and
  we'll fill them into our side.

**Before you start**
- Two hardware security keys (FIDO2, for example YubiKey), each held by a different person.
  They protect the new management account's root sign-in.
- Seven new email addresses or aliases, one per new AWS account. AWS needs a unique email
  for each account. For example: `aws-mgmt@`, `aws-logs@`, `aws-security@`, `aws-crypto@`,
  `aws-m365@`, `aws-backup@`, `aws-build@` at petrasoap.com. They can all deliver to the
  same shared mailbox.
- The names of the two people who will approve changes to the decryption code and keys
  (the "two-person change" in step 7). Neither of them should be the owner of this project.

---

## Step 1. Create a new management account

**Why:** right now 479557894611 is the only account and it runs everything. The plan needs a
separate account that holds only billing and the organization, with no servers in it.
Turning on Organizations from 479557894611 would make that account the management account,
which is the opposite of what we want. So the management account has to be a new account.

1. Open https://portal.aws.amazon.com/billing/signup in a private browser window.
2. Use the `aws-mgmt@` address. Account name: **PLX Management**. Enter PLX's billing card
   and the company address.
3. Sign in as root. Open the account menu (top right), then **Security credentials**, then
   **Assign MFA device**. Choose **Passkey or security key** and register the first key.
   Do it again for the second key, held by the second person.
4. On the same page, check that **Access keys** shows none. Never create one for root.

**Unblocks:** every later AWS step. Nothing in the Workbench changes yet.

## Step 2. Turn on Organizations and bring the current account in

1. In the management account (root), open **AWS Organizations**, then **Create an organization**
   (keep **All features**).
2. Write down the organization ID shown under **Settings** (it starts with `o-`). That's `<ORG_ID>`.
3. **AWS accounts**, then **Add an AWS account**, then **Invite an existing AWS account**. Enter
   **479557894611**.
4. Sign in to 479557894611 as an admin. Open **AWS Organizations**, then **Invitations**, then
   **Accept**.
5. Back in the management account: **Policies**. Enable **Service control policies** and
   **Resource control policies**.

**Unblocks:** steps 3 to 10. Billing moves to the management account. The Workbench keeps
running unchanged.

## Step 3. Create the folders (OUs) and the new accounts

In **AWS Organizations**, then **AWS accounts**, select **Root**, then **Actions**, then
**Create new** (organizational unit). Create these six OUs: **Security**, **Crypto**,
**Integrations**, **Workloads**, **Business Continuity**, **Dev**.

Then **Add an AWS account**, then **Create an AWS account**, once for each line below. After each
account appears, select it, **Actions**, **Move**, and pick its OU:

| Account name | Email | OU |
|---|---|---|
| PLX Log Archive | aws-logs@ | Security |
| PLX Security Tooling | aws-security@ | Security |
| PLX Crypto | aws-crypto@ | Crypto |
| PLX M365 | aws-m365@ | Integrations |
| PLX Backup | aws-backup@ | Business Continuity |
| PLX Build | aws-build@ | Dev |

Move **479557894611** into **Workloads**.

Write down the account IDs of **PLX Crypto** (`<CRYPTO_ACCOUNT_ID>`), **PLX M365**
(`<M365_ACCOUNT_ID>`) and **PLX Security Tooling** (`<SECURITY_TOOLING_ACCOUNT_ID>`).

**Unblocks:** the separate accounts for keys, mail pickup, logs and backups.

## Step 4. No root sign-in in the member accounts

1. In the management account open **IAM**, then **Root access management** (left menu), then
   **Enable**. Tick both **Root credentials management** and **Privileged root actions in member
   accounts**.
2. On the same page, for each member account (the six new ones and 479557894611): select it,
   then **Take privileged action**, then **Delete root user credentials**.

**Unblocks:** nobody can sign in as root of a member account any more. That's Rishi's
"AWS root" point.

## Step 5. Organization-wide logging that nobody can switch off

1. Sign in to **PLX Log Archive** (from the management account: Organizations, the account,
   then switch role with `OrganizationAccountAccessRole`, or through Identity Center once
   step 6 is done).
2. **S3**, then **Create bucket**. Name it `plx-org-trail-<Log Archive account id>`, region
   us-east-1. Under **Object Lock**, choose **Enable**. Leave **Block all public access** on.
   Create.
3. Open the bucket, then **Properties**, then **Object Lock**, then **Edit**. Set **Default retention**
   to **Compliance** and **365 days**. (Compliance mode means nobody, including root, can delete
   or change a log file for a year.)
4. In the **management account**: **CloudTrail**, then **Create trail**. Name it `plx-org-trail`.
   Tick **Enable for all accounts in my organization**. For storage, choose **Use existing S3
   bucket** and enter the bucket above. Turn on **Log file validation**. Leave management
   events on (Read and Write). Create.
   (CloudTrail asks you to add a bucket policy; accept its generated policy.)

**Unblocks:** the record of every key use, which the automatic key cutoff (we deploy it
later) and the SCP in step 7 depend on.

## Step 6. Identity Center with Microsoft sign-in and MFA

1. In the management account: **IAM Identity Center**, then **Enable** (region us-east-1).
2. **Settings**, then **Identity source**, then **Change identity source**, then **External identity
   provider**. Download the **IAM Identity Center SAML metadata** file.
3. In the **Entra admin center** (entra.microsoft.com): **Enterprise applications**, then **New
   application**. Search for **AWS IAM Identity Center** and add it. Under **Single sign-on**,
   choose **SAML**, then **Upload metadata file**, and upload the file from 2. Download the
   **Federation Metadata XML**.
4. Back in AWS: upload that XML as the IdP metadata, then **Change identity source**.
5. In AWS **Settings**, then **Automatic provisioning**, then **Enable**. Copy the **SCIM endpoint**
   and **Access token**. In Entra, open the enterprise app from step 3, then **Provisioning**,
   then **Automatic**, and paste them in. Assign these groups to the app: **PLX AWS Admins**
   (Vince, Ricardo) and **PLX Crypto Approvers** (the two people named under "Before you
   start"). Start provisioning.
6. MFA: in Entra, **Conditional Access**, then **New policy**. Name it **AWS needs MFA**. Users:
   the two groups above. Target resources: the **AWS IAM Identity Center** app. Grant:
   **Require multifactor authentication** (or **Require authentication strength: Phishing-resistant
   MFA** if your keys are registered in Entra). Turn it **On**.
7. In AWS Identity Center: **Permission sets**, then **Create permission set**:
   - **PLX-Admin**: predefined **AdministratorAccess**, session 4 h.
   - **PLX-ReadOnly**: predefined **ViewOnlyAccess**.
   - **PLX-CryptoChange**: predefined **AdministratorAccess**, session **1 h**. It's only ever
     assigned on the Crypto and M365 accounts, for the hour of a change (step 7). The name must
     be exactly `PLX-CryptoChange`, because the SCPs in step 7 recognise it by that name.
8. **AWS accounts**: assign **PLX AWS Admins**, **PLX-Admin** to Log Archive, Security
   Tooling, Backup, Build and 479557894611. Assign **PLX-ReadOnly** to Crypto and M365. **Don't**
   assign PLX-CryptoChange permanently to anyone (see step 7, two-person change).

**Unblocks:** people sign in to AWS with their Microsoft account and MFA. No IAM users or
access keys are needed anywhere.

## Step 7. The guard rails: SCPs and RCPs

These policies bind even an account's own administrators. In the management account:
**AWS Organizations**, then **Policies**. For each policy: **Create policy**, paste the JSON, save,
then **Targets**, then **Attach**.

**7a. `plx-baseline`** (service control policy). Attach to **Root**. It stops anyone leaving the
organization, using a root user, changing CloudTrail, GuardDuty or Config, creating IAM users
or access keys, or using any region other than us-east-1.

```json
{
 "Version": "2012-10-17",
 "Statement": [
  {
   "Sid": "NoLeavingTheOrg",
   "Effect": "Deny",
   "Action": "organizations:LeaveOrganization",
   "Resource": "*"
  },
  {
   "Sid": "NoRootUser",
   "Effect": "Deny",
   "Action": "*",
   "Resource": "*",
   "Condition": {
    "StringLike": {
     "aws:PrincipalArn": "arn:aws:iam::*:root"
    }
   }
  },
  {
   "Sid": "NoLoggingChanges",
   "Effect": "Deny",
   "Action": [
    "cloudtrail:StopLogging",
    "cloudtrail:DeleteTrail",
    "cloudtrail:UpdateTrail",
    "cloudtrail:PutEventSelectors",
    "cloudtrail:PutInsightSelectors",
    "guardduty:DeleteDetector",
    "guardduty:UpdateDetector",
    "guardduty:DisassociateFromAdministratorAccount",
    "guardduty:DisassociateFromMasterAccount",
    "guardduty:StopMonitoringMembers",
    "config:DeleteConfigurationRecorder",
    "config:StopConfigurationRecorder",
    "config:DeleteDeliveryChannel"
   ],
   "Resource": "*"
  },
  {
   "Sid": "NoIamUsersOrAccessKeys",
   "Effect": "Deny",
   "Action": [
    "iam:CreateUser",
    "iam:CreateAccessKey",
    "iam:CreateLoginProfile"
   ],
   "Resource": "*"
  },
  {
   "Sid": "OneRegion",
   "Effect": "Deny",
   "NotAction": [
    "iam:*",
    "organizations:*",
    "sts:*",
    "sso:*",
    "account:*",
    "support:*",
    "budgets:*",
    "ce:*",
    "cur:*",
    "health:*",
    "trustedadvisor:*",
    "route53:*",
    "route53domains:*",
    "cloudfront:*",
    "waf:*",
    "wafv2:*",
    "shield:*",
    "globalaccelerator:*",
    "pricing:*",
    "billing:*",
    "aws-portal:*",
    "tax:*",
    "payments:*",
    "freetier:*",
    "notifications:*"
   ],
   "Resource": "*",
   "Condition": {
    "StringNotEquals": {
     "aws:RequestedRegion": "us-east-1"
    }
   }
  }
 ]
}
```

**7b. `plx-crypto-no-internet`** (service control policy). Attach to the **Crypto** OU. It
gives the Crypto account no route to the internet, and allows only IAM-authenticated function
URLs.

```json
{
 "Version": "2012-10-17",
 "Statement": [
  {
   "Sid": "NoInternetPath",
   "Effect": "Deny",
   "Action": [
    "ec2:CreateInternetGateway",
    "ec2:AttachInternetGateway",
    "ec2:CreateEgressOnlyInternetGateway",
    "ec2:CreateNatGateway",
    "ec2:CreateVpcPeeringConnection",
    "ec2:AcceptVpcPeeringConnection",
    "ec2:CreateTransitGatewayVpcAttachment",
    "ec2:AllocateAddress",
    "ec2:AssociateAddress",
    "ec2:CreateVpnGateway",
    "ec2:AttachVpnGateway",
    "globalaccelerator:*"
   ],
   "Resource": "*"
  },
  {
   "Sid": "NoPublicFunctionUrl",
   "Effect": "Deny",
   "Action": [
    "lambda:CreateFunctionUrlConfig",
    "lambda:UpdateFunctionUrlConfig"
   ],
   "Resource": "*",
   "Condition": {
    "StringNotEquals": {
     "lambda:FunctionUrlAuthType": "AWS_IAM"
    }
   }
  }
 ]
}
```

**7c. `plx-keys`** (resource control policy). Attach to the **Crypto** OU. Replace `<ORG_ID>` and
`<CRYPTO_ACCOUNT_ID>`. It means only identities inside PLX's organization can use the keys,
and only the decrypt function's two roles can decrypt, even if someone later loosens a key
policy.

```json
{
 "Version": "2012-10-17",
 "Statement": [
  {
   "Sid": "KeysOnlyForOurOrg",
   "Effect": "Deny",
   "Principal": "*",
   "Action": "kms:*",
   "Resource": "*",
   "Condition": {
    "StringNotEqualsIfExists": {
     "aws:PrincipalOrgID": "<ORG_ID>"
    },
    "BoolIfExists": {
     "aws:PrincipalIsAWSService": "false"
    }
   }
  },
  {
   "Sid": "DecryptOnlyByTheDoor",
   "Effect": "Deny",
   "Principal": "*",
   "Action": [
    "kms:Decrypt",
    "kms:ReEncryptFrom"
   ],
   "Resource": "*",
   "Condition": {
    "ArnNotLike": {
     "aws:PrincipalArn": [
      "arn:aws:iam::<CRYPTO_ACCOUNT_ID>:role/plx-record-door",
      "arn:aws:iam::<CRYPTO_ACCOUNT_ID>:role/plx-door-restricted"
     ]
    },
    "BoolIfExists": {
     "aws:PrincipalIsAWSService": "false"
    }
   }
  }
 ]
}
```

**7d. `plx-m365-secrets`** (resource control policy). Attach to the **Integrations** OU.
Replace `<ORG_ID>` and `<M365_ACCOUNT_ID>`. Only the mail pickup job can read its certificate.

```json
{
 "Version": "2012-10-17",
 "Statement": [
  {
   "Sid": "PickupCertificateOnlyForPickup",
   "Effect": "Deny",
   "Principal": "*",
   "Action": "secretsmanager:GetSecretValue",
   "Resource": "*",
   "Condition": {
    "ArnNotLike": {
     "aws:PrincipalArn": "arn:aws:iam::<M365_ACCOUNT_ID>:role/plx-mail-pickup"
    },
    "BoolIfExists": {
     "aws:PrincipalIsAWSService": "false"
    }
   }
  },
  {
   "Sid": "SecretsOnlyForOurOrg",
   "Effect": "Deny",
   "Principal": "*",
   "Action": "secretsmanager:*",
   "Resource": "*",
   "Condition": {
    "StringNotEqualsIfExists": {
     "aws:PrincipalOrgID": "<ORG_ID>"
    },
    "BoolIfExists": {
     "aws:PrincipalIsAWSService": "false"
    }
   }
  }
 ]
}
```

**7e. `plx-crypto-lock`** (service control policy). Create it now, but **attach it to the
Crypto and Integrations OUs only after step 9 is done**. Once attached, only someone signed in
with **PLX-CryptoChange** can change keys, key policies, the decrypt function's code or
settings, roles, its logs or its state table.

```json
{
 "Version": "2012-10-17",
 "Statement": [
  {
   "Sid": "KeyChangesOnlyByCryptoChange",
   "Effect": "Deny",
   "Action": [
    "kms:CreateKey",
    "kms:PutKeyPolicy",
    "kms:CreateGrant",
    "kms:RevokeGrant",
    "kms:RetireGrant",
    "kms:ScheduleKeyDeletion",
    "kms:CancelKeyDeletion",
    "kms:EnableKey",
    "kms:CreateAlias",
    "kms:UpdateAlias",
    "kms:DeleteAlias",
    "kms:DisableKeyRotation",
    "kms:ImportKeyMaterial",
    "kms:DeleteImportedKeyMaterial",
    "kms:ReplicateKey",
    "kms:UpdatePrimaryRegion",
    "kms:TagResource",
    "kms:UntagResource"
   ],
   "Resource": "*",
   "Condition": {
    "ArnNotLike": {
     "aws:PrincipalArn": [
      "arn:aws:iam::*:role/aws-reserved/sso.amazonaws.com/*AWSReservedSSO_PLX-CryptoChange_*"
     ]
    }
   }
  },
  {
   "Sid": "KeyDisableOnlyByCryptoChangeOrCutoff",
   "Effect": "Deny",
   "Action": "kms:DisableKey",
   "Resource": "*",
   "Condition": {
    "ArnNotLike": {
     "aws:PrincipalArn": [
      "arn:aws:iam::*:role/aws-reserved/sso.amazonaws.com/*AWSReservedSSO_PLX-CryptoChange_*",
      "arn:aws:iam::*:role/plx-key-cutoff"
     ]
    }
   }
  },
  {
   "Sid": "DoorCodeOnlyByCryptoChange",
   "Effect": "Deny",
   "Action": [
    "lambda:CreateFunction",
    "lambda:DeleteFunction",
    "lambda:UpdateFunctionCode",
    "lambda:UpdateFunctionConfiguration",
    "lambda:PublishVersion",
    "lambda:CreateAlias",
    "lambda:UpdateAlias",
    "lambda:DeleteAlias",
    "lambda:AddPermission",
    "lambda:RemovePermission",
    "lambda:CreateFunctionUrlConfig",
    "lambda:UpdateFunctionUrlConfig",
    "lambda:DeleteFunctionUrlConfig",
    "lambda:PutFunctionCodeSigningConfig",
    "lambda:DeleteFunctionCodeSigningConfig",
    "lambda:CreateCodeSigningConfig",
    "lambda:UpdateCodeSigningConfig",
    "lambda:DeleteCodeSigningConfig",
    "lambda:PutFunctionConcurrency",
    "lambda:PutRuntimeManagementConfig",
    "lambda:CreateEventSourceMapping",
    "lambda:UpdateEventSourceMapping"
   ],
   "Resource": "*",
   "Condition": {
    "ArnNotLike": {
     "aws:PrincipalArn": [
      "arn:aws:iam::*:role/aws-reserved/sso.amazonaws.com/*AWSReservedSSO_PLX-CryptoChange_*"
     ]
    }
   }
  },
  {
   "Sid": "RolesOnlyByCryptoChange",
   "Effect": "Deny",
   "Action": [
    "iam:CreateRole",
    "iam:DeleteRole",
    "iam:UpdateRole",
    "iam:UpdateAssumeRolePolicy",
    "iam:PutRolePolicy",
    "iam:DeleteRolePolicy",
    "iam:AttachRolePolicy",
    "iam:DetachRolePolicy",
    "iam:PutRolePermissionsBoundary",
    "iam:DeleteRolePermissionsBoundary",
    "iam:CreatePolicy",
    "iam:CreatePolicyVersion",
    "iam:DeletePolicy",
    "iam:DeletePolicyVersion",
    "iam:SetDefaultPolicyVersion",
    "iam:PassRole",
    "iam:TagRole",
    "iam:UntagRole"
   ],
   "Resource": "*",
   "Condition": {
    "ArnNotLike": {
     "aws:PrincipalArn": [
      "arn:aws:iam::*:role/aws-reserved/sso.amazonaws.com/*AWSReservedSSO_PLX-CryptoChange_*",
      "arn:aws:iam::*:role/aws-service-role/*"
     ]
    }
   }
  },
  {
   "Sid": "LogsStay",
   "Effect": "Deny",
   "Action": [
    "logs:DeleteLogGroup",
    "logs:DeleteLogStream",
    "logs:PutRetentionPolicy",
    "logs:DeleteRetentionPolicy",
    "logs:DeleteSubscriptionFilter",
    "logs:DisassociateKmsKey"
   ],
   "Resource": "*",
   "Condition": {
    "ArnNotLike": {
     "aws:PrincipalArn": [
      "arn:aws:iam::*:role/aws-reserved/sso.amazonaws.com/*AWSReservedSSO_PLX-CryptoChange_*"
     ]
    }
   }
  },
  {
   "Sid": "StateTableStays",
   "Effect": "Deny",
   "Action": [
    "dynamodb:DeleteTable",
    "dynamodb:UpdateTable",
    "dynamodb:UpdateTimeToLive",
    "dynamodb:DeleteResourcePolicy",
    "dynamodb:PutResourcePolicy",
    "dynamodb:RestoreTableToPointInTime"
   ],
   "Resource": "*",
   "Condition": {
    "ArnNotLike": {
     "aws:PrincipalArn": [
      "arn:aws:iam::*:role/aws-reserved/sso.amazonaws.com/*AWSReservedSSO_PLX-CryptoChange_*"
     ]
    }
   }
  }
 ]
}
```

**Two-person change for PLX-CryptoChange.** For now, use this rule: PLX-CryptoChange is assigned
to a person only for the hour of a change. One admin requests it, a second person from **PLX
Crypto Approvers** assigns it in Identity Center, and the assignment is removed afterwards.
CloudTrail records all three steps. To enforce this with software later, AWS's open-source
approval tool **TEAM** (Temporary Elevated Access Management) can be deployed in Security
Tooling (optional now).

**Unblocks:** Rishi's "no one can change key policy or logging, even admins" point.

## Step 8. The KMS keys in the Crypto account

Do this step before 7e is attached. Sign in to **PLX Crypto** with **PLX-CryptoChange** (assign
it for this hour as described in step 7). Step 9 creates the roles these policies name. Either
do step 9 first, or create the keys with the default policy and then paste the policies once
the roles exist.

**8a. K1 (Confidential: Ask history, kept answers, Assist summaries, notes, search index).**
**KMS**, then **Customer managed keys**, then **Create key**. Choose **Symmetric**, **Encrypt and
decrypt**, **Single-Region**. Alias: `plx-k1-confidential`. Key administrators: none listed (the
policy below covers administration). Key users: none. On the review page, choose **Edit key
policy**, replace everything with this JSON (with the placeholders replaced), and finish. Then
open the key, go to **Key rotation**, and turn on **Automatically rotate every year**.

```json
{
 "Version": "2012-10-17",
 "Id": "plx",
 "Statement": [
  {
   "Sid": "KeyAdministrationNeverUse",
   "Effect": "Allow",
   "Principal": {
    "AWS": "arn:aws:iam::<CRYPTO_ACCOUNT_ID>:root"
   },
   "Action": [
    "kms:Create*",
    "kms:Describe*",
    "kms:Enable*",
    "kms:List*",
    "kms:Put*",
    "kms:Update*",
    "kms:Revoke*",
    "kms:Disable*",
    "kms:Get*",
    "kms:Delete*",
    "kms:TagResource",
    "kms:UntagResource",
    "kms:ScheduleKeyDeletion",
    "kms:CancelKeyDeletion",
    "kms:RotateKeyOnDemand"
   ],
   "Resource": "*",
   "Condition": {
    "ArnLike": {
     "aws:PrincipalArn": "arn:aws:iam::<CRYPTO_ACCOUNT_ID>:role/aws-reserved/sso.amazonaws.com/*AWSReservedSSO_PLX-CryptoChange_*"
    }
   }
  },
  {
   "Sid": "Cutoff",
   "Effect": "Allow",
   "Principal": {
    "AWS": "arn:aws:iam::<SECURITY_TOOLING_ACCOUNT_ID>:role/plx-key-cutoff"
   },
   "Action": [
    "kms:DisableKey",
    "kms:DescribeKey"
   ],
   "Resource": "*"
  },
  {
   "Sid": "DecryptOnlyClassMonthPurpose",
   "Effect": "Allow",
   "Principal": {
    "AWS": [
     "arn:aws:iam::<CRYPTO_ACCOUNT_ID>:role/plx-record-door"
    ]
   },
   "Action": "kms:Decrypt",
   "Resource": "*",
   "Condition": {
    "ForAllValues:StringEquals": {
     "kms:EncryptionContextKeys": [
      "class",
      "month",
      "purpose"
     ]
    },
    "Null": {
     "kms:EncryptionContext:class": "false"
    }
   }
  },
  {
   "Sid": "WritersGenerateOnly",
   "Effect": "Allow",
   "Principal": {
    "AWS": [
     "arn:aws:iam::479557894611:role/<SERVER_ROLE>",
     "arn:aws:iam::<M365_ACCOUNT_ID>:role/plx-mail-pickup"
    ]
   },
   "Action": [
    "kms:GenerateDataKey",
    "kms:DescribeKey"
   ],
   "Resource": "*",
   "Condition": {
    "ForAllValues:StringEquals": {
     "kms:EncryptionContextKeys": [
      "class",
      "month",
      "purpose"
     ]
    }
   }
  },
  {
   "Sid": "RewrapEncryptOnly",
   "Effect": "Allow",
   "Principal": {
    "AWS": "arn:aws:iam::479557894611:role/plx-door-rewrap"
   },
   "Action": [
    "kms:Encrypt",
    "kms:DescribeKey"
   ],
   "Resource": "*",
   "Condition": {
    "ForAllValues:StringEquals": {
     "kms:EncryptionContextKeys": [
      "class",
      "month",
      "purpose"
     ]
    }
   }
  }
 ]
}
```

**8b. K2 (Restricted: payroll, HR, legal).** Same steps, alias `plx-k2-restricted`, with this
policy. Only a short-lived session that carries a grant id can decrypt with it.

```json
{
 "Version": "2012-10-17",
 "Id": "plx",
 "Statement": [
  {
   "Sid": "KeyAdministrationNeverUse",
   "Effect": "Allow",
   "Principal": {
    "AWS": "arn:aws:iam::<CRYPTO_ACCOUNT_ID>:root"
   },
   "Action": [
    "kms:Create*",
    "kms:Describe*",
    "kms:Enable*",
    "kms:List*",
    "kms:Put*",
    "kms:Update*",
    "kms:Revoke*",
    "kms:Disable*",
    "kms:Get*",
    "kms:Delete*",
    "kms:TagResource",
    "kms:UntagResource",
    "kms:ScheduleKeyDeletion",
    "kms:CancelKeyDeletion",
    "kms:RotateKeyOnDemand"
   ],
   "Resource": "*",
   "Condition": {
    "ArnLike": {
     "aws:PrincipalArn": "arn:aws:iam::<CRYPTO_ACCOUNT_ID>:role/aws-reserved/sso.amazonaws.com/*AWSReservedSSO_PLX-CryptoChange_*"
    }
   }
  },
  {
   "Sid": "Cutoff",
   "Effect": "Allow",
   "Principal": {
    "AWS": "arn:aws:iam::<SECURITY_TOOLING_ACCOUNT_ID>:role/plx-key-cutoff"
   },
   "Action": [
    "kms:DisableKey",
    "kms:DescribeKey"
   ],
   "Resource": "*"
  },
  {
   "Sid": "DecryptOnlyUnderAGrant",
   "Effect": "Allow",
   "Principal": {
    "AWS": [
     "arn:aws:iam::<CRYPTO_ACCOUNT_ID>:role/plx-door-restricted"
    ]
   },
   "Action": "kms:Decrypt",
   "Resource": "*",
   "Condition": {
    "ForAllValues:StringEquals": {
     "kms:EncryptionContextKeys": [
      "class",
      "month",
      "purpose"
     ]
    },
    "Null": {
     "kms:EncryptionContext:class": "false",
     "aws:PrincipalTag/grant_id": "false"
    }
   }
  },
  {
   "Sid": "WritersGenerateOnly",
   "Effect": "Allow",
   "Principal": {
    "AWS": [
     "arn:aws:iam::479557894611:role/<SERVER_ROLE>"
    ]
   },
   "Action": [
    "kms:GenerateDataKey",
    "kms:DescribeKey"
   ],
   "Resource": "*",
   "Condition": {
    "ForAllValues:StringEquals": {
     "kms:EncryptionContextKeys": [
      "class",
      "month",
      "purpose"
     ]
    }
   }
  },
  {
   "Sid": "RewrapEncryptOnly",
   "Effect": "Allow",
   "Principal": {
    "AWS": "arn:aws:iam::479557894611:role/plx-door-rewrap"
   },
   "Action": [
    "kms:Encrypt",
    "kms:DescribeKey"
   ],
   "Resource": "*",
   "Condition": {
    "ForAllValues:StringEquals": {
     "kms:EncryptionContextKeys": [
      "class",
      "month",
      "purpose"
     ]
    }
   }
  }
 ]
}
```

Send us the two key ARNs.

**Unblocks:** encryption under real KMS keys. Today the code uses a temporary local key, and
a one-time "rewrap" moves every data key under K1/K2 without re-encrypting any data.

## Step 9. The decrypt function's role, state table, key copy and network

Still in **PLX Crypto** as **PLX-CryptoChange**.

1. **IAM**, then **Roles**, then **Create role**, then **Custom trust policy**. Paste the trust policy
   below. Name the role `plx-record-door`. Then **Add permissions**, then **Create inline policy**,
   then **JSON**, and paste the permissions policy below.

   Trust:
   ```json
{
 "Version": "2012-10-17",
 "Statement": [
  {
   "Effect": "Allow",
   "Principal": {
    "Service": "lambda.amazonaws.com"
   },
   "Action": "sts:AssumeRole",
   "Condition": {
    "StringEquals": {
     "aws:SourceAccount": "<CRYPTO_ACCOUNT_ID>"
    }
   }
  }
 ]
}
   ```
   Permissions:
   ```json
{
 "Version": "2012-10-17",
 "Statement": [
  {
   "Sid": "State",
   "Effect": "Allow",
   "Action": [
    "dynamodb:GetItem",
    "dynamodb:PutItem",
    "dynamodb:DeleteItem",
    "dynamodb:UpdateItem",
    "dynamodb:ConditionCheckItem",
    "dynamodb:Scan"
   ],
   "Resource": "arn:aws:dynamodb:us-east-1:<CRYPTO_ACCOUNT_ID>:table/plx-door-state"
  },
  {
   "Sid": "SigningKeysCopy",
   "Effect": "Allow",
   "Action": "s3:GetObject",
   "Resource": "arn:aws:s3:::plx-door-jwks-<CRYPTO_ACCOUNT_ID>/entra-jwks.json"
  },
  {
   "Sid": "RestrictedPerGrant",
   "Effect": "Allow",
   "Action": [
    "sts:AssumeRole",
    "sts:TagSession"
   ],
   "Resource": "arn:aws:iam::<CRYPTO_ACCOUNT_ID>:role/plx-door-restricted"
  },
  {
   "Sid": "Logs",
   "Effect": "Allow",
   "Action": [
    "logs:CreateLogGroup",
    "logs:CreateLogStream",
    "logs:PutLogEvents"
   ],
   "Resource": "arn:aws:logs:us-east-1:<CRYPTO_ACCOUNT_ID>:log-group:/aws/lambda/plx-record-door*"
  },
  {
   "Sid": "VpcNetworking",
   "Effect": "Allow",
   "Action": [
    "ec2:CreateNetworkInterface",
    "ec2:DescribeNetworkInterfaces",
    "ec2:DeleteNetworkInterface",
    "ec2:AssignPrivateIpAddresses",
    "ec2:UnassignPrivateIpAddresses"
   ],
   "Resource": "*"
  }
 ]
}
   ```
2. Create a second role, `plx-door-restricted`, with this trust policy and **no permissions**.
   K2's key policy gives it decrypt. The decrypt function takes this role on for one request
   at a time, tagged with the grant id.
   ```json
{
 "Version": "2012-10-17",
 "Statement": [
  {
   "Effect": "Allow",
   "Principal": {
    "AWS": "arn:aws:iam::<CRYPTO_ACCOUNT_ID>:role/plx-record-door"
   },
   "Action": [
    "sts:AssumeRole",
    "sts:TagSession"
   ],
   "Condition": {
    "Null": {
     "aws:RequestTag/grant_id": "false"
    },
    "ForAllValues:StringEquals": {
     "aws:TagKeys": [
      "grant_id"
     ]
    }
   }
  }
 ]
}
   ```
3. **DynamoDB**, then **Create table**. Name it `plx-door-state`, partition key `k` (String),
   capacity **On-demand**. After it's created: **Additional settings**, then **Time to Live**,
   then **Turn on**, attribute `expires`. Also turn on **Point-in-time recovery**.
4. **S3**, then **Create bucket**. Name it `plx-door-jwks-<CRYPTO_ACCOUNT_ID>`, block all public
   access. Microsoft's public sign-in keys are copied here every hour.
5. **Signer** (AWS Signer), then **Create signing profile**. Platform: **AWS Lambda**. Name it
   `plx_release`. Send us the profile ARN. Only code signed with this profile can run in the
   decrypt function.
6. **VPC**, then **Create VPC**, then **VPC and more**. Name it `plx-crypto`, 2 Availability
   Zones, **0 public subnets**, 2 private subnets, NAT gateways **None**, VPC endpoints **S3
   Gateway**. Then **Endpoints**, then **Create endpoint**, three more times: **com.amazonaws.
   us-east-1.dynamodb** (Gateway), **com.amazonaws.us-east-1.kms** (Interface, both private
   subnets) and **com.amazonaws.us-east-1.sts** (Interface). The decrypt function runs inside
   this VPC, so it has no route to the internet, only to these AWS services. (Interface
   endpoints cost about $15 a month each.)
7. Now attach **plx-crypto-lock** (step 7e) to the Crypto and Integrations OUs.

**Unblocks:** we deploy the decrypt function into this account (with its function URL set to
IAM auth and two provisioned instances), measure it against the speed bar, and only then
switch anything on.

## Step 10. Let the Workbench server call the decrypt function

The server **keeps the role it runs under today**, the Workbench server's current IAM role (EC2 → the instance → IAM role), with everything
it already grants (staging and secrets reads, backups and the rest). Don't swap the instance's
role. This step only adds one inline policy to it.

In **479557894611** (sign in with PLX-Admin):

1. **IAM**, then **Roles**, then open the Workbench server's current IAM role (EC2 → the instance → IAM role). **Add permissions**, then **Create
   inline policy**, then **JSON**. Paste this, replacing `<CRYPTO_ACCOUNT_ID>`, `<K1_ARN>` and
   `<K2_ARN>`, and name the policy `plx-record-door-client`. It lets the server call
   the decrypt function and seal new data with K1/K2. K1/K2's key policies (step 8) give this
   role no decrypt, so it can never open what it sealed.
   ```json
{
 "Version": "2012-10-17",
 "Statement": [
  {
   "Sid": "CallTheRecordDoor",
   "Effect": "Allow",
   "Action": "lambda:InvokeFunctionUrl",
   "Resource": "arn:aws:lambda:us-east-1:<CRYPTO_ACCOUNT_ID>:function:plx-record-door*",
   "Condition": {
    "StringEquals": {
     "lambda:FunctionUrlAuthType": "AWS_IAM"
    }
   }
  },
  {
   "Sid": "SealOnlyNeverDecrypt",
   "Effect": "Allow",
   "Action": "kms:GenerateDataKey",
   "Resource": [
    "<K1_ARN>",
    "<K2_ARN>"
   ]
  }
 ]
}
   ```
2. Create a separate role, `plx-door-rewrap`: **Create role**, then **AWS service**, then
   **EC2**, with only this inline policy. We use it once, for the move from the temporary key
   to KMS, and you delete it afterwards. It is never attached to the server's instance
   profile; we assume it for that one run.
   ```json
{
 "Version": "2012-10-17",
 "Statement": [
  {
   "Sid": "RewrapOnceEncryptOnly",
   "Effect": "Allow",
   "Action": "kms:Encrypt",
   "Resource": [
    "<K1_ARN>",
    "<K2_ARN>"
   ]
  }
 ]
}
   ```

**Unblocks:** the Workbench can call the decrypt function and seal new data, with no access
key on disk and nothing it has today taken away.

---

## Step 11. Mailbox read rights for the owner, Vince, Stephen, Rishi and Ricardo

**Why:** with mail read live from Microsoft 365 as the person, only 6.9% of the mail the
owner's answers used is in his own mailbox. Each of the owner, Vince, Stephen, Rishi and Ricardo needs read access to the
business mailboxes they read in the Workbench today.

1. We send you the list of business mailboxes, from today's capture list minus the deny list.
2. In PowerShell on a PC with the Exchange module (`Install-Module ExchangeOnlineManagement`),
   run `Connect-ExchangeOnline` and sign in as an Exchange admin.
3. For each mailbox on the list and each of these five people, run:
   ```powershell
   Add-MailboxPermission -Identity "<business mailbox>" -User "<person>@petrasoap.com" `
     -AccessRights FullAccess -InheritanceType All -AutoMapping $false
   ```
   `-AutoMapping $false` keeps these mailboxes from appearing in their Outlook. In Exchange,
   "FullAccess" is the mailbox-level read right. It doesn't allow sending as the mailbox, and
   the Workbench itself only reads. A stricter read-only option exists (folder-level
   "Reviewer" rights), but it has to be set per folder, so it takes longer.
4. We'll send a ready-made script that loops over the list, so you paste it once.

**Unblocks:** Ask reads mail live as the person, without our server holding a copy or a
mailbox credential.

## Step 12. The Workbench's delegated permissions and admin consent

In the **Entra admin center**:

1. **App registrations**, then **New registration**. Name it **PLX Record Door**, single tenant.
   - **Expose an API**: set the Application ID URI to `api://plx-record-door`, then **Add a
     scope** named `Door.Open` (who can consent: **Admins and users**).
   - **App roles**, then **Create app role**: display name **Door Full Reader**, value
     `Door.FullReader`, allowed member type **Users/Groups**.
   - **Manifest**: set `"requestedAccessTokenVersion": 2`.
   - **Enterprise applications**, then **PLX Record Door**, then **Users and groups**. Assign
     **Door Full Reader** to the owner, Vince, Stephen, Rishi and Ricardo. Turn on **Assignment required**.
2. The existing **Workbench** app registration (the one people sign in with), then **API
   permissions**, then **Add a permission**:
   - **Microsoft Graph**, then **Delegated**: `Mail.Read`, `Mail.Read.Shared`, `Chat.Read`,
     `ChannelMessage.Read.All`, `offline_access`.
   - **My APIs**, then **PLX Record Door**, then `Door.Open`.
   - Then **Grant admin consent for PLX**.
3. Access token lifetime: the decrypt function accepts tokens that live at most 60 minutes.
   Entra sometimes issues 60 to 90 minute tokens, so give the door app a 60-minute policy
   (Graph PowerShell, `Connect-MgGraph -Scopes Policy.ReadWrite.ApplicationConfiguration`):
   ```powershell
   $p = New-MgPolicyTokenLifetimePolicy -DisplayName "PLX Door 60 min" `
     -Definition @('{"TokenLifetimePolicy":{"Version":1,"AccessTokenLifetime":"01:00:00"}}')
   $sp = Get-MgServicePrincipal -Filter "displayName eq 'PLX Record Door'"
   New-MgServicePrincipalTokenLifetimePolicyByRef -ServicePrincipalId $sp.Id `
     -BodyParameter @{"@odata.id"="https://graph.microsoft.com/v1.0/policies/tokenLifetimePolicies/$($p.Id)"}
   ```
4. Send us the **PLX Record Door** application (client) ID.

**Unblocks:** the person's own sign-in carries their permissions to the decrypt function and
to Microsoft 365. Answers read mail as the person. The temporary local mode (where our server
vouches for who is reading) is then turned off.

## Step 13. The mail pickup app, limited to the business mailboxes

**Why:** today the capture app can read every mailbox in the tenant, and its secret is on our
server. The new pickup job runs in its own AWS account, and Exchange itself limits it to the
listed business mailboxes.

1. **App registrations**, then **New registration**. Name it **PLX Mail Pickup**, single tenant.
   **Don't** add any Microsoft Graph *application* permission for mail: in Entra, mail
   permission would cover every mailbox. Exchange grants it below, for the listed mailboxes
   only.
2. **The pickup certificate (made inside the M365 account; its private key never leaves it).**
   Sign in to **PLX M365** with **PLX-CryptoChange**, open **CloudShell**
   (the terminal icon in the top bar, region us-east-1) and paste:
   ```bash
   umask 077
   openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 365 \
     -subj "/CN=PLX Mail Pickup" -keyout key.pem -out cert.pem
   THUMB=$(openssl x509 -in cert.pem -noout -fingerprint -sha1 | cut -d= -f2 | tr -d :)
   python3 -c 'import json,sys; print(json.dumps({"private_key_pem": open("key.pem").read(),
     "certificate_pem": open("cert.pem").read(), "thumbprint_sha1": sys.argv[1]}))' "$THUMB" \
     > secret.json
   aws secretsmanager create-secret --name plx/mail-pickup/certificate \
     --description "PLX Mail Pickup private key (never exported)" \
     --secret-string file://secret.json
   shred -u key.pem secret.json
   echo "thumbprint: $THUMB"
   ```
   Then **Actions**, then **Download file**, `cert.pem` (the public half only), and in Entra:
   **PLX Mail Pickup**, then **Certificates & secrets**, then **Certificates**, then **Upload
   certificate**, and pick `cert.pem`. Check that the thumbprint Entra shows matches the one
   printed. Delete `cert.pem` from CloudShell. Nobody, us included, ever sees the private key:
   only the pickup role can read the secret (step 7d). Renewal is the same script once a year,
   with `put-secret-value` in place of `create-secret`.
3. Write down the app's **Application (client) ID**, and the **Object ID** shown under
   **Enterprise applications**, then **PLX Mail Pickup**.
4. In Exchange PowerShell (`Connect-ExchangeOnline`):
   ```powershell
   # mark each business mailbox on our list (we send a loop for the whole list)
   Set-Mailbox -Identity "<business mailbox>" -CustomAttribute10 "PLX-Business"

   New-ManagementScope -Name "PLX Business Mailboxes" `
     -RecipientRestrictionFilter "CustomAttribute10 -eq 'PLX-Business'"
   New-ServicePrincipal -AppId <client id> -ObjectId <enterprise app object id> `
     -DisplayName "PLX Mail Pickup"
   New-ManagementRoleAssignment -App <client id> -Role "Application Mail.Read" `
     -CustomResourceScope "PLX Business Mailboxes"

   # check: True for a listed mailbox, False for any other
   Test-ServicePrincipalAuthorization -Identity <client id> -Resource "<a listed mailbox>"
   Test-ServicePrincipalAuthorization -Identity <client id> -Resource "<a personal mailbox>"
   ```
5. Send us the client ID and both test results.

**Note on Teams:** Exchange's limit covers mail only. Reading Teams chats from a background job
needs a tenant-wide Teams permission. Until there's a decision on Teams, the pickup reads mail
only, and Teams text is read live as the person (step 12).

**Unblocks:** new mail is picked up in the M365 account, and the old capture app's tenant-wide
mail permission and its secret can then leave our server. That removal comes later, after
pickup has run alongside capture and matched it.

---

## After these steps (our side, nothing for you to click)

- **A one-day wait is built in.** The decrypt function refuses any Microsoft signing key until
  a day after it first sees it (a key planted in the copy would be new; a real one is
  published by Microsoft well before use). So people's reads through it start about 24 hours
  after the hourly key copier first runs, and the day after Microsoft adds a key, reads
  signed with it wait the same day. Each new key raises an alarm to the owner.

- Deploy the decrypt function (signed), the hourly key copier and the automatic key cutoff,
  then measure the function's added time on the three paths that use it. Anything slower than
  today stays off.
- Move the temporary local data keys under K1/K2 (one run, no data re-encrypted).
- Run pickup alongside today's capture, compare, then remove the old capture credential.

## Summary: what each step unblocks

| Step | Unblocks |
|---|---|
| 1 Management account | everything in AWS |
| 2 Organizations, invite 479557894611 | accounts, policies |
| 3 OUs and six accounts | separate key, pickup, log, backup accounts |
| 4 Remove member root | no root sign-in in member accounts |
| 5 Org trail, locked bucket | tamper-proof record of key use |
| 6 Identity Center + MFA | sign-in with Microsoft and MFA, no IAM users |
| 7 SCPs/RCPs | no key-policy or logging changes, even by admins |
| 8 KMS K1/K2 | real keys; move off the temporary key |
| 9 Function role, table, bucket, signer, VPC | deploying the decrypt function |
| 10 Server role: one inline policy | the Workbench calls the function, holds no keys |
| 11 Mailbox read rights | Ask reads mail live as the person |
| 12 Entra scopes + consent | person's token reaches the function and M365 |
| 13 Pickup app scoped by Exchange | mail credential leaves our server |
