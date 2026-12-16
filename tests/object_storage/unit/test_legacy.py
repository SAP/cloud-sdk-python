"""Legacy behavior remains available with explicit deprecation signals."""

from unittest.mock import patch

import pytest

from sap_cloud_sdk.objectstore import create_client
from sap_cloud_sdk.objectstore._models import ObjectStoreBindingData


def test_legacy_creation_warns_and_existing_operation_still_works() -> None:
    config = ObjectStoreBindingData(
        access_key_id="fake-access",
        secret_access_key="fake-secret",
        bucket="bucket",
        host="example.invalid",
    )
    with patch("sap_cloud_sdk.objectstore._s3.Minio") as ctor:
        with pytest.warns(DeprecationWarning, match="sap_cloud_sdk.object_storage"):
            client = create_client("default", config=config)
        with patch(
            "sap_cloud_sdk.core.telemetry.metrics_decorator.record_request_metric"
        ) as metric:
            client.put_object_from_bytes("key", b"data", "text/plain")
    ctor.return_value.put_object.assert_called_once()
    assert metric.call_args.args[-1] is True
