"""Provider discovery and credential loading through the shared ConfigFactory."""

import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from sap_cloud_sdk.core.secret_resolver import ConfigFactory
from sap_cloud_sdk.object_storage import (
    AzureConfig,
    GcsConfig,
    ObjectStoreClient,
    S3Config,
    create_client,
)
from sap_cloud_sdk.object_storage.config import _ProviderConfig
from sap_cloud_sdk.object_storage.exceptions import ClientCreationError, ConfigError

from .conftest import CONFIG, make_backend

S3 = {
    "access_key_id": "fake-access",
    "secret_access_key": "fake-secret",
    "bucket": "bucket",
    "host": "example.invalid",
}
AZURE = {
    "container_name": "container",
    "container_uri": "https://example.blob.core.windows.net/container",
    "sas_token": "fake-sas",
}
GCS = {
    "base64EncodedPrivateKeyData": "fake-base64",
    "projectId": "project",
    "bucket": "bucket",
}


@pytest.fixture
def mount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for module in (
        "sap_cloud_sdk.object_storage._detect",
        "sap_cloud_sdk.core.secret_resolver._config_factory",
        "sap_cloud_sdk.core.secret_resolver.resolver",
    ):
        monkeypatch.setattr(f"{module}.resolve_base_mount", lambda *args: str(tmp_path))
    monkeypatch.delenv("SERVICE_BINDING_ROOT", raising=False)
    for key in list(os.environ):
        if key.startswith("CLOUD_SDK_CFG_OBJECTSTORE_"):
            monkeypatch.delenv(key)
    return tmp_path


def write_binding(path: Path, values: dict[str, str]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    for key, value in values.items():
        (path / key).write_text(value)


def set_env(
    monkeypatch: pytest.MonkeyPatch, values: dict[str, str], instance: str = "default"
) -> None:
    for key, value in values.items():
        monkeypatch.setenv(
            f"CLOUD_SDK_CFG_OBJECTSTORE_{instance.upper().replace('-', '_')}_{key.upper()}",
            value,
        )


def capture_factory(instance: str = "default") -> ConfigFactory[_ProviderConfig]:
    # Capture the actual factory passed by the public entry point, without loading
    # provider SDKs. Reads below exercise the shared resolver itself.
    with patch("sap_cloud_sdk.object_storage._factory.ObjectStoreClient") as facade:
        create_client(instance=instance)
    factory = facade.call_args.args[0]
    assert isinstance(factory, ConfigFactory)
    return factory


def advance_mtime(directory: Path) -> None:
    stat = directory.stat()
    os.utime(directory, (stat.st_atime, stat.st_mtime + 10))


@pytest.mark.parametrize(
    "values,expected", [(S3, S3Config), (AZURE, AzureConfig), (GCS, GcsConfig)]
)
@pytest.mark.parametrize("source", ["legacy", "flat", "env"])
def test_binding_sources_load_provider_config(
    mount: Path,
    monkeypatch: pytest.MonkeyPatch,
    values: dict[str, str],
    expected: type,
    source: str,
) -> None:
    if source == "env":
        set_env(monkeypatch, values, "my-instance")
    else:
        directory = mount / "objectstore" / "my-instance"
        if source == "flat":
            monkeypatch.setenv("SERVICE_BINDING_ROOT", str(mount))
            directory = mount / "objectstore"
        write_binding(directory, values)
    assert isinstance(capture_factory("my-instance")(), expected)


def test_flat_then_legacy_then_environment_precedence(
    mount: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SERVICE_BINDING_ROOT", str(mount))
    write_binding(mount / "objectstore", AZURE)
    write_binding(mount / "objectstore" / "default", S3)
    set_env(monkeypatch, GCS)
    assert isinstance(capture_factory()(), AzureConfig)


def test_partial_mount_can_fall_back_to_complete_env(
    mount: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_binding(mount / "objectstore" / "default", {"host": "example.invalid"})
    set_env(monkeypatch, S3)
    assert capture_factory()() == CONFIG


def test_incomplete_flat_source_can_fall_back_to_legacy_mount(
    mount: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SERVICE_BINDING_ROOT", str(mount))
    write_binding(mount / "objectstore", {"host": "example.invalid"})
    write_binding(mount / "objectstore" / "default", S3)
    assert capture_factory()() == CONFIG


def test_invalid_complete_binding_is_validated_after_loading(
    mount: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_binding(mount / "objectstore" / "default", {**S3, "secret_access_key": " "})
    set_env(monkeypatch, S3)
    with pytest.raises(ConfigError):
        capture_factory()()


def test_ambiguous_binding_is_rejected(mount: Path) -> None:
    write_binding(mount / "objectstore" / "default", S3 | GCS)
    with pytest.raises(ClientCreationError):
        create_client()


def test_shared_factory_can_switch_source_on_reload(
    mount: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = mount / "objectstore" / "default"
    write_binding(directory, S3)
    set_env(monkeypatch, {**S3, "secret_access_key": "fake-env-secret"})
    factory = capture_factory()
    initial = factory()
    assert isinstance(initial, S3Config)
    assert initial.secret_access_key == S3["secret_access_key"]
    (directory / "secret_access_key").unlink()
    refreshed = factory()
    assert isinstance(refreshed, S3Config)
    assert refreshed.secret_access_key == "fake-env-secret"


def test_failed_shared_reload_blocks_old_backend_and_recovers(mount: Path) -> None:
    directory = mount / "objectstore" / "default"
    write_binding(directory, S3)
    first, second = make_backend(), make_backend()
    client = ObjectStoreClient(capture_factory(), Mock(side_effect=[first, second]))
    (directory / "secret_access_key").unlink()
    advance_mtime(directory)
    for _ in range(2):
        with pytest.raises(ConfigError):
            client.head_object("key")
    first.head.assert_not_called()
    (directory / "secret_access_key").write_text("fake-restored-secret")
    client.head_object("key")
    second.head.assert_called_once()


def test_legacy_directory_rotation_between_construction_and_first_call_is_seen(
    mount: Path,
) -> None:
    directory = mount / "objectstore" / "default"
    write_binding(directory, S3)
    first, second = make_backend(), make_backend()
    client = ObjectStoreClient(capture_factory(), Mock(side_effect=[first, second]))
    (directory / "secret_access_key").write_text("fake-new-secret-longer")
    advance_mtime(directory)
    client.head_object("key")
    first.head.assert_not_called()
    second.head.assert_called_once()


@pytest.mark.parametrize(
    "instance",
    [
        "",
        " ",
        "../other",
        "/tmp",
        "other/../../tmp",
        "other\\path",
        "default/",
        "default\\",
        "C:binding",
        ".",
        "..",
        "bad\x00name",
        "bad\nname",
        "bad\tname",
        "x" * 256,
    ],
)
def test_invalid_instance_rejected_before_scanning(
    mount: Path, instance: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    scan = Mock()
    monkeypatch.setattr("sap_cloud_sdk.object_storage._detect._scan_dir", scan)
    with pytest.raises(ValueError):
        create_client(instance=instance)
    scan.assert_not_called()


def test_binding_directory_symlink_outside_root_is_rejected(
    mount: Path, tmp_path: Path
) -> None:
    directory = mount / "objectstore" / "default"
    directory.parent.mkdir()
    directory.symlink_to(tmp_path.parent, target_is_directory=True)
    with pytest.raises(ValueError, match="escapes trusted root"):
        create_client()


def test_environment_factory_rereads_credentials(
    mount: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_env(monkeypatch, S3)
    factory = capture_factory()
    assert factory.has_changed() is False
    set_env(monkeypatch, {**S3, "secret_access_key": "fake-rotated"})
    config = factory()
    assert isinstance(config, S3Config)
    assert config.secret_access_key == "fake-rotated"


def test_unreadable_mount_uses_shared_environment_fallback(
    mount: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_env(monkeypatch, S3)
    with patch(
        "sap_cloud_sdk.core.secret_resolver.resolver._load_from_mount",
        side_effect=PermissionError("denied"),
    ):
        assert capture_factory()() == CONFIG
