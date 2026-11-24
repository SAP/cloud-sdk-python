"""Shared fixtures for AI Core tests.

``set_aicore_config`` now installs a process-global rotating token-creator hook
on the LiteLLM SAP provider. These tests mutate real module globals, so reset
that state around every test to keep them isolated from one another.

``patch_litellm_for_credential_rotation`` sets a process-global
``litellm._sap_aicore_patched`` flag and replaces ``litellm.completion`` /
``litellm.acompletion``. Without a reset, the first test that calls it leaves
the flag set, so later tests return early and silently skip the code they are
meant to exercise.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _reset_aicore_rotation_state():
    import litellm

    from sap_cloud_sdk.aicore import _rotation

    orig_completion = litellm.completion
    orig_acompletion = litellm.acompletion
    had_flag = hasattr(litellm, "_sap_aicore_patched")
    orig_flag = getattr(litellm, "_sap_aicore_patched", None)
    if had_flag:
        delattr(litellm, "_sap_aicore_patched")

    _rotation._reset_for_testing()
    yield
    _rotation._reset_for_testing()

    litellm.completion = orig_completion
    litellm.acompletion = orig_acompletion
    if had_flag:
        setattr(litellm, "_sap_aicore_patched", orig_flag)
    elif hasattr(litellm, "_sap_aicore_patched"):
        delattr(litellm, "_sap_aicore_patched")
