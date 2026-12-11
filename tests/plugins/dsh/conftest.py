# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""Test shim for environments that do not install the optional DSH SDK.

CI installs only ``requirements-test.txt``, which does not include
``deepseek-harness-sdk``. The DSH unit tests do not start a real DSH
subprocess, so a minimal module is enough to let the package import. When the
real SDK is installed it is always preferred. Set ``TRPC_DSH_TEST_STUB=1`` to
exercise the stub path locally.
"""

from __future__ import annotations

import os
import sys
import types

_STUB_ENV = "TRPC_DSH_TEST_STUB"


def _install_stub() -> None:
    module = types.ModuleType("deepseek_harness")

    class HarnessConfig:

        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class HarnessClient:

        def __init__(self, config):
            self.config = config

    class InitializeResponse:
        pass

    class Notification:

        def __init__(self, method: str, payload: dict | None = None):
            self.method = method
            self.payload = payload or {}

    module.HarnessClient = HarnessClient
    module.HarnessConfig = HarnessConfig
    module.InitializeResponse = InitializeResponse
    module.JsonObject = dict
    module.Notification = Notification
    sys.modules["deepseek_harness"] = module


if os.environ.get(_STUB_ENV) == "1":
    _install_stub()
else:
    try:
        import deepseek_harness  # noqa: F401
    except ModuleNotFoundError:
        _install_stub()
