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
