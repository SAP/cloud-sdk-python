"""Shared fixtures for AI Core tests.

``set_aicore_config`` now installs a process-global rotating token-creator hook
on the LiteLLM SAP provider. These tests mutate real module globals, so reset
that state around every test to keep them isolated from one another.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _reset_aicore_rotation_state():
    from sap_cloud_sdk.aicore import _rotation

    _rotation._reset_for_testing()
    yield
    _rotation._reset_for_testing()
