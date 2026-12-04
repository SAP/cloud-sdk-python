"""Shared fixtures for Agent Gateway unit tests."""

import pytest

from sap_cloud_sdk.core.resilience.cache._registry import reset_module_backends


@pytest.fixture(autouse=True)
def _reset_agw_cache():
    """Reset the process-wide module backend around each test.

    AGW tokens and gateway URLs share one ``module=AGENTGATEWAY`` backend that
    lives for the process lifetime. Without this reset the backend leaks state
    across tests and cache-hit assertions become order-dependent.
    """
    reset_module_backends()
    yield
    reset_module_backends()
