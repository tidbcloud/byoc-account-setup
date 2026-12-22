#!/usr/bin/env python3
"""Temporarily revoke or restore access to one customer-side TiDB Cloud BYOC role."""

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

IMAGE_ROLE = "auto-deploy-sync-image"
ROLES = (
    "auto-deploy-cli",
    IMAGE_ROLE,
    "tidbcloud-dataplane-manager-assumed-role",
    "tidbcloud-sli-assumed-role",
)
SESSION_POLICY = "AWSRevokeOlderSessions"
TRUST_SID = "TiDBCloudBYOCBlockNewSessions"
SESSION_SID = "TiDBCloudBYOCRevokeOlderSessions"
UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def trust_deny(role):
    if role == IMAGE_ROLE:
        principal = {"Federated": "accounts.google.com"}
        action = "sts:AssumeRoleWithWebIdentity"
    else:
        principal = {"AWS": "*"}
        action = "sts:AssumeRole"
    return {"Sid": TRUST_SID, "Effect": "Deny", "Principal": principal, "Action": action}


def session_deny(cutoff):
    return {
        "Sid": SESSION_SID,
        "Effect": "Deny",
        "Action": "*",
        "Resource": "*",
        "Condition": {"DateLessThan": {"aws:TokenIssueTime": cutoff}},
    }


def session_policy(cutoff):
    return {"Version": "2012-10-17", "Statement": [session_deny(cutoff)]}


def iam(operation, role, *args):
    command = ["aws", "iam", operation, "--role-name", role, *args, "--output", "json", "--no-cli-pager"]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode:
        # A missing optional inline policy is normal. Never treat a read error as absence.
        if operation == "get-role-policy" and "(NoSuchEntity)" in result.stderr:
            return None
        raise RuntimeError(f"{operation} failed: {result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def statements(document):
    items = document["Statement"]
    return items if isinstance(items, list) else [items]


def document(value):
    # AWS CLI normally decodes IAM policy documents. Also accept URL-encoded JSON.
    if isinstance(value, str):
        return json.loads(value if value.lstrip().startswith("{") else unquote(value))
    return value


def read_policies(role, account):
    info = iam("get-role", role)["Role"]
    if info["Arn"] != f"arn:aws:iam::{account}:role/{role}":
        raise ValueError(f"Unexpected role {info['Arn']}. Check --account-id and your AWS profile.")
    trust = document(info["AssumeRolePolicyDocument"])
    return trust, read_sessions(role)


def read_sessions(role):
    inline = iam("get-role-policy", role, "--policy-name", SESSION_POLICY)
    return document(inline["PolicyDocument"]) if inline is not None else None


def owned_statement(policy, sid):
    if policy is None:
        return None
    matches = [s for s in statements(policy) if s.get("Sid") == sid]
    if len(matches) > 1:
        raise ValueError(f"Duplicate reserved Sid {sid}. Inspect the policy before retrying.")
    return matches[0] if matches else None


def inspect(role, trust, inline):
    block = owned_statement(trust, TRUST_SID)
    if block is not None and block != trust_deny(role):
        raise ValueError(f"Unexpected statement with Sid {TRUST_SID}. Refusing to change it.")
    deny = owned_statement(inline, SESSION_SID)
    cutoff = None
    if deny is not None:
        cutoff = deny.get("Condition", {}).get("DateLessThan", {}).get("aws:TokenIssueTime")
        if not isinstance(cutoff, str) or deny != session_deny(cutoff):
            raise ValueError(f"Unexpected statement with Sid {SESSION_SID}. Refusing to change it.")
        datetime.strptime(cutoff, UTC_FORMAT)
    return block is not None, cutoff


def check_trust(role, trust):
    # Don't report full revocation for a custom trust path that our deny cannot cover.
    expected = trust_deny(role)
    for statement in statements(trust):
        if statement["Effect"] != "Allow":
            continue
        action = statement.get("Action")
        principal = statement.get("Principal")
        if role == IMAGE_ROLE:
            supported = principal in (expected["Principal"], {"Federated": ["accounts.google.com"]})
        else:
            supported = isinstance(principal, dict) and set(principal) == {"AWS"}
        if not supported or action not in (expected["Action"], [expected["Action"]]):
            raise ValueError(
                "Unexpected trust grant. Review this role's custom trust policy before revoking."
            )


def change_statement(policy, sid, replacement):
    # Retain the customer's statements in IAM, including earlier console revocations.
    items = [s for s in statements(policy) if s.get("Sid") != sid]
    if replacement is not None:
        items.append(replacement)
    return {**policy, "Statement": items} if items else None


def configure(role, action, before, dry_run):
    trust, inline = before
    blocked, cutoff = inspect(role, trust, inline)
    if action == "restore":
        if blocked:
            trust = change_statement(trust, TRUST_SID, None)
            if trust is None:
                raise ValueError("Original trust statements are missing. Review the role before restoring.")
    else:
        check_trust(role, trust)
        if not blocked:
            trust = change_statement(trust, TRUST_SID, trust_deny(role))

    if not dry_run and trust != before[0]:
        iam("update-assume-role-policy", role, "--policy-document", json.dumps(trust))
        if read_sessions(role) != inline:
            raise RuntimeError(f"{SESSION_POLICY} changed during the operation. Review it before retrying.")

    if action == "restore":
        if cutoff:
            inline = change_statement(inline, SESSION_SID, None)
    else:
        # Start the propagation buffer after the trust update. Never shorten a denial.
        new_cutoff = (datetime.now(timezone.utc) + timedelta(seconds=30)).strftime(UTC_FORMAT)
        new_cutoff = max(new_cutoff, cutoff or "")
        if inline is None:
            inline = session_policy(new_cutoff)
        elif new_cutoff != cutoff:
            inline = change_statement(inline, SESSION_SID, session_deny(new_cutoff))

    if not dry_run and inline != before[1]:
        if inline is None:
            iam("delete-role-policy", role, "--policy-name", SESSION_POLICY)
        else:
            iam(
                "put-role-policy",
                role,
                "--policy-name",
                SESSION_POLICY,
                "--policy-document",
                json.dumps(inline),
            )
    return trust, inline


def describe(role, trust, inline):
    blocked, cutoff = inspect(role, trust, inline)
    print(f"{TRUST_SID}: {'present' if blocked else 'absent'}")
    print(f"{SESSION_SID}: {cutoff or 'absent'}")
    if inline and any(s.get("Sid") != SESSION_SID for s in statements(inline)):
        print(f"{SESSION_POLICY} also contains customer statements. Restore will keep them.")
    if blocked != bool(cutoff):
        print("Partial configuration. Retry revoke or restore for this role.")


def verify(role, account, after):
    # IAM reads can lag behind writes. This verifies the configuration, not STS propagation.
    for delay in (0, 1, 2, 4, 8):
        time.sleep(delay)
        current = read_policies(role, account)
        if current == after:
            return
    raise RuntimeError("IAM read-back does not match the requested policies.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("status", "revoke", "restore"))
    parser.add_argument("--role", required=True, choices=ROLES, help="One BYOC role in the customer account")
    parser.add_argument("--account-id", required=True, help="Expected 12-digit customer AWS account ID")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without writing IAM policies")
    args = parser.parse_args()
    if not re.fullmatch("[0-9]{12}", args.account_id):
        parser.error("--account-id must be a 12-digit AWS account ID")

    role = args.role
    print(f"Account {args.account_id}, role {role}, all regions", flush=True)
    try:
        before = read_policies(role, args.account_id)
        if args.action == "status":
            describe(role, *before)
            return 0
        after = configure(role, args.action, before, args.dry_run)
        if args.dry_run:
            print("Dry run. Proposed configuration:")
        elif before == after:
            print("No changes needed.")
        else:
            verify(role, args.account_id, after)
            print("IAM configuration verified. Allow time for propagation.")
        describe(role, *after)
        return 0
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        if args.action != "status" and not args.dry_run:
            print(
                "Changes may be partial. Check status, resolve the error and repeat the command.",
                file=sys.stderr,
            )
        return 1


if __name__ == "__main__":
    sys.exit(main())
