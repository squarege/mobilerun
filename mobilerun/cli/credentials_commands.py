"""CLI commands for encrypting credential files at rest."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any, Optional

import click
import yaml

from mobilerun.config_manager.path_resolver import PathResolver
from mobilerun.credential_manager.secret_box import (
    ENV_KEY,
    ENV_KEY_FILE,
    CredentialDecryptionError,
    decrypt_value,
    encrypt_value,
    ensure_key_file,
    is_encrypted,
    load_master_key,
    parse_key,
    resolve_key_path,
)


def _resolve_credentials_path(file_path: Optional[str]) -> Path:
    target = file_path or "config/credentials.yaml"
    try:
        return PathResolver.resolve(target, must_exist=True)
    except FileNotFoundError as exc:
        raise click.ClickException(str(exc)) from exc


def _load_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise click.ClickException(f"Cannot read {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("secrets"), dict):
        raise click.ClickException(f"No 'secrets' mapping found in {path}")
    return data


def _write_yaml_mode600(path: Path, data: dict[str, Any]) -> None:
    text = yaml.safe_dump(
        data,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    )
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _key_for_write(credentials_path: Path, key_file: Optional[str]) -> tuple[bytes, Optional[Path]]:
    if key_file:
        path = Path(key_file).expanduser()
        return ensure_key_file(path), path
    if os.environ.get(ENV_KEY):
        return parse_key(os.environ[ENV_KEY]), None
    if os.environ.get(ENV_KEY_FILE):
        path = Path(os.environ[ENV_KEY_FILE]).expanduser()
        return ensure_key_file(path), path
    path = resolve_key_path(credentials_path=credentials_path)
    return ensure_key_file(path), path


def _key_for_read(credentials_path: Path, key_file: Optional[str]) -> bytes:
    key = load_master_key(credentials_path=credentials_path, key_file=key_file)
    if key is None:
        path = resolve_key_path(credentials_path=credentials_path)
        raise click.ClickException(
            f"No credential key found (looked for {path}). "
            f"Set {ENV_KEY} or {ENV_KEY_FILE}, or pass --key-file."
        )
    return key


def _iter_secret_values(secrets: dict[str, Any]):
    for secret_id, entry in secrets.items():
        if isinstance(entry, str):
            yield secret_id, entry, None, None
        elif isinstance(entry, dict) and isinstance(entry.get("value"), str):
            yield secret_id, entry["value"], entry, "value"


def _set_secret_value(secrets: dict[str, Any], secret_id: str, entry, field, value):
    if field is None:
        secrets[secret_id] = value
    else:
        entry[field] = value


@click.group("credentials")
def credentials_cli():
    """Manage encrypted credential files."""


@credentials_cli.command("encrypt")
@click.option(
    "--file",
    "file_path",
    default=None,
    help="Credentials YAML file (default: config/credentials.yaml).",
)
@click.option(
    "--key-file",
    default=None,
    help="Master key file (default: credentials.key next to the credentials file).",
)
def encrypt_command(file_path: Optional[str], key_file: Optional[str]):
    """Encrypt plaintext values in place (existing enc:v1: values are kept).

    Rewrites the YAML file, so comments are not preserved. Make sure no
    plaintext backup copies remain elsewhere, and protect the key file
    (it is created with mode 600).
    """
    path = _resolve_credentials_path(file_path)
    data = _load_yaml(path)
    key, written_key_path = _key_for_write(path, key_file)
    secrets = data["secrets"]

    encrypted = 0
    already = 0
    skipped = 0
    for secret_id, value, entry, field in _iter_secret_values(secrets):
        if not value:
            skipped += 1
            continue
        if is_encrypted(value):
            try:
                decrypt_value(value, key)
            except CredentialDecryptionError as exc:
                raise click.ClickException(
                    f"Secret '{secret_id}' is already encrypted with a different key: {exc}"
                ) from exc
            already += 1
            continue
        _set_secret_value(
            secrets, secret_id, entry, field, encrypt_value(value, key)
        )
        encrypted += 1

    if encrypted:
        _write_yaml_mode600(path, data)
    if encrypted:
        message = f"Encrypted {encrypted} secret value(s) in {path}"
    else:
        message = f"No plaintext secret values to encrypt in {path}"
    click.echo(message)
    if already:
        click.echo(f"Kept {already} already-encrypted secret value(s)")
    if skipped:
        click.echo(f"Skipped {skipped} empty secret value(s)")
    if written_key_path is not None:
        click.echo(f"Master key file: {written_key_path} (mode 600)")
    else:
        click.echo(f"Using master key from {ENV_KEY}")


@credentials_cli.command("decrypt")
@click.option(
    "--file",
    "file_path",
    default=None,
    help="Credentials YAML file (default: config/credentials.yaml).",
)
@click.option(
    "--key-file",
    default=None,
    help="Master key file (default: credentials.key next to the credentials file).",
)
def decrypt_command(file_path: Optional[str], key_file: Optional[str]):
    """Decrypt enc:v1: values back to plaintext (e.g. before key rotation)."""
    path = _resolve_credentials_path(file_path)
    data = _load_yaml(path)
    key = _key_for_read(path, key_file)
    secrets = data["secrets"]

    decrypted = 0
    for secret_id, value, entry, field in _iter_secret_values(secrets):
        if not value or not is_encrypted(value):
            continue
        try:
            plaintext = decrypt_value(value, key)
        except CredentialDecryptionError as exc:
            raise click.ClickException(
                f"Failed to decrypt secret '{secret_id}': {exc}"
            ) from exc
        _set_secret_value(secrets, secret_id, entry, field, plaintext)
        decrypted += 1

    if decrypted:
        _write_yaml_mode600(path, data)
        click.echo(f"Decrypted {decrypted} secret value(s) in {path}")
    else:
        click.echo(f"No encrypted secret values found in {path}")
