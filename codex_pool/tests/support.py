import secrets
import tempfile
from pathlib import Path
from types import SimpleNamespace


def fixture():
    temp = tempfile.TemporaryDirectory()
    root = Path(temp.name)
    state = root / "state"
    accounts = [{"id": "alpha", "priority": "normal"},
                {"id": "beta", "priority": "normal"},
                {"id": "reserve", "priority": "low"}]
    config = SimpleNamespace(
        accounts=accounts, keys={a["id"]: secrets.token_urlsafe(32) for a in accounts},
        state_dir=state, upstream="https://api.example.invalid/v1", currency="USD",
        model="test-model", port=0, headers={}, cost_field="usage.charge", prices={},
        zero_codes=["balance_empty"], quota_command=[],
        prepare_state=lambda: state.mkdir(mode=0o700, parents=True, exist_ok=True))
    balances = {a["id"]: {"total": "100", "used": "10", "remaining": "90",
                "period_id": "period-one", "currency": "USD"} for a in accounts}
    return temp, config, balances
