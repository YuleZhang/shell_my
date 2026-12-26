import contextlib
import io
import json
import os
import secrets
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_pool.cli import install_profile, main, render_status
from codex_pool.config import Config, PoolError
from codex_pool.state import Pool
from support import fixture


class ConfigCliTests(unittest.TestCase):
    def setUp(self):
        self.temp, self.fake, _ = fixture()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.credentials = self.root / "credentials.json"
        self.credentials.write_text(json.dumps(self.fake.keys))
        self.credentials.chmod(0o600)
        self.path = self.root / "config.json"
        self.data = {"upstream_base_url": "https://api.example.invalid/v1",
            "credentials_file": str(self.credentials), "accounts": self.fake.accounts,
            "quota_command": ["private-quota-adapter"], "currency": "USD", "model": "test-model",
            "state_dir": str(self.root / "state")}
        self.save()

    def save(self):
        self.path.write_text(json.dumps(self.data))
        self.path.chmod(0o600)

    def test_private_inputs_and_plaintext_remote_rejected(self):
        config = Config(self.path)
        self.assertEqual(len(config.keys), 3)
        self.credentials.chmod(0o644)
        with self.assertRaises(PoolError):
            Config(self.path)
        self.credentials.chmod(0o600)
        self.data["upstream_base_url"] = "http://api.example.invalid/v1"
        self.save()
        with self.assertRaises(PoolError):
            Config(self.path)

    def test_private_files_inside_a_checkout_are_rejected(self):
        (self.root / ".git").mkdir()
        with self.assertRaises(PoolError):
            Config(self.path)

    def test_bad_header_cannot_override_authorization(self):
        self.data["upstream_headers"] = {"Authorization": secrets.token_urlsafe(32)}
        self.save()
        with self.assertRaises(PoolError):
            Config(self.path)

    def test_profile_is_private_idempotent_and_contains_only_local_credential(self):
        config = Config(self.path)
        home = self.root / "codex-home"
        home.mkdir()
        base = home / "config.toml"
        base.write_text('model = "existing-model"\n')
        with patch.dict(os.environ, {"CODEX_HOME": str(home)}):
            target = install_profile(config)
            self.assertEqual(install_profile(config), target)
        content = target.read_text()
        self.assertEqual(target, home / "pool.config.toml")
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(base.read_text(), 'model = "existing-model"\n')
        self.assertIn('supports_websockets = false', content)
        self.assertIn('model_reasoning_effort = "medium"', content)
        self.assertNotIn(config.upstream, content)
        self.assertIn((config.state_dir / "gateway.key").read_text().strip(), content)
        for credential in config.keys.values():
            self.assertNotIn(credential, content)

    def test_profile_preserves_existing_user_file(self):
        home = self.root / "codex-home"
        home.mkdir()
        target = home / "pool.config.toml"
        target.write_text('model = "user-choice"\n')
        target.chmod(0o600)
        with patch.dict(os.environ, {"CODEX_HOME": str(home)}), self.assertRaises(PoolError):
            install_profile(Config(self.path))
        self.assertEqual(target.read_text(), 'model = "user-choice"\n')

    def test_profile_command_does_not_print_any_credential_or_query_gateway(self):
        output = io.StringIO()
        with patch.dict(os.environ, {"CODEX_HOME": str(self.root / "codex-home")}), \
             patch("codex_pool.cli.request_local") as request, contextlib.redirect_stdout(output):
            self.assertEqual(main(["--config", str(self.path), "profile"]), 0)
        request.assert_not_called()
        token = (self.root / "state/gateway.key").read_text().strip()
        self.assertNotIn(token, output.getvalue())
        for credential in self.fake.keys.values():
            self.assertNotIn(credential, output.getvalue())

    def test_parse_errors_are_safe(self):
        output = io.StringIO()
        self.path.write_text('{"bad":' + secrets.token_hex(16))
        with contextlib.redirect_stderr(output):
            self.assertEqual(main(["--config", str(self.path), "status"]), 2)
        self.assertEqual(output.getvalue(), "Invalid private JSON configuration\n")

    def test_status_defaults_to_bars_and_json_remains_available(self):
        pool = Pool(self.fake)
        self.addCleanup(pool.close)
        data = pool.status()
        for flags in ([], ["--json"]):
            output = io.StringIO()
            with patch("codex_pool.cli.request_local", return_value=data) as request, \
                 contextlib.redirect_stdout(output):
                self.assertEqual(main(["--config", str(self.path), "status"] + flags), 0)
            request.assert_called_once()
            if flags:
                self.assertEqual(json.loads(output.getvalue()), data)
            else:
                self.assertIn("CODEX POOL", output.getvalue())
                self.assertIn("unknown", output.getvalue())
                self.assertIn("RESERVE", output.getvalue())
                self.assertNotIn("\033", output.getvalue())

    def test_report_formats_budget_and_preserves_json_without_quota_queries(self):
        pool = Pool(self.fake)
        self.addCleanup(pool.close)
        data = pool.report("month")
        for flags in ([], ["--json"]):
            output = io.StringIO()
            with patch("codex_pool.cli.request_local", return_value=data) as request, \
                 contextlib.redirect_stdout(output):
                self.assertEqual(main(["--config", str(self.path), "report", "--period", "month"] + flags), 0)
            self.assertEqual(request.call_args[0][1], "/pool/report?period=month")
            if flags:
                self.assertEqual(json.loads(output.getvalue()), data)
            else:
                self.assertIn("USAGE & BUDGET", output.getvalue())
                self.assertIn("No requests", output.getvalue())

    def test_calibration_exclusivity_requires_explicit_boolean(self):
        self.assertFalse(Config(self.path).calibration_exclusive)
        self.data["calibration_exclusive"] = "true"
        self.save()
        with self.assertRaises(PoolError):
            Config(self.path)

    def test_status_sorts_each_tier_by_balance_with_unknown_last(self):
        pool = Pool(self.fake)
        self.addCleanup(pool.close)
        data = pool.status()
        template = data["accounts"][0]
        data["accounts"] = [dict(template, id=name, priority=tier, total="100", remaining=left)
                            for tier in ("normal", "low")
                            for name, left in [(tier + "-unknown", None), (tier + "-a", "9.5"),
                                               (tier + "-z", "10.25"), (tier + "-zero", "0")]]
        rows = [line.split()[0] for line in render_status(data).splitlines() if line.startswith("  ")]
        self.assertEqual(rows, [tier + suffix for tier in ("normal", "low")
                               for suffix in ("-z", "-a", "-zero", "-unknown")])

    def test_status_distinguishes_unknown_stale_exhausted_and_retries(self):
        pool = Pool(self.fake)
        self.addCleanup(pool.close)
        data = pool.status()
        alpha, beta, reserve = data["accounts"]
        alpha.update(total="100", remaining="75", checked=1, refresh_complete=1)
        beta.update(quota_error=1, refresh_attempts=21)
        reserve.update(total="100", remaining="0", exhausted=1, checked=1, refresh_complete=1)
        text = render_status(data, width=80, unicode=False)
        self.assertIn("2/3", text)
        self.assertIn("75.0%", text)
        self.assertIn("FAILED 21/21", text)
        self.assertIn("EXHAUSTED", text)
        self.assertIn("?" * 16, text)
        self.assertIn("#", text)
        data["refresh_in_progress"] = True
        beta.update(total="100", remaining="10", refresh_attempts=2)
        self.assertIn("RETRY 2/21 STALE", render_status(data))
        self.assertIn("\033", render_status(data, color=True))


if __name__ == "__main__":
    unittest.main()
