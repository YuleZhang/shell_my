"""Private runtime inputs; no provider endpoints or credentials ship in the package."""

import json
import os
import re
import stat
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit


class PoolError(Exception):
    """An intentionally non-sensitive user-facing error."""


def money(value):
    try:
        result = Decimal(str(value))
        if not result.is_finite() or result < 0:
            raise ValueError
        return result
    except (InvalidOperation, ValueError, TypeError):
        raise PoolError("Invalid nonnegative monetary amount") from None


def outside_checkout(path):
    path = Path(path).expanduser().resolve()
    if any((parent / ".git").exists() for parent in (path.parent, *path.parents)):
        raise PoolError("Keep private configuration and state outside Git checkouts")
    return path


def private_read(path):
    path = outside_checkout(path)
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PoolError("Private files must be owned by this user and have mode 0600")
        return path.read_text(encoding="utf-8")
    except OSError:
        raise PoolError("Cannot read private runtime file") from None


def private_json(path):
    try:
        return json.loads(private_read(path), parse_float=Decimal)
    except ValueError:
        raise PoolError("Invalid private JSON configuration") from None


def default_config():
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "codex-pool/config.json"


class Config:
    def __init__(self, path):
        data = private_json(path)
        if not isinstance(data, dict):
            raise PoolError("Configuration must be a JSON object")
        try:
            self.upstream = data["upstream_base_url"].rstrip("/")
            url = urlsplit(self.upstream)
            if (url.scheme != "https" or not url.hostname or url.username or url.password
                    or url.query or url.fragment):
                raise PoolError("Upstream must be an HTTPS API base URL without credentials")
            self.accounts = data["accounts"]
            if not isinstance(self.accounts, list) or not self.accounts:
                raise PoolError("Configure at least one account")
            ids = []
            for account in self.accounts:
                ident = account["id"]
                if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", ident):
                    raise PoolError("Account IDs must be short aliases")
                if account.get("priority", "normal") not in ("normal", "low"):
                    raise PoolError("Account priority must be normal or low")
                ids.append(ident)
            if len(set(ids)) != len(ids):
                raise PoolError("Duplicate account alias")
            self.keys = private_json(data["credentials_file"])
            if not isinstance(self.keys, dict) or any(
                    not isinstance(self.keys.get(ident), str) or not self.keys[ident]
                    or any(c in self.keys[ident] for c in "\r\n") for ident in ids):
                raise PoolError("A credential is missing or invalid")
            self.quota_command = data["quota_command"]
            if (not isinstance(self.quota_command, list) or not self.quota_command
                    or any(not isinstance(item, str) or not item for item in self.quota_command)):
                raise PoolError("quota_command must be an executable argument array")
            self.currency = data["currency"]
            if not isinstance(self.currency, str) or not re.fullmatch(r"[A-Z]{3}", self.currency):
                raise PoolError("Use one three-letter currency code")
            self.model = data["model"]
            if not isinstance(self.model, str) or not self.model or any(c in self.model for c in "\r\n"):
                raise PoolError("Configure a model ID")
            self.port = data.get("port", 8767)
            if type(self.port) is not int or not 1024 <= self.port <= 65535:
                raise PoolError("Invalid local port")
            self.state_dir = outside_checkout(data.get("state_dir", str(
                Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "codex-pool")))
            self.headers = data.get("upstream_headers", {})
            if not isinstance(self.headers, dict) or any(
                    not re.fullmatch(r"[A-Za-z0-9-]+", k)
                    or not isinstance(v, str) or any(c in v for c in "\r\n")
                    or k.lower() in {"authorization", "x-api-key", "host", "content-length",
                                     "transfer-encoding", "connection"}
                    for k, v in self.headers.items()):
                raise PoolError("Invalid extra upstream headers")
            self.cost_field = data.get("actual_cost_field")
            if self.cost_field is not None and (not isinstance(self.cost_field, str)
                    or not re.fullmatch(r"[A-Za-z0-9_.]+", self.cost_field)):
                raise PoolError("actual_cost_field must be a dotted response field")
            self.prices = data.get("prices_per_million", {})
            self.calibration_exclusive = data.get("calibration_exclusive", False)
            if type(self.calibration_exclusive) is not bool:
                raise PoolError("calibration_exclusive must be a boolean")
            self.zero_codes = data.get("zero_balance_codes", [])
            if not isinstance(self.zero_codes, list) or any(
                    not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", code)
                    for code in self.zero_codes):
                raise PoolError("Invalid zero_balance_codes")
            for rate in self.prices.values():
                for field in ("input", "cached_input", "output"):
                    money(rate[field])
        except (KeyError, TypeError, AttributeError, ValueError):
            raise PoolError("Missing or invalid private configuration field") from None

    @property
    def local_url(self):
        return "http://127.0.0.1:%d" % self.port

    def prepare_state(self):
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.state_dir.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PoolError("State directory must be owned by this user and have mode 0700")
