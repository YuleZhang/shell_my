"""Opt-in native CLI smoke test: all model requests terminate at a loopback fixture."""

import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import test_gateway


class NativeCliTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("CODEX_POOL_NATIVE_TEST") == "1" and shutil.which("codex"),
                         "set CODEX_POOL_NATIVE_TEST=1 to exercise the installed Codex")
    def test_existing_provider_resume_through_pool_preserves_identity_and_auth(self):
        fixture = test_gateway.GatewayTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.mode = "native"
        root = Path(fixture.temp.name)
        home = root / "legacy-home"
        home.mkdir(mode=0o700)
        # The profile initially inherits a direct provider from the base config.
        base_config = '\n'.join(['[model_providers.legacy]', 'name = "Legacy provider"',
            'base_url = "http://127.0.0.1:%d/v1"' % fixture.upstream.server_port,
            'experimental_bearer_token = ' + json.dumps(fixture.config.keys["alpha"]),
            'wire_api = "responses"', 'supports_websockets = false', 'requires_openai_auth = false'])
        (home / "config.toml").write_text(base_config)
        header = 'model_provider = "legacy"\nmodel = "test-model"\nmodel_reasoning_effort = "medium"\n'
        profile = home / "legacy.config.toml"
        profile.write_text(header)
        env = dict(os.environ, CODEX_HOME=str(home))
        for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_THREAD_ID"):
            env.pop(name, None)
        base = [shutil.which("codex"), "-p", "legacy", "--no-daemon", "exec"]

        def run(args):
            result = subprocess.run(base + args, env=env, cwd=root, capture_output=True,
                                    text=True, timeout=60)
            self.assertEqual(result.returncode, 0, "Native legacy-provider resume failed")
            self.assertIn("pool-smoke-ok", result.stdout)
            return [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]

        events = run(["--skip-git-repo-check", "--json", "Reply only pool-smoke-ok; do not use tools."])
        session = next(event["thread_id"] for event in events if event.get("type") == "thread.started")
        self.assertEqual(fixture.pool.report()["by_day_account_model"], [])
        # Preserve provider ID, overriding both endpoint and authentication in the existing profile.
        profile.write_text(header + base_config.replace(str(fixture.upstream.server_port),
            str(fixture.gateway.server_port)).replace(fixture.config.keys["alpha"], fixture.token)
            + '\nrequest_max_retries = 0\nstream_max_retries = 0\n')
        for _ in range(2):
            run(["resume", "--skip-git-repo-check", "--json", session, "Reply only pool-smoke-ok again."])
        self.assertEqual(len(fixture.received), 3)
        self.assertEqual({next(v for k, v in r[1].items() if k.lower() == "authorization") for r in fixture.received},
                         {"Bearer " + fixture.config.keys["alpha"]})
        usage = fixture.pool.report()["by_day_account_model"][0]
        self.assertEqual(usage["requests"], 2)
        self.assertEqual(fixture.pool.report()["budget"]["models"][0]["efforts"], {"medium": 2})
        self.assertEqual(usage["input_tokens"], 20)
        self.assertEqual(usage["output_tokens"], 10)
        self.assertEqual(len(fixture.pool.status()["bindings"]), 1)
        for rollout in home.glob("sessions/**/*.jsonl"):
            with rollout.open() as stream:
                self.assertEqual(json.loads(next(stream))["payload"]["model_provider"], "legacy")
        self.assertEqual((home / "config.toml").read_text(), base_config)

    @unittest.skipUnless(os.environ.get("CODEX_POOL_NATIVE_TEST") == "1" and shutil.which("codex"),
                         "set CODEX_POOL_NATIVE_TEST=1 to exercise installed Codex against a fake upstream")
    def test_native_profile_resume_and_cli_overrides(self):
        fixture = test_gateway.GatewayTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.mode = "native"
        root = Path(fixture.temp.name)
        home = root / "codex-home"
        home.mkdir(mode=0o700)
        credentials = root / "credentials.json"
        credentials.write_text(json.dumps(fixture.config.keys))
        credentials.chmod(0o600)
        config = root / "config.json"
        config.write_text(json.dumps({"upstream_base_url": fixture.config.upstream,
            "credentials_file": str(credentials), "accounts": fixture.config.accounts,
            "quota_command": ["unused-test-adapter"], "currency": "USD", "model": "test-model",
            "state_dir": str(fixture.config.state_dir), "port": fixture.gateway.server_port}))
        config.chmod(0o600)
        env = dict(os.environ, CODEX_HOME=str(home))
        # Test subprocesses import the same installed/source package as this test.
        import codex_pool
        env["PYTHONPATH"] = str(Path(codex_pool.__file__).parent.parent)
        for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_THREAD_ID"):
            env.pop(name, None)
        setup = subprocess.run([sys.executable, "-m", "codex_pool", "--config", str(config), "profile"],
                               env=env, cwd=root, capture_output=True, text=True, timeout=10)
        self.assertEqual(setup.returncode, 0, "Native profile generation failed")
        base = [shutil.which("codex"), "-p", "pool", "--no-daemon", "exec"]

        def run(args):
            result = subprocess.run(base + args, env=env, cwd=root, capture_output=True,
                                    text=True, timeout=60)
            self.assertEqual(result.returncode, 0, "Native Codex failed against the loopback fixture")
            self.assertIn("pool-smoke-ok", result.stdout)
            return [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]

        events = run(["--skip-git-repo-check", "--json", "Reply only pool-smoke-ok; do not use tools."])
        session = next(event["thread_id"] for event in events if event.get("type") == "thread.started")
        run(["resume", "--skip-git-repo-check", "--json", session, "Reply only pool-smoke-ok again."])
        self.assertEqual(len(fixture.received), 2)
        self.assertEqual(json.loads(fixture.received[0][2])["reasoning"]["effort"], "medium")
        self.assertEqual(fixture.received[0][1]["Authorization"], fixture.received[1][1]["Authorization"])
        self.assertEqual(len(fixture.pool.status()["bindings"]), 1)
        self.assertEqual(len(fixture.queries), 3)
        run(["--skip-git-repo-check", "--json", "-m", "alternate-model", "-c",
             'model_providers.codex_pool.http_headers.X-Codex-Pool-Group="cli-group"',
             "Reply only pool-smoke-ok."])
        self.assertEqual(json.loads(fixture.received[-1][2])["model"], "alternate-model")
        self.assertIn("cli-group", [b["family"] for b in fixture.pool.status()["bindings"]])
