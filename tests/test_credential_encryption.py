import os
import stat

import pytest
import yaml
from click.testing import CliRunner

from mobilerun.cli.credentials_commands import credentials_cli
from mobilerun.credential_manager import FileCredentialManager
from mobilerun.credential_manager.secret_box import (
    ENV_KEY,
    CredentialDecryptionError,
    decrypt_value,
    encode_key,
    encrypt_value,
    generate_key,
    is_encrypted,
    parse_key,
)


def _write_credentials(path, entries):
    path.write_text(yaml.safe_dump({"secrets": entries}), encoding="utf-8")
    os.chmod(path, 0o600)


def test_encrypt_roundtrip_and_nonce_uniqueness():
    key = generate_key()
    first = encrypt_value("123456", key)
    second = encrypt_value("123456", key)

    assert is_encrypted(first)
    assert first.startswith("enc:v1:")
    assert first != second
    assert "123456" not in first
    assert decrypt_value(first, key) == "123456"
    assert decrypt_value(second, key) == "123456"


def test_manager_reads_encrypted_and_plaintext_with_adjacent_key(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_KEY, raising=False)
    monkeypatch.delenv("MOBILERUN_CREDENTIAL_KEY_FILE", raising=False)
    creds = tmp_path / "credentials.yaml"
    _write_credentials(creds, {"PLAIN": "plain-value"})
    runner = CliRunner()
    result = runner.invoke(credentials_cli, ["encrypt", "--file", str(creds)])
    assert result.exit_code == 0, result.output

    data = yaml.safe_load(creds.read_text(encoding="utf-8"))
    assert is_encrypted(data["secrets"]["PLAIN"])
    assert "plain-value" not in creds.read_text(encoding="utf-8")
    key_file = tmp_path / "credentials.key"
    assert key_file.exists()
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(creds.stat().st_mode) == 0o600

    # Mixed file: add a plaintext secret and a disabled encrypted one.
    key = parse_key(key_file.read_text(encoding="utf-8"))
    data["secrets"]["LEGACY"] = {"value": "legacy-value", "enabled": True}
    data["secrets"]["DISABLED"] = {
        "value": encrypt_value("off", key),
        "enabled": False,
    }
    creds.write_text(yaml.safe_dump(data), encoding="utf-8")

    manager = FileCredentialManager(str(creds))
    assert manager.secrets == {"PLAIN": "plain-value", "LEGACY": "legacy-value"}


def test_missing_key_raises_clear_error(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_KEY, raising=False)
    monkeypatch.delenv("MOBILERUN_CREDENTIAL_KEY_FILE", raising=False)
    creds = tmp_path / "credentials.yaml"
    _write_credentials(creds, {"PASSWORD": encrypt_value("secret", generate_key())})

    with pytest.raises(CredentialDecryptionError, match="no key is configured"):
        FileCredentialManager(str(creds))


def test_wrong_key_raises_clear_error(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_KEY, raising=False)
    monkeypatch.delenv("MOBILERUN_CREDENTIAL_KEY_FILE", raising=False)
    creds = tmp_path / "credentials.yaml"
    _write_credentials(creds, {"PASSWORD": encrypt_value("secret", generate_key())})
    (tmp_path / "credentials.key").write_text(
        encode_key(generate_key()), encoding="utf-8"
    )

    with pytest.raises(
        CredentialDecryptionError, match="Failed to decrypt secret 'PASSWORD'"
    ):
        FileCredentialManager(str(creds))


def test_env_key_takes_priority(tmp_path, monkeypatch):
    key = generate_key()
    monkeypatch.setenv(ENV_KEY, encode_key(key))
    creds = tmp_path / "credentials.yaml"
    _write_credentials(creds, {"PASSWORD": encrypt_value("secret", key)})

    manager = FileCredentialManager(str(creds))
    assert manager.secrets == {"PASSWORD": "secret"}


def test_cli_encrypt_decrypt_roundtrip(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_KEY, raising=False)
    monkeypatch.delenv("MOBILERUN_CREDENTIAL_KEY_FILE", raising=False)
    creds = tmp_path / "credentials.yaml"
    entries = {
        "PASSWORD": {"value": "pw-8842", "enabled": True},
        "SIMPLE": "simple-9917",
        "OFF": {"value": "disabled-5521", "enabled": False},
        "EMPTY": {"value": "", "enabled": True},
    }
    _write_credentials(creds, entries)
    runner = CliRunner()

    encrypted = runner.invoke(credentials_cli, ["encrypt", "--file", str(creds)])
    assert encrypted.exit_code == 0, encrypted.output
    text = creds.read_text(encoding="utf-8")
    for plaintext in ("pw-8842", "simple-9917", "disabled-5521"):
        assert plaintext not in text
    data = yaml.safe_load(text)
    for name in ("PASSWORD", "SIMPLE", "OFF"):
        entry = data["secrets"][name]
        value = entry["value"] if isinstance(entry, dict) else entry
        assert is_encrypted(value)
    assert data["secrets"]["EMPTY"] == {"value": "", "enabled": True}

    decrypted = runner.invoke(credentials_cli, ["decrypt", "--file", str(creds)])
    assert decrypted.exit_code == 0, decrypted.output
    restored = yaml.safe_load(creds.read_text(encoding="utf-8"))["secrets"]
    assert restored == entries
