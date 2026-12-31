"""deploy.sh stops before any az call when sign-in settings are half set.

The az stub records every call and succeeds, so a full rerun can be asserted.
Secrets are redacted from the log.
"""
import os
import stat
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRET = "fake-client-secret-value-0123"
FERNET = "fake-fernet-key-value"

AZ_STUB = r'''#!/usr/bin/env python3
import os
import sys

log = os.environ["AZ_LOG"]
args = sys.argv[1:]
redacted = []
skip_next = False
for i, arg in enumerate(args):
    if skip_next:
        skip_next = False
        if "=" in arg:
            name, _value = arg.split("=", 1)
            redacted.append(name + "=<redacted>")
        else:
            redacted.append("<redacted>")
        continue
    redacted.append(arg)
    if arg == "--secrets":
        # remaining secret assignments on this command are redacted below
        pass
if "--password" in args:
    pidx = args.index("--password")
    if pidx + 1 < len(args):
        redacted[pidx + 1] = "<redacted>"
# Redact any name=value that looks like a secret assignment after --secrets
if "--secrets" in args:
    idx = args.index("--secrets")
    redacted = args[: idx + 1]
    for arg in args[idx + 1 :]:
        if arg.startswith("-"):
            redacted.append(arg)
            break_at = args.index(arg, idx + 1)
            redacted.extend(args[break_at + 1 :])
            break
        if "=" in arg:
            name, _value = arg.split("=", 1)
            redacted.append(name + "=<redacted>")
        else:
            redacted.append(arg)
    else:
        pass

with open(log, "a") as f:
    f.write(" ".join(redacted) + "\n")

joined = " ".join(args)
if args[:2] == ["containerapp", "show"] and "--query" not in args:
    sys.exit(0 if os.environ.get("AZ_APP_EXISTS") == "1" else 1)
if "properties.configuration.ingress.fqdn" in joined:
    print("jarvis-trading-mcp.example.azurecontainerapps.io")
    sys.exit(0)
if "identity.principalId" in joined:
    print("00000000-0000-0000-0000-000000000099")
    sys.exit(0)
if args[:3] == ["acr", "credential", "show"] and "username" in joined:
    print("acrjarvismcp")
    sys.exit(0)
if args[:3] == ["acr", "credential", "show"]:
    print("fake-acr-password")
    sys.exit(0)
if args[:3] == ["acr", "repository", "show"]:
    sys.exit(1 if os.environ.get("AZ_IMAGE_MISSING") == "1" else 0)
if args[:3] == ["containerapp", "revision", "list"]:
    if os.environ.get("AZ_ACTIVE_REVISION"):
        print(os.environ["AZ_ACTIVE_REVISION"])
    sys.exit(0)
if args[:3] == ["containerapp", "revision", "show"]:
    refs = [r for r in os.environ.get("AZ_ACTIVE_SECRET_REFS", "").split(",") if r]
    env = [{"name": "AUTH_CLIENT_SECRET", "secretRef": ref} for ref in refs if ref == "auth-client-secret"]
    for ref in refs:
        if ref != "auth-client-secret":
            env.append({"name": "OAUTH_STORAGE_ENCRYPTION_KEY", "secretRef": ref})
    print(__import__("json").dumps({"properties": {"template": {"containers": [{"env": env}]}}}))
    sys.exit(0)
if args[:3] == ["containerapp", "secret", "remove"]:
    if os.environ.get("AZ_REMOVE_FAIL") == "1":
        print("secret remove failed", file=sys.stderr)
        sys.exit(1)
    sys.exit(0)
sys.exit(0)
'''


AUTH_STORAGE = {
    "AUTH_CLIENT_ID": "id",
    "AUTH_TENANT_ID": "tenant",
    "AUTH_CLIENT_SECRET": SECRET,
    "OAUTH_STORAGE_ACCOUNT": "stjarvismcpoauth",
    "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET,
}


class DeployGuardTests(unittest.TestCase):
    def run_deploy(self, extra, app_exists=False):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "az-calls.log")
            az = os.path.join(d, "az")
            with open(az, "w") as f:
                f.write(AZ_STUB)
            os.chmod(az, os.stat(az).st_mode | stat.S_IEXEC)
            env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith(("AUTH_", "OAUTH_"))
            }
            env["PATH"] = d + os.pathsep + env.get("PATH", "")
            env["AZ_LOG"] = log
            if app_exists:
                env["AZ_APP_EXISTS"] = "1"
            env.setdefault("IMAGE_TAG", "testdeploytag")
            env.update(extra)
            r = subprocess.run(
                ["bash", os.path.join(REPO, "deploy.sh")],
                cwd=REPO,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            calls = []
            if os.path.exists(log):
                with open(log) as f:
                    calls = [line.rstrip("\n") for line in f if line.strip()]
        return r, calls

    def test_client_id_without_secret_stops_before_az(self):
        r, calls = self.run_deploy(
            {"AUTH_CLIENT_ID": "id", "AUTH_TENANT_ID": "tenant", "AUTH_CLIENT_SECRET": ""}
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(calls, [])
        self.assertIn("AUTH_CLIENT_SECRET", r.stderr)

    def test_client_id_with_whitespace_secret_stops_before_az(self):
        r, calls = self.run_deploy(
            {"AUTH_CLIENT_ID": "id", "AUTH_TENANT_ID": "tenant", "AUTH_CLIENT_SECRET": "  "}
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(calls, [])

    def test_client_id_without_tenant_stops_before_az(self):
        r, calls = self.run_deploy({"AUTH_CLIENT_ID": "id", "AUTH_CLIENT_SECRET": SECRET})
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(calls, [])
        self.assertIn("AUTH_TENANT_ID", r.stderr)

    def test_auth_without_storage_account_stops_before_az(self):
        r, calls = self.run_deploy(
            {
                "AUTH_CLIENT_ID": "id",
                "AUTH_TENANT_ID": "tenant",
                "AUTH_CLIENT_SECRET": SECRET,
                "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET,
            }
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(calls, [])
        self.assertIn("OAUTH_STORAGE_ACCOUNT", r.stderr)

    def test_first_deploy_without_auth_creates_app(self):
        r, calls = self.run_deploy({})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(any(c.startswith("containerapp create") for c in calls))
        self.assertFalse(any(c.startswith("containerapp secret set") for c in calls))

    def test_full_auth_deploy_sets_secrets_then_updates_env(self):
        r, calls = self.run_deploy(AUTH_STORAGE)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertNotIn(SECRET, out)
        self.assertNotIn(FERNET, out)
        self.assertNotIn("fake-acr-password", out)
        secret_idx = next(i for i, c in enumerate(calls) if c.startswith("containerapp secret set"))
        update_idxs = [i for i, c in enumerate(calls) if c.startswith("containerapp update")]
        self.assertEqual(len(update_idxs), 1)
        auth_update = calls[update_idxs[0]]
        self.assertGreater(update_idxs[0], secret_idx)
        self.assertIn("--set-env-vars", auth_update)
        self.assertIn("--image", auth_update)
        self.assertIn("--revision-suffix r", auth_update)
        registry = next(c for c in calls if c.startswith("containerapp registry set"))
        self.assertIn("--password <redacted>", registry)
        self.assertNotIn("fake-acr-password", registry)
        self.assertIn("--remove-env-vars OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS", auth_update)
        self.assertNotIn("--replace-env-vars", auth_update)
        self.assertNotIn("--secrets", auth_update)
        self.assertIn("oauth-enc-key-testdeploytag=<redacted>", calls[secret_idx])
        self.assertIn("auth-client-secret=<redacted>", calls[secret_idx])
        self.assertIn("OAUTH_STORAGE_ENCRYPTION_KEY=secretref:oauth-enc-key-testdeploytag", auth_update)
        self.assertFalse(any(c.startswith("containerapp secret remove") for c in calls))
        self.assertTrue(any("acrjarvismcp.azurecr.io/" in c and ":latest" not in c for c in calls))

    def test_rerun_existing_app_updates_image_and_preserves_merge_semantics(self):
        r, calls = self.run_deploy(AUTH_STORAGE, app_exists=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(any(c.startswith("containerapp create") for c in calls))
        updates = [c for c in calls if c.startswith("containerapp update")]
        self.assertEqual(len(updates), 1)
        self.assertIn("--image", updates[0])
        self.assertIn("--set-env-vars", updates[0])
        self.assertIn("--revision-suffix", updates[0])
        self.assertTrue(all("--replace-env-vars" not in c for c in calls))
        self.assertTrue(any(c.startswith("containerapp registry set") for c in calls))
        self.assertTrue(any(c.startswith("containerapp secret set") for c in calls))

    def test_previous_key_is_kept_when_set(self):
        r, calls = self.run_deploy(
            {
                **AUTH_STORAGE,
                "OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS": "old-fernet-key",
                "AZ_ACTIVE_REVISION": "jarvis-trading-mcp--live",
                "AZ_ACTIVE_SECRET_REFS": "auth-client-secret,oauth-enc-key-oldtag",
            },
            app_exists=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(any(c.startswith("containerapp secret remove") for c in calls))
        update = next(c for c in calls if c.startswith("containerapp update"))
        self.assertNotIn("--remove-env-vars", update)

    def test_rotation_points_previous_at_the_live_key_secret(self):
        r, calls = self.run_deploy(
            {
                **AUTH_STORAGE,
                "OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS": "old-fernet-key",
                "AZ_ACTIVE_REVISION": "jarvis-trading-mcp--live",
                "AZ_ACTIVE_SECRET_REFS": "auth-client-secret,oauth-enc-key-oldtag",
            },
            app_exists=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        secret = next(c for c in calls if c.startswith("containerapp secret set"))
        self.assertIn("oauth-enc-key-testdeploytag=<redacted>", secret)
        self.assertNotIn("oauth-enc-key-oldtag=", secret)
        self.assertNotIn("auth-client-secret=", secret)
        update = next(c for c in calls if c.startswith("containerapp update"))
        self.assertIn(
            "OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS=secretref:oauth-enc-key-oldtag",
            update,
        )
        self.assertFalse(any(c.startswith("containerapp secret remove") for c in calls))

    def test_secret_set_never_targets_a_live_revision_secret(self):
        r, calls = self.run_deploy(
            {
                **AUTH_STORAGE,
                "AZ_ACTIVE_REVISION": "jarvis-trading-mcp--live",
                "AZ_ACTIVE_SECRET_REFS": "auth-client-secret,oauth-enc-key-testdeploytag",
            },
            app_exists=True,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(any(c.startswith("containerapp secret set") for c in calls))
        self.assertIn("referenced by an active revision", r.stderr)

    def test_dirty_tree_refuses_build(self):
        dirty = os.path.join(REPO, ".dirty-deploy-test")
        with open(dirty, "w") as f:
            f.write("dirty\n")
        try:
            r, calls = self.run_deploy({"IMAGE_TAG": ""})
        finally:
            os.remove(dirty)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(calls, [])
        self.assertIn("dirty working tree", r.stderr)

    def test_image_tag_skips_build(self):
        r, calls = self.run_deploy({"IMAGE_TAG": "rollbacktag"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(any(c.startswith("acr build") for c in calls))
        self.assertTrue(any(c.startswith("acr repository show") for c in calls))
        self.assertTrue(any("rollbacktag" in c for c in calls))

    def test_deploy_does_not_remove_old_key_secrets(self):
        r, calls = self.run_deploy(AUTH_STORAGE, app_exists=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(any(c.startswith("containerapp secret remove") for c in calls))

    def _run_cleanup(self, secret_name, extra):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "az-calls.log")
            az = os.path.join(d, "az")
            with open(az, "w") as f:
                f.write(AZ_STUB)
            os.chmod(az, os.stat(az).st_mode | stat.S_IEXEC)
            env = dict(os.environ)
            env["PATH"] = d + os.pathsep + env.get("PATH", "")
            env["AZ_LOG"] = log
            env.update(extra)
            r = subprocess.run(
                ["bash", os.path.join(REPO, "scripts/cleanup-oauth-key-secret.sh"), secret_name],
                cwd=REPO,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            calls = []
            if os.path.exists(log):
                with open(log) as f:
                    calls = [line.rstrip("\n") for line in f if line.strip()]
        return r, calls

    def test_cleanup_refuses_secret_referenced_by_active_revision(self):
        r, calls = self._run_cleanup(
            "oauth-enc-key-oldtag",
            {
                "AZ_ACTIVE_REVISION": "jarvis-trading-mcp--live",
                "AZ_ACTIVE_SECRET_REFS": "oauth-enc-key-oldtag",
            },
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(any(c.startswith("containerapp secret remove") for c in calls))
        self.assertIn("still references", r.stderr)

    def test_cleanup_removes_unreferenced_versioned_secret(self):
        r, calls = self._run_cleanup(
            "oauth-enc-key-oldtag",
            {
                "AZ_ACTIVE_REVISION": "jarvis-trading-mcp--live",
                "AZ_ACTIVE_SECRET_REFS": "oauth-enc-key-newtag",
            },
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(any(c.startswith("containerapp secret remove") for c in calls))

    def test_missing_image_tag_stops_before_secrets(self):
        r, calls = self.run_deploy(
            {**AUTH_STORAGE, "IMAGE_TAG": "missingtag", "AZ_IMAGE_MISSING": "1"}
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue(any(c.startswith("acr repository show") for c in calls))
        self.assertFalse(any(c.startswith("containerapp secret set") for c in calls))
        self.assertIn("IMAGE_TAG", r.stderr)


if __name__ == "__main__":
    unittest.main()
