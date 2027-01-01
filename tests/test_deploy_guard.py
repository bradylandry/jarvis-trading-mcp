"""deploy.sh stops before any az call when sign-in settings are half set.

The az stub records every call and succeeds, so a full rerun can be asserted.
Secrets are redacted from the log.
"""
import base64
import hashlib
import os
import stat
import subprocess
import tempfile
import unittest

from cryptography.fernet import Fernet
from friend_mcp.oauth_storage import OAuthClientStorage

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRET = "fake-client-secret-value-0123"
FERNET = "_yZ4n6WFq16--soRMaeD4wSNflxBAeYm-JxfkMmtNSg="
FERNET_NEW = "KWgOGUKLL9GTb6DsTDPeZyWjMCDrE7yzFe68BQk56p8="


def fingerprint(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


KEY_SECRET = "oauth-" + fingerprint(FERNET)
KEY_SECRET_NEW = "oauth-" + fingerprint(FERNET_NEW)
AUTH_SECRET = "auth-" + fingerprint(SECRET)
AUTH_SECRET_NEW = "auth-" + fingerprint("changed-client-secret")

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
if "--secrets" in args and os.environ.get("AZ_SECRET_LOG"):
    idx = args.index("--secrets")
    with open(os.environ["AZ_SECRET_LOG"], "a") as f:
        for arg in args[idx + 1 :]:
            if arg.startswith("-"):
                break
            if "=" in arg:
                f.write(arg + "\n")

joined = " ".join(args)
if args[:2] == ["containerapp", "show"] and "--query" not in args:
    sys.exit(0 if os.environ.get("AZ_APP_EXISTS") == "1" else 1)
if "properties.configuration.ingress.fqdn" in joined:
    print("jarvis-trading-mcp.example.azurecontainerapps.io")
    sys.exit(0)
if "properties.latestReadyRevisionName" in joined:
    print(os.environ.get("AZ_LATEST_READY", ""))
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
    if "--all" in args:
        names = os.environ.get("AZ_ALL_REVISIONS") or os.environ.get("AZ_ACTIVE_REVISIONS", "")
    elif "trafficWeight" in joined:
        names = os.environ.get("AZ_TRAFFIC_REVISION", "")
    else:
        names = os.environ.get("AZ_ACTIVE_REVISIONS", "")
    for name in names.split():
        if name:
            print(name)
    sys.exit(0)
if args[:3] == ["containerapp", "revision", "show"]:
    if os.environ.get("AZ_REVISION_SHOW_FAIL") == "1":
        print("revision show failed", file=sys.stderr)
        sys.exit(1)
    rev = args[args.index("--revision") + 1]
    raw = os.environ.get("AZ_REVISION_REFS", "")
    refs = []
    for item in raw.split(";"):
        if not item:
            continue
        name, _, refcsv = item.partition("=")
        if name == rev:
            refs = [r for r in refcsv.split(",") if r]
    env = []
    for ref in refs:
        if ref.startswith("prev:"):
            env.append({"name": "OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS", "secretRef": ref[5:]})
        elif ref.startswith("auth-"):
            env.append({"name": "AUTH_CLIENT_SECRET", "secretRef": ref})
        else:
            env.append({"name": "OAUTH_STORAGE_ENCRYPTION_KEY", "secretRef": ref})
    print(__import__("json").dumps({"properties": {"template": {"containers": [{"env": env}]}}}))
    sys.exit(0)
if args[:3] == ["containerapp", "secret", "list"]:
    if os.environ.get("AZ_LIST_FAIL") == "1":
        print("secret list failed", file=sys.stderr)
        sys.exit(1)
    for name in os.environ.get("AZ_EXISTING_SECRETS", "").split():
        if name:
            print(name)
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
            secret_log = os.path.join(d, "az-secrets.log")
            env["AZ_SECRET_LOG"] = secret_log
            if app_exists:
                env["AZ_APP_EXISTS"] = "1"
            env.setdefault("IMAGE_TAG", "testdeploytag")
            env.pop("ROTATE_OAUTH_KEY", None)
            env.pop("OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS", None)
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
            self.secret_values = {}
            if os.path.exists(secret_log):
                with open(secret_log) as f:
                    for line in f:
                        name, _, value = line.rstrip("\n").partition("=")
                        if name:
                            self.secret_values[name] = value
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
        self.assertIn(KEY_SECRET + "=<redacted>", calls[secret_idx])
        self.assertIn(AUTH_SECRET + "=<redacted>", calls[secret_idx])
        self.assertIn("OAUTH_STORAGE_ENCRYPTION_KEY=secretref:" + KEY_SECRET, auth_update)
        self.assertIn("AUTH_CLIENT_SECRET=secretref:" + AUTH_SECRET, auth_update)
        self.assertNotIn(fingerprint(FERNET) + fingerprint(FERNET), out)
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

    def live_env(self, key_secret, auth_secret=AUTH_SECRET, revision="jarvis-trading-mcp--live"):
        return {
            "AZ_ACTIVE_REVISIONS": revision,
            "AZ_TRAFFIC_REVISION": revision,
            "AZ_LATEST_READY": revision,
            "AZ_REVISION_REFS": revision + "=" + auth_secret + "," + key_secret,
            "AZ_EXISTING_SECRETS": auth_secret + " " + key_secret,
        }

    def test_previous_key_env_is_rejected(self):
        r, calls = self.run_deploy(
            {**AUTH_STORAGE, "OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS": "old-fernet-key"}
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(calls, [])
        self.assertIn("ROTATE_OAUTH_KEY=1", r.stderr)

    def test_same_tag_rerun_reuses_existing_fingerprint_secrets(self):
        r, calls = self.run_deploy(
            {**AUTH_STORAGE, **self.live_env(KEY_SECRET)},
            app_exists=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(any(c.startswith("containerapp secret set") for c in calls))
        update = next(c for c in calls if c.startswith("containerapp update"))
        self.assertIn("OAUTH_STORAGE_ENCRYPTION_KEY=secretref:" + KEY_SECRET, update)

    def test_rotation_step_3_and_5_on_the_same_tag(self):
        r, calls = self.run_deploy(
            {
                **AUTH_STORAGE,
                "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET_NEW,
                "ROTATE_OAUTH_KEY": "1",
                **self.live_env(KEY_SECRET),
            },
            app_exists=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        secret = next(c for c in calls if c.startswith("containerapp secret set"))
        self.assertIn(KEY_SECRET_NEW + "=<redacted>", secret)
        self.assertNotIn(KEY_SECRET + "=", secret)
        update = next(c for c in calls if c.startswith("containerapp update"))
        self.assertIn("OAUTH_STORAGE_ENCRYPTION_KEY=secretref:" + KEY_SECRET_NEW, update)
        self.assertIn(
            "OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS=secretref:" + KEY_SECRET,
            update,
        )
        self.assertNotIn("--remove-env-vars", update)

        r, calls = self.run_deploy(
            {
                **AUTH_STORAGE,
                "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET_NEW,
                **self.live_env(KEY_SECRET_NEW),
            },
            app_exists=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(any(c.startswith("containerapp secret set") for c in calls))
        update = next(c for c in calls if c.startswith("containerapp update"))
        self.assertIn("--remove-env-vars OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS", update)
        self.assertFalse(any(c.startswith("containerapp secret remove") for c in calls))

    def test_rotation_refuses_two_active_revisions_with_different_keys(self):
        r, calls = self.run_deploy(
            {
                **AUTH_STORAGE,
                "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET_NEW,
                "ROTATE_OAUTH_KEY": "1",
                "AZ_ACTIVE_REVISIONS": "rev-old rev-new",
                "AZ_TRAFFIC_REVISION": "rev-new",
                "AZ_LATEST_READY": "rev-new",
                "AZ_REVISION_REFS": "rev-old=" + KEY_SECRET + ";rev-new=" + KEY_SECRET_NEW,
                "AZ_EXISTING_SECRETS": KEY_SECRET + " " + KEY_SECRET_NEW + " " + AUTH_SECRET,
            },
            app_exists=True,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(any(c.startswith("containerapp secret set") for c in calls))
        self.assertIn("more than one OAuth key secret", r.stderr)

    def test_rotation_same_key_either_revision_order(self):
        for order in ("rev-b rev-a", "rev-a rev-b"):
            r, calls = self.run_deploy(
                {
                    **AUTH_STORAGE,
                    "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET_NEW,
                    "ROTATE_OAUTH_KEY": "1",
                    "AZ_ACTIVE_REVISIONS": order,
                    "AZ_TRAFFIC_REVISION": "rev-a",
                    "AZ_LATEST_READY": "rev-a",
                    "AZ_REVISION_REFS": "rev-a=" + KEY_SECRET + ";rev-b=" + KEY_SECRET,
                    "AZ_EXISTING_SECRETS": KEY_SECRET + " " + AUTH_SECRET,
                },
                app_exists=True,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            update = next(c for c in calls if c.startswith("containerapp update"))
            self.assertIn(
                "OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS=secretref:" + KEY_SECRET,
                update,
            )

    def test_rotation_without_live_key_fails_before_secret_set(self):
        r, calls = self.run_deploy(
            {
                **AUTH_STORAGE,
                "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET_NEW,
                "ROTATE_OAUTH_KEY": "1",
            },
            app_exists=True,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(any(c.startswith("containerapp secret set") for c in calls))
        self.assertIn("no OAuth key secret", r.stderr)

    def test_changed_key_without_rotate_is_refused(self):
        r, calls = self.run_deploy(
            {
                **AUTH_STORAGE,
                "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET_NEW,
                **self.live_env(KEY_SECRET),
            },
            app_exists=True,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(any(c.startswith("containerapp secret set") for c in calls))
        self.assertIn("ROTATE_OAUTH_KEY=1", r.stderr)

    def test_finish_rotation_refuses_while_old_revision_is_active(self):
        r, calls = self.run_deploy(
            {
                **AUTH_STORAGE,
                "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET_NEW,
                "AZ_ACTIVE_REVISIONS": "rev-old rev-new",
                "AZ_TRAFFIC_REVISION": "rev-new",
                "AZ_LATEST_READY": "rev-new",
                "AZ_REVISION_REFS": "rev-old=" + KEY_SECRET + ";rev-new=" + KEY_SECRET_NEW,
                "AZ_EXISTING_SECRETS": KEY_SECRET + " " + KEY_SECRET_NEW + " " + AUTH_SECRET,
            },
            app_exists=True,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(any(c.startswith("containerapp secret set") for c in calls))
        self.assertIn("finish the overlap first", r.stderr)

    def test_failed_revision_show_prints_one_line_and_stops(self):
        r, calls = self.run_deploy(
            {
                **AUTH_STORAGE,
                **self.live_env(KEY_SECRET),
                "AZ_REVISION_SHOW_FAIL": "1",
            },
            app_exists=True,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(any(c.startswith("containerapp secret set") for c in calls))
        self.assertIn("could not read revision", r.stderr)
        self.assertIn("az containerapp revision show", r.stderr)
        self.assertNotIn("revision show failed", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertNotIn("Traceback", r.stdout)

    def runtime_accepts_fernet_key(self, key):
        try:
            OAuthClientStorage.validate_fernet_key(key, "OAUTH_STORAGE_ENCRYPTION_KEY")
        except SystemExit:
            return False
        return True

    def test_deploy_and_runtime_agree_on_fernet_keys(self):
        padded = FERNET
        generated = Fernet.generate_key().decode("ascii")
        canonical = set("AEIMQUYcgkosw048")
        body = padded.rstrip("=")
        bad_last = next(c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if c not in canonical)
        cases = {
            "standard base64 slash": "Co8DrF7xAEb4kg3yNwCnpsQw3/gOCV6I8Erv1peiOAk=",
            "standard base64 plus": "kMriNQS+CYyhdUaGviJ1dG4gPXFdUbbk59eSPhCL2ZI=",
            "unpadded urlsafe": padded.rstrip("="),
            "padded urlsafe": padded,
            "wrong length": base64.urlsafe_b64encode(b"short-key").decode("ascii"),
            "whitespace": "  " + padded + "  ",
            "trailing data": padded + "AAAA",
            "doubled paste": padded + padded,
            "non-canonical last character": body[:-1] + bad_last + "=",
            "interior whitespace": padded[:10] + " " + padded[10:],
            "non-ascii letter": padded[:5] + "é" + padded[6:],
            "nbsp padded": "\u00a0" + padded + "\u00a0",
            "generated padded": generated,
            "generated unpadded": generated.rstrip("="),
        }
        for label, key in cases.items():
            runtime_ok = self.runtime_accepts_fernet_key(key)
            r, calls = self.run_deploy({**AUTH_STORAGE, "OAUTH_STORAGE_ENCRYPTION_KEY": key})
            deploy_ok = r.returncode == 0
            self.assertEqual(deploy_ok, runtime_ok, label + ": " + r.stderr)
            if not deploy_ok:
                self.assertEqual(calls, [], label)
                self.assertIn("not a valid Fernet key", r.stderr)
            self.assertNotIn(key.strip(), r.stdout + r.stderr)

    def bash_ascii_strip(self, value):
        with open(os.path.join(REPO, "deploy.sh")) as f:
            text = f.read()
        start = text.index("ascii_strip() {")
        end = text.index("\n}\n", start) + 3
        script = text[start:end] + '\nascii_strip "$VALUE"\n'
        r = subprocess.run(
            ["bash", "-c", script],
            env={**os.environ, "VALUE": value},
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_bash_and_python_ascii_strip_agree(self):
        cases = {
            "space": "  secret-value  ",
            "tab": "\tsecret-value\t",
            "lf": "\nsecret-value\n",
            "cr": "\rsecret-value\r",
            "vt": "\vsecret-value\v",
            "ff": "\fsecret-value\f",
            "nbsp": "\u00a0secret-value\u00a0",
        }
        for label, value in cases.items():
            bash_out = self.bash_ascii_strip(value)
            python_out = OAuthClientStorage.strip_ascii(value)
            self.assertEqual(bash_out, python_out, label)
        self.assertEqual(self.bash_ascii_strip(cases["nbsp"]), cases["nbsp"])

    def test_nbsp_padded_client_secret_is_kept_on_both_sides(self):
        nbsp_secret = "\u00a0" + SECRET + "\u00a0"
        r, calls = self.run_deploy({**AUTH_STORAGE, "AUTH_CLIENT_SECRET": nbsp_secret})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        secret = next(c for c in calls if c.startswith("containerapp secret set"))
        self.assertIn("auth-" + fingerprint(nbsp_secret) + "=<redacted>", secret)
        self.assertNotIn(AUTH_SECRET + "=", secret)
        self.assertEqual(
            OAuthClientStorage.strip_ascii(nbsp_secret),
            nbsp_secret,
        )
        self.assertNotIn(SECRET, r.stdout + r.stderr)

    def test_unpadded_and_padded_fernet_keys_share_one_secret(self):
        unpadded = FERNET.rstrip("=")
        r, calls = self.run_deploy(
            {**AUTH_STORAGE, "OAUTH_STORAGE_ENCRYPTION_KEY": unpadded}
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        secret = next(c for c in calls if c.startswith("containerapp secret set"))
        self.assertIn(KEY_SECRET + "=<redacted>", secret)
        self.assertEqual(self.secret_values.get(KEY_SECRET), FERNET)
        self.assertNotIn(FERNET, r.stdout + r.stderr)
        self.assertNotIn(unpadded, r.stdout + r.stderr)

        r, calls = self.run_deploy(
            {
                **AUTH_STORAGE,
                "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET,
                "AZ_EXISTING_SECRETS": KEY_SECRET + " " + AUTH_SECRET,
                **self.live_env(KEY_SECRET),
            },
            app_exists=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(any(c.startswith("containerapp secret set") for c in calls))
        self.assertNotIn("ROTATE_OAUTH_KEY", r.stderr)

        r, calls = self.run_deploy(
            {**AUTH_STORAGE, "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET}
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.secret_values.get(KEY_SECRET), FERNET)
        r, calls = self.run_deploy(
            {
                **AUTH_STORAGE,
                "OAUTH_STORAGE_ENCRYPTION_KEY": unpadded,
                "AZ_EXISTING_SECRETS": KEY_SECRET + " " + AUTH_SECRET,
                **self.live_env(KEY_SECRET),
            },
            app_exists=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(any(c.startswith("containerapp secret set") for c in calls))
        self.assertNotIn(FERNET, r.stdout + r.stderr)
        self.assertNotIn(unpadded, r.stdout + r.stderr)

    def test_client_secret_whitespace_is_stripped_before_fingerprint(self):
        r, calls = self.run_deploy(
            {**AUTH_STORAGE, "AUTH_CLIENT_SECRET": "  " + SECRET + "  "}
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        secret = next(c for c in calls if c.startswith("containerapp secret set"))
        self.assertIn(AUTH_SECRET + "=<redacted>", secret)
        self.assertNotIn(fingerprint("  " + SECRET + "  "), secret)

    def test_missing_python3_stops_before_az(self):
        with tempfile.TemporaryDirectory() as d:
            os.symlink("/bin/bash", os.path.join(d, "bash"))
            os.symlink("/bin/date", os.path.join(d, "date"))
            az = os.path.join(d, "az")
            with open(az, "w") as f:
                f.write("#!/bin/bash\n")
                f.write('echo "$*" >> "$AZ_LOG"\n')
            os.chmod(az, os.stat(az).st_mode | stat.S_IEXEC)
            r, calls = self.run_deploy({**AUTH_STORAGE, "PATH": d})
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(calls, [])
        self.assertIn("python3 is required to read revision JSON", r.stderr)
        self.assertNotIn("not a valid Fernet key", r.stderr)
        self.assertNotIn("could not read the OAuth key secret", r.stderr)

    def test_invalid_fernet_key_stops_before_az(self):
        r, calls = self.run_deploy(
            {**AUTH_STORAGE, "OAUTH_STORAGE_ENCRYPTION_KEY": "not-a-fernet-key"}
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(calls, [])
        self.assertIn("not a valid Fernet key", r.stderr)
        self.assertNotIn("not-a-fernet-key", r.stdout + r.stderr)

    def test_failed_rotation_revision_is_named_in_the_refusal(self):
        r, calls = self.run_deploy(
            {
                **AUTH_STORAGE,
                "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET,
                "AZ_ACTIVE_REVISIONS": "rev-a rev-b",
                "AZ_TRAFFIC_REVISION": "rev-a",
                "AZ_LATEST_READY": "rev-a",
                "AZ_REVISION_REFS": "rev-a=" + AUTH_SECRET + "," + KEY_SECRET + ";rev-b=" + KEY_SECRET_NEW,
                "AZ_EXISTING_SECRETS": KEY_SECRET + " " + KEY_SECRET_NEW + " " + AUTH_SECRET,
            },
            app_exists=True,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(any(c.startswith("containerapp secret set") for c in calls))
        self.assertIn("rev-b", r.stderr)
        self.assertIn("deactivate", r.stderr)

    def test_rerun_rotation_keeps_live_previous_reference(self):
        r, calls = self.run_deploy(
            {
                **AUTH_STORAGE,
                "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET_NEW,
                "ROTATE_OAUTH_KEY": "1",
                "AZ_ACTIVE_REVISIONS": "rev-b",
                "AZ_TRAFFIC_REVISION": "rev-b",
                "AZ_LATEST_READY": "rev-b",
                "AZ_REVISION_REFS": "rev-b=" + AUTH_SECRET + "," + KEY_SECRET_NEW + ",prev:" + KEY_SECRET,
                "AZ_EXISTING_SECRETS": KEY_SECRET + " " + KEY_SECRET_NEW + " " + AUTH_SECRET,
            },
            app_exists=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        update = next(c for c in calls if c.startswith("containerapp update"))
        self.assertIn(
            "OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS=secretref:" + KEY_SECRET,
            update,
        )
        self.assertNotIn(
            "OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS=secretref:" + KEY_SECRET_NEW,
            update,
        )

    def test_rerun_rotation_without_live_previous_does_not_reset_to_current(self):
        r, calls = self.run_deploy(
            {
                **AUTH_STORAGE,
                "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET_NEW,
                "ROTATE_OAUTH_KEY": "1",
                **self.live_env(KEY_SECRET_NEW),
            },
            app_exists=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        update = next(c for c in calls if c.startswith("containerapp update"))
        self.assertNotIn("OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS=secretref:", update)
        self.assertIn("--remove-env-vars OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS", update)

    def test_canary_recovery_docs_use_rotate_flow(self):
        docs = os.path.join(REPO, "docs/oauth-durable-storage.md")
        with open(docs) as f:
            text = f.read()
        lost = text.split("**Lost current key, old key still known.**", 1)[1].split(
            "**New key deployed without rotation.**", 1
        )[0]
        self.assertIn("ROTATE_OAUTH_KEY=1", lost)
        self.assertIn("recovered", lost)
        recovery = text.split("**New key deployed without rotation.**", 1)[1].split(
            "**Failed rotation revision.**", 1
        )[0]
        self.assertIn("ROTATE_OAUTH_KEY=1", recovery)
        self.assertNotIn("_PREVIOUS", recovery)
        self.assertNotIn("same flow as rollback", recovery)
        self.assertIn("deactivate the failed new-key revision", recovery)
        self.assertIn("revision deactivate", recovery)
        self.assertIn("manual or legacy", recovery)
        failed = text.split("**Failed rotation revision.**", 1)[1].split("**Rollback", 1)[0]
        self.assertIn("deactivate", failed)
        self.assertIn(
            "Before any rollback, roll the new key (B) forward with `ROTATE_OAUTH_KEY=1`",
            failed,
        )
        self.assertNotIn("already rewrote", failed)
        rollback = text.split("**Rollback after rotation.**", 1)[1].split("## Local development", 1)[0]
        self.assertIn("ROTATE_OAUTH_KEY=1", rollback)
        self.assertIn("IMAGE_TAG", rollback)
        self.assertIn("revision deactivate", rollback)
        self.assertIn("cannot restart", text)
        self.assertIn("20 characters", text)
        self.assertNotIn("oauth-enc-key", text)
        self.assertIn("oauth-<old fingerprint>", text)
        self.assertIn("known-good", failed)
        self.assertIn("ROTATE_OAUTH_KEY=1", text.split("## Runtime behaviour", 1)[0])

    def test_changed_client_secret_gets_a_new_name(self):
        r, calls = self.run_deploy(
            {
                **AUTH_STORAGE,
                "AUTH_CLIENT_SECRET": "changed-client-secret",
                **self.live_env(KEY_SECRET),
            },
            app_exists=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        secret = next(c for c in calls if c.startswith("containerapp secret set"))
        self.assertIn(AUTH_SECRET_NEW + "=<redacted>", secret)
        self.assertNotIn(AUTH_SECRET + "=", secret)
        update = next(c for c in calls if c.startswith("containerapp update"))
        self.assertIn("AUTH_CLIENT_SECRET=secretref:" + AUTH_SECRET_NEW, update)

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

    def test_cleanup_refuses_secret_referenced_by_inactive_revision(self):
        r, calls = self._run_cleanup(
            KEY_SECRET,
            {
                "AZ_ALL_REVISIONS": "rev-live rev-old",
                "AZ_REVISION_REFS": "rev-live=" + KEY_SECRET_NEW + ";rev-old=" + KEY_SECRET,
            },
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(any(c.startswith("containerapp secret remove") for c in calls))
        self.assertIn("still references", r.stderr)

    def test_cleanup_refuses_non_matching_name(self):
        r, calls = self._run_cleanup("auth-client-secret", {})
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(calls, [])
        self.assertIn("name must be", r.stderr)

    def test_cleanup_failed_revision_show_prints_one_line_and_stops(self):
        r, calls = self._run_cleanup(
            KEY_SECRET,
            {
                "AZ_ALL_REVISIONS": "rev-live",
                "AZ_REVISION_SHOW_FAIL": "1",
            },
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(any(c.startswith("containerapp secret remove") for c in calls))
        self.assertIn("could not read revision", r.stderr)
        self.assertIn("az containerapp revision show", r.stderr)
        self.assertNotIn("revision show failed", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertNotIn("Traceback", r.stdout)

    def test_cleanup_removes_unreferenced_fingerprint_secret(self):
        r, calls = self._run_cleanup(
            KEY_SECRET,
            {
                "AZ_ALL_REVISIONS": "rev-live rev-old",
                "AZ_REVISION_REFS": "rev-live=" + KEY_SECRET_NEW + ";rev-old=" + KEY_SECRET_NEW,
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
