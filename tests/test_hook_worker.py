from __future__ import annotations

import os

from runtime.hook_worker import _install_context


def test_install_context_skips_invalid_windows_env_keys() -> None:
    orig = dict(os.environ)
    try:
        payload = dict(orig)
        payload["=C:"] = "C:\\"
        payload["=::"] = "::\\"
        payload[""] = "empty"
        payload["BAD\x00KEY"] = "val"
        payload["BAD_VAL"] = "a\x00b"
        payload["TERSER_TEST_INSTALL_CTX"] = "ok"

        _install_context({"env": payload})

        assert os.environ.get("TERSER_TEST_INSTALL_CTX") == "ok"
        assert "=C:" not in os.environ
        assert "=::" not in os.environ
        assert "" not in os.environ
        assert "BAD_VAL" not in os.environ
    finally:
        _install_context({"env": orig})
