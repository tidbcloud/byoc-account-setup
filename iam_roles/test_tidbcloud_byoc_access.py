"""Exercise the CLI against the rendered BYOC roles without calling AWS."""

import io
import json
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import yaml

import tidbcloud_byoc_access as access
import validate_iam_policy_sizes as sizes

ACCOUNT = "123456789012"
OTHER_ACCOUNT = "111122223333"
DPM = "tidbcloud-dataplane-manager-assumed-role"


def template_trusts():
    trusts = {}
    for stack in ("dataplane", "deploy"):
        path = Path(__file__).with_name(f"tidbcloud-byoc-setup-{stack}.yaml")
        template = yaml.load(path.read_text(), Loader=sizes.CloudFormationLoader)
        params = sizes.parameter_values(template, {})
        for resource in template["Resources"].values():
            props = resource["Properties"]
            if props.get("RoleName") in access.ROLES:
                trusts[props["RoleName"]] = sizes.render(props["AssumeRolePolicyDocument"], params, {})
    return trusts


class AccessTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.original = template_trusts()

    def setUp(self):
        self.trust = deepcopy(self.original)
        self.inline = {}
        self.writes = []
        self.fail = None
        self.aws = patch.object(access.subprocess, "run", side_effect=self.fake_aws)
        self.aws.start()
        self.addCleanup(self.aws.stop)

    def fake_aws(self, cmd, **kwargs):
        self.assertEqual(cmd[:2], ["aws", "iam"])
        op = cmd[2]
        role = cmd[cmd.index("--role-name") + 1]
        if op in ("get-role-policy", "delete-role-policy", "put-role-policy"):
            self.assertEqual(cmd[cmd.index("--policy-name") + 1], "AWSRevokeOlderSessions")
        if self.fail == op:
            return subprocess.CompletedProcess(cmd, 254, "", "(AccessDenied)")
        output = {}
        if op == "get-role":
            output = {
                "Role": {
                    "Arn": f"arn:aws:iam::{ACCOUNT}:role/{role}",
                    "AssumeRolePolicyDocument": quote(json.dumps(self.trust[role])),
                }
            }
        elif op == "get-role-policy":
            if role not in self.inline:
                return subprocess.CompletedProcess(cmd, 254, "", "(NoSuchEntity)")
            output = {"PolicyDocument": self.inline[role]}
        else:
            self.writes.append((op, role))
            if op == "delete-role-policy":
                del self.inline[role]
            else:
                self.assertIn(op, ("update-assume-role-policy", "put-role-policy"))
                target = self.trust if op == "update-assume-role-policy" else self.inline
                target[role] = json.loads(cmd[cmd.index("--policy-document") + 1])
        return subprocess.CompletedProcess(cmd, 0, json.dumps(output) if output else "", "")

    def cli(self, action, role=DPM, account=ACCOUNT, dry_run=False, expected=0):
        args = ["access", action, "--account-id", account, "--role", role]
        if dry_run:
            args.append("--dry-run")
        output = io.StringIO()
        with patch("sys.argv", args), redirect_stdout(output), redirect_stderr(output):
            code = access.main()
        self.assertEqual(code, expected, output.getvalue())
        return output.getvalue()

    def test_each_role_round_trip(self):
        self.assertEqual(set(self.original), set(access.ROLES))
        for role in access.ROLES:
            with self.subTest(role=role):
                self.writes.clear()
                self.cli("revoke", role)
                self.assertEqual(
                    self.writes, [("update-assume-role-policy", role), ("put-role-policy", role)]
                )
                block = self.trust[role]["Statement"][-1]
                self.assertEqual(block["Effect"], "Deny")
                self.assertEqual(block["Action"], self.original[role]["Statement"][0]["Action"])
                principal = (
                    {"Federated": "accounts.google.com"} if role == access.IMAGE_ROLE else {"AWS": "*"}
                )
                self.assertEqual(block["Principal"], principal)
                (deny,) = self.inline[role]["Statement"]
                self.assertEqual((deny["Effect"], deny["Action"], deny["Resource"]), ("Deny", "*", "*"))
                self.assertIn("aws:TokenIssueTime", deny["Condition"]["DateLessThan"])
                self.cli("restore", role)
                self.assertEqual(self.writes[-1], ("delete-role-policy", role))
                self.assertEqual(self.trust, self.original)
                self.assertEqual(self.inline, {})
                self.writes.clear()
                self.cli("restore", role)
                self.assertFalse(self.writes)

    def test_preserve_customer_statements_and_refresh_only_our_cutoff(self):
        extra = {
            "Sid": "SecondAccount",
            "Action": "sts:AssumeRole",
            "Effect": "Allow",
            "Principal": {"AWS": f"arn:aws:iam::{OTHER_ACCOUNT}:root"},
        }
        self.trust[DPM]["Statement"].append(extra)
        trust_before = deepcopy(self.trust)
        previous = access.session_policy("2020-01-01T00:00:00Z")
        previous["Statement"][0]["Sid"] = "CustomerRevocation"
        self.inline[DPM] = deepcopy(previous)
        with patch.object(access, "datetime", wraps=datetime) as clock:
            for second in (0, 10, 5):
                clock.now.return_value = datetime(2026, 1, 1, 0, 0, second, tzinfo=timezone.utc)
                self.cli("revoke")
        self.assertIn("2026-01-01T00:00:40Z", self.cli("status"))
        self.assertEqual(len(self.inline[DPM]["Statement"]), 2)
        self.assertEqual(len(self.trust[DPM]["Statement"]), 3)
        self.cli("restore")
        self.assertEqual(self.inline[DPM], previous)
        self.assertEqual(self.trust, trust_before)

    def test_status_preview_and_wrong_account_never_write(self):
        self.cli("status")
        self.cli("revoke", dry_run=True)
        self.cli("revoke", account=OTHER_ACCOUNT, expected=1)
        with self.assertRaises(SystemExit):
            self.cli("revoke", role="tidbcloud-eks-node-role")
        self.assertFalse(self.writes)
        self.cli("revoke")
        self.writes.clear()
        self.cli("restore", dry_run=True)
        self.assertFalse(self.writes)

    def test_denied_read_does_not_overwrite_customer_policy(self):
        self.fail = "get-role-policy"
        self.assertIn("AccessDenied", self.cli("revoke", expected=1))
        self.assertFalse(self.writes)

    def test_restore_keeps_customer_policy_replaced_while_revoked(self):
        self.cli("revoke")
        customer = {
            "Version": "2012-10-17",
            "Statement": {"Effect": "Deny", "Action": "s3:*", "Resource": "*"},
        }
        self.inline[DPM] = deepcopy(customer)
        self.writes.clear()
        self.cli("restore")
        self.assertEqual(self.inline[DPM], customer)
        self.assertEqual(self.writes, [("update-assume-role-policy", DPM)])

    def test_concurrent_session_change_stops_second_write(self):
        changed = access.session_policy("2024-01-01T00:00:00Z")
        with patch.object(access, "read_sessions", side_effect=[None, changed]):
            self.assertIn("changed during", self.cli("revoke", expected=1))
        self.assertEqual(self.writes, [("update-assume-role-policy", DPM)])

    def test_read_back_retries_and_reports_unverified_changes(self):
        original = (self.original[DPM], None)
        with patch.object(access.time, "sleep"), patch.object(access, "read_policies", return_value=original):
            self.assertIn("read-back", self.cli("revoke", expected=1))
        revoked = (self.trust[DPM], self.inline[DPM])
        with (
            patch.object(access.time, "sleep"),
            patch.object(access, "read_policies", side_effect=[revoked, revoked, original]),
        ):
            self.assertIn("verified", self.cli("restore"))

    def test_recover_partial_revoke_and_restore(self):
        for operation, action in (("put-role-policy", "revoke"), ("delete-role-policy", "restore")):
            self.fail = operation
            self.assertIn("AccessDenied", self.cli(action, expected=1))
            self.assertIn("Partial", self.cli("status"))
            self.fail = None
            self.cli(action)
            self.assertNotIn("Partial", self.cli("status"))
        self.assertEqual(self.trust, self.original)
        self.assertFalse(self.inline)

    def test_unexpected_trust_and_reserved_sid_conflict_fail_before_writes(self):
        self.trust[DPM]["Statement"].append(self.trust[access.IMAGE_ROLE]["Statement"][0])
        self.cli("revoke", expected=1)
        self.trust[DPM] = self.original[DPM]
        self.inline[DPM] = access.session_policy("2020-01-01T00:00:00Z")
        self.inline[DPM]["Statement"][0]["Action"] = "s3:*"
        self.cli("restore", expected=1)
        self.cli("revoke", expected=1)
        self.assertFalse(self.writes)


if __name__ == "__main__":
    unittest.main()
