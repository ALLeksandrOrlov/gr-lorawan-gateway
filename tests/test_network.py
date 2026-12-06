"""Persistent credentials for the README deployment."""

from lorawan_gateway.network.stack import initialize


def test_stack_secrets_survive_initialization_twice(tmp_path):
    path = initialize(tmp_path)
    before = path.read_bytes()
    assert initialize(tmp_path) == path
    assert before == path.read_bytes()
    assert path.stat().st_mode & 0o777 == 0o600
