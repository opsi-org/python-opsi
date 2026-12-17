# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Tests for the signing identity of opsi.crypt.signing
"""

import datetime
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from opsi.crypt.signing import (
	SigningAlgorithm,
	SigningError,
	generate_signing_keypair,
	get_pending_key_file,
	get_signing_dir,
	install_signing_identity,
	load_cert_chain,
	load_pending_key,
	load_signing_identity,
	load_signing_key,
	resolve_signing_passphrase,
	save_pending_key,
	save_signing_identity,
)
from opsi.crypt.signing._identity import (
	SIGNING_CA_PASSPHRASE_ENV,
	SIGNING_CA_PASSPHRASE_FILE_ENV,
	SIGNING_CERT_FILE_NAME,
	SIGNING_CONFIG_FILE_NAME,
	SIGNING_KEY_FILE_NAME,
	SIGNING_PASSPHRASE_ENV,
	SIGNING_PASSPHRASE_FILE_ENV,
)
from opsi.crypt.signing._signer import ExternalCommandSigner, KeySigner
from opsi.crypt.signing._signing import check_signature_entry, create_signature_document
from opsi.crypt.signing._trust import TrustStore
from opsi.crypt.ssl import as_pem
from opsi.logging import LOG_WARNING
from opsi.testing.helper import log_stream
from tests.conftest import SigningPki

_SPKI = (Encoding.DER, PublicFormat.SubjectPublicKeyInfo)


def _identity_dir(tmp_path: Path, signing_pki: SigningPki, passphrase: str | None = "secret") -> Path:
	cert, key = signing_pki.issue_signer()
	return save_signing_identity(key, [cert, signing_pki.root_cert], tmp_path / "signing", passphrase=passphrase)


@pytest.fixture(autouse=True)
def _no_passphrase_environment(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.delenv(SIGNING_PASSPHRASE_ENV, raising=False)
	monkeypatch.delenv(SIGNING_PASSPHRASE_FILE_ENV, raising=False)


@pytest.mark.posix
def test_get_signing_dir_uses_xdg_config_home_or_the_home_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
	monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
	assert get_signing_dir() == tmp_path / "config" / "opsi" / "signing"

	monkeypatch.setenv("XDG_CONFIG_HOME", "relative/path")
	monkeypatch.setenv("HOME", str(tmp_path / "home"))
	assert get_signing_dir() == tmp_path / "home" / ".config" / "opsi" / "signing"

	monkeypatch.delenv("XDG_CONFIG_HOME")
	assert get_signing_dir() == tmp_path / "home" / ".config" / "opsi" / "signing"


def test_get_signing_dir_uses_appdata_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setenv("APPDATA", "C:\\Users\\test\\AppData\\Roaming")

	with patch("opsi.crypt.signing._identity.is_windows", return_value=True):
		assert get_signing_dir() == Path("C:\\Users\\test\\AppData\\Roaming") / "opsi" / "signing"


@pytest.mark.posix
@pytest.mark.parametrize("passphrase", [None, "secret"], ids=["unencrypted", "encrypted"])
def test_save_and_load_signing_identity(tmp_path: Path, signing_pki: SigningPki, passphrase: str | None) -> None:
	cert, key = signing_pki.issue_signer()

	directory = save_signing_identity(key, [cert, signing_pki.root_cert], tmp_path / "signing", passphrase=passphrase)
	identity = load_signing_identity(directory, passphrase=passphrase)

	assert directory.stat().st_mode & 0o777 == 0o700
	assert (directory / SIGNING_KEY_FILE_NAME).stat().st_mode & 0o777 == 0o600
	assert (directory / SIGNING_CERT_FILE_NAME).stat().st_mode & 0o777 == 0o600
	assert not [path for path in directory.iterdir() if path.name.endswith(".tmp")]
	assert (b"ENCRYPTED PRIVATE KEY" in (directory / SIGNING_KEY_FILE_NAME).read_bytes()) == bool(passphrase)
	assert identity.cert_chain == [cert]
	doc = create_signature_document({"schema_version": 1, "type": "test"}, identity.signer, identity.cert_chain)
	check_signature_entry(doc["signatures"][0], doc["data"])


@pytest.mark.posix
def test_load_signing_identity_ignores_root_certificate_in_the_file(tmp_path: Path, signing_pki: SigningPki) -> None:
	cert, _ = signing_pki.issue_signer()
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)
	(directory / SIGNING_CERT_FILE_NAME).write_text(as_pem(cert) + as_pem(signing_pki.root_cert), encoding="utf-8")

	identity = load_signing_identity(directory)

	assert identity.cert_chain == [cert]


@pytest.mark.posix
def test_load_signing_identity_rejects_more_than_three_certificates(tmp_path: Path, signing_pki: SigningPki) -> None:
	cert, _ = signing_pki.issue_signer()
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)
	other = [signing_pki.issue_signer(f"signer {i}")[0] for i in range(3)]
	(directory / SIGNING_CERT_FILE_NAME).write_text("".join(as_pem(c) for c in [cert, *other]), encoding="utf-8")

	with pytest.raises(SigningError, match="more than 3 certificates"):
		load_signing_identity(directory)


@pytest.mark.posix
def test_load_signing_identity_warns_about_unencrypted_key(tmp_path: Path, signing_pki: SigningPki) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)

	with log_stream(LOG_WARNING, format="%(message)s") as stream:
		load_signing_identity(directory)

	assert "is not encrypted" in stream.getvalue()


@pytest.mark.posix
def test_load_signing_identity_uses_passphrase_sources_in_order(
	tmp_path: Path, signing_pki: SigningPki, monkeypatch: pytest.MonkeyPatch
) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase="secret")
	passphrase_file = tmp_path / "passphrase"
	passphrase_file.write_text("secret\n", encoding="utf-8")
	callback = MagicMock(return_value="secret")

	# The callback is the last source
	assert isinstance(load_signing_identity(directory, passphrase=callback).signer, KeySigner)
	callback.assert_called_once()

	# A passphrase in the environment is used before the callback, the file before the variable
	callback.reset_mock()
	monkeypatch.setenv(SIGNING_PASSPHRASE_ENV, "secret")
	load_signing_identity(directory, passphrase=callback)
	monkeypatch.setenv(SIGNING_PASSPHRASE_ENV, "wrong")
	monkeypatch.setenv(SIGNING_PASSPHRASE_FILE_ENV, str(passphrase_file))
	load_signing_identity(directory, passphrase=callback)
	callback.assert_not_called()

	# A given passphrase is used before the environment
	monkeypatch.setenv(SIGNING_PASSPHRASE_FILE_ENV, str(tmp_path / "missing"))
	load_signing_identity(directory, passphrase="secret")


@pytest.mark.posix
def test_load_signing_identity_raises_without_or_with_wrong_passphrase(tmp_path: Path, signing_pki: SigningPki) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase="secret")

	with pytest.raises(SigningError, match="passphrase is required"):
		load_signing_identity(directory)
	with pytest.raises(SigningError, match="passphrase is wrong"):
		load_signing_identity(directory, passphrase="wrong")


@pytest.mark.posix
def test_load_signing_identity_raises_if_the_passphrase_file_cannot_be_read(
	tmp_path: Path, signing_pki: SigningPki, monkeypatch: pytest.MonkeyPatch
) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase="secret")
	monkeypatch.setenv(SIGNING_PASSPHRASE_FILE_ENV, str(tmp_path / "missing"))

	with pytest.raises(SigningError, match="Could not read the passphrase file"):
		load_signing_identity(directory)


@pytest.mark.posix
def test_load_signing_identity_rejects_legacy_encryption(tmp_path: Path) -> None:
	pki = SigningPki.create(algorithm=SigningAlgorithm.ECDSA_SHA384)
	directory = _identity_dir(tmp_path, pki, passphrase=None)
	key = generate_signing_keypair(SigningAlgorithm.ECDSA_SHA384)
	legacy = key.private_bytes(
		serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.BestAvailableEncryption(b"secret")
	)
	assert b"Proc-Type: 4,ENCRYPTED" in legacy
	(directory / SIGNING_KEY_FILE_NAME).write_bytes(legacy)

	with pytest.raises(SigningError, match="legacy OpenSSL method"):
		load_signing_identity(directory, passphrase="secret")


@pytest.mark.posix
def test_load_signing_identity_rejects_key_of_a_method_that_is_not_allowed(tmp_path: Path, signing_pki: SigningPki) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)
	(directory / SIGNING_KEY_FILE_NAME).write_text(as_pem(ec.generate_private_key(ec.SECP256R1())), encoding="utf-8")

	with pytest.raises(SigningError, match="not of an allowed method"):
		load_signing_identity(directory)


@pytest.mark.posix
@pytest.mark.parametrize("missing", [SIGNING_KEY_FILE_NAME, SIGNING_CERT_FILE_NAME])
def test_load_signing_identity_raises_if_a_file_is_missing(tmp_path: Path, signing_pki: SigningPki, missing: str) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)
	(directory / missing).unlink()

	with pytest.raises(SigningError, match="does not exist"):
		load_signing_identity(directory)


def test_load_signing_identity_raises_if_the_directory_does_not_exist(tmp_path: Path) -> None:
	with pytest.raises(SigningError, match="No signing identity found"):
		load_signing_identity(tmp_path / "missing")


@pytest.mark.posix
@pytest.mark.parametrize("name", [None, SIGNING_KEY_FILE_NAME, SIGNING_CONFIG_FILE_NAME])
def test_load_signing_identity_rejects_permissions_that_are_too_open(tmp_path: Path, signing_pki: SigningPki, name: str | None) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)
	(directory / SIGNING_CONFIG_FILE_NAME).write_text("", encoding="utf-8")
	(directory / SIGNING_CONFIG_FILE_NAME).chmod(0o600)
	path = directory / name if name else directory
	path.chmod(0o755 if name is None else 0o640)

	with pytest.raises(SigningError, match="accessible for group or others"):
		load_signing_identity(directory)
	with log_stream(LOG_WARNING, format="%(message)s") as stream:
		identity = load_signing_identity(directory, allow_open_permissions=True)

	assert identity.cert_chain
	assert "accessible for group or others" in stream.getvalue()


@pytest.mark.posix
def test_load_signing_identity_uses_the_external_command_of_the_configuration(tmp_path: Path, signing_pki: SigningPki) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)
	config = directory / SIGNING_CONFIG_FILE_NAME
	config.write_text(
		'[key]\nsource = "external"\n[external]\ncommand = ["/usr/bin/sign", "--key", "alias"]\nalgorithm = "ECDSA-SHA384"\ntimeout = 30\n',
		encoding="utf-8",
	)
	config.chmod(0o600)
	(directory / SIGNING_KEY_FILE_NAME).unlink()

	identity = load_signing_identity(directory)

	assert identity.signer == ExternalCommandSigner(
		command=["/usr/bin/sign", "--key", "alias"], algorithm=SigningAlgorithm.ECDSA_SHA384, timeout=30
	)
	assert identity.source == "external"


@pytest.mark.posix
def test_load_signing_identity_key_source_auto_falls_back_to_file_without_signing_toml(tmp_path: Path, signing_pki: SigningPki) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)

	identity = load_signing_identity(directory)

	assert identity.source == "file"
	assert isinstance(identity.signer, KeySigner)


@pytest.mark.posix
def test_load_signing_identity_key_source_overrides_signing_toml(tmp_path: Path, signing_pki: SigningPki) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)
	config = directory / SIGNING_CONFIG_FILE_NAME
	config.write_text('[key]\nsource = "external"\n[external]\ncommand = ["/usr/bin/sign"]\nalgorithm = "ML-DSA-87"\n', encoding="utf-8")
	config.chmod(0o600)

	identity = load_signing_identity(directory, key_source="file")

	assert identity.source == "file"
	assert isinstance(identity.signer, KeySigner)


@pytest.mark.posix
def test_load_signing_identity_key_source_external_requires_configuration(tmp_path: Path, signing_pki: SigningPki) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)

	with pytest.raises(SigningError, match="needs the section"):
		load_signing_identity(directory, key_source="external")


@pytest.mark.posix
def test_load_signing_identity_rejects_an_unknown_key_source_argument(tmp_path: Path, signing_pki: SigningPki) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)

	with pytest.raises(SigningError, match="Unknown key source 'pkcs11'"):
		load_signing_identity(directory, key_source="pkcs11")


@pytest.mark.posix
@pytest.mark.parametrize(
	("config", "message"),
	[
		('[key]\nsource = "token"\n', "Unknown key source 'token'"),
		('[key]\nsource = "external"\n', "needs the section"),
		('[key]\nsource = "external"\n[external]\ncommand = ["x"]\nalgorithm = "RSA"\n', "'algorithm'"),
		('[key]\nsource = "external"\n[external]\ncommand = ["x"]\nalgorithm = "ML-DSA-87"\ntimeout = 0\n', "'timeout'"),
		('[key]\nsource = "external"\n[external]\ncommand = ["x"]\nalgorithm = "ML-DSA-87"\nshell = true\n', "Unknown settings"),
		('[key]\nsource = "external"\n[external]\ncommand = "sign --key x"\nalgorithm = "ML-DSA-87"\n', "list of the program"),
		("not toml [", "Could not read the signing configuration"),
	],
)
def test_load_signing_identity_rejects_invalid_configuration(tmp_path: Path, signing_pki: SigningPki, config: str, message: str) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)
	(directory / SIGNING_CONFIG_FILE_NAME).write_text(config, encoding="utf-8")
	(directory / SIGNING_CONFIG_FILE_NAME).chmod(0o600)

	with pytest.raises(SigningError, match=message):
		load_signing_identity(directory)


@pytest.mark.posix
def test_save_signing_identity_does_not_overwrite_existing_files(tmp_path: Path, signing_pki: SigningPki) -> None:
	directory = _identity_dir(tmp_path, signing_pki)
	original = (directory / SIGNING_KEY_FILE_NAME).read_bytes()
	cert, key = signing_pki.issue_signer("other signer")

	with pytest.raises(SigningError, match="already exists"):
		save_signing_identity(key, [cert], directory, passphrase="other")
	assert (directory / SIGNING_KEY_FILE_NAME).read_bytes() == original

	save_signing_identity(key, [cert], directory, passphrase="other", overwrite=True)
	assert load_signing_identity(directory, passphrase="other").cert_chain == [cert]


@pytest.mark.posix
def test_save_signing_identity_rejects_directory_with_open_permissions(tmp_path: Path, signing_pki: SigningPki) -> None:
	directory = tmp_path / "open"
	directory.mkdir(mode=0o755)
	directory.chmod(0o755)
	cert, key = signing_pki.issue_signer()

	with pytest.raises(SigningError, match="accessible for group or others"):
		save_signing_identity(key, [cert], directory, passphrase="secret")

	assert not list(directory.iterdir())


def test_save_signing_identity_rejects_key_of_a_method_that_is_not_allowed(tmp_path: Path, signing_pki: SigningPki) -> None:
	cert, _ = signing_pki.issue_signer()

	with pytest.raises(SigningError, match="not of an allowed method"):
		save_signing_identity(ec.generate_private_key(ec.SECP256R1()), [cert], tmp_path / "signing")


def test_load_signing_identity_rejects_windows_acl_that_is_too_open(tmp_path: Path, signing_pki: SigningPki) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)

	with (
		patch("opsi.crypt.signing._identity.is_windows", return_value=True),
		patch("opsi.crypt.signing._identity.windows_acl_violations", return_value=["S-1-1-0"]),
		pytest.raises(SigningError, match="is accessible for: S-1-1-0"),
	):
		load_signing_identity(directory)


@pytest.mark.posix
def test_save_signing_identity_restricts_the_acl_on_windows(tmp_path: Path, signing_pki: SigningPki) -> None:
	cert, key = signing_pki.issue_signer()
	restricted = []

	with (
		patch("opsi.crypt.signing._identity.is_windows", return_value=True),
		patch("opsi.crypt.signing._identity.restrict_to_current_user_windows", side_effect=restricted.append),
		patch("opsi.system.file.operation._private.is_windows", return_value=True),
		patch("opsi.system.file.operation._private.restrict_to_current_user_windows", side_effect=restricted.append),
	):
		directory = save_signing_identity(key, [cert], tmp_path / "signing", passphrase="secret")

	assert directory in restricted
	assert len(restricted) == 3  # directory, key and certificate
	assert os.path.exists(directory / SIGNING_KEY_FILE_NAME)


def test_get_pending_key_file_is_next_to_the_signing_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
	monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
	monkeypatch.setenv("APPDATA", str(tmp_path))

	assert get_pending_key_file() == get_signing_dir().parent / "signing-key-pending.pem"
	assert get_pending_key_file().parent == get_signing_dir().parent


@pytest.mark.posix
@pytest.mark.parametrize("passphrase", [None, "secret"], ids=["unencrypted", "encrypted"])
def test_save_and_load_pending_key(tmp_path: Path, signing_pki: SigningPki, passphrase: str | None) -> None:
	key = generate_signing_keypair(signing_pki.algorithm)
	key_file = tmp_path / "config" / "pending.pem"

	assert save_pending_key(key, passphrase, key_file=key_file) == key_file
	loaded, used_passphrase = load_pending_key(passphrase, key_file=key_file)

	assert key_file.stat().st_mode & 0o777 == 0o600
	assert (b"ENCRYPTED PRIVATE KEY" in key_file.read_bytes()) == bool(passphrase)
	assert used_passphrase == passphrase
	assert loaded.private_bytes(*_RAW_KEY) == key.private_bytes(*_RAW_KEY)


_RAW_KEY = (serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


@pytest.mark.posix
def test_save_pending_key_replaces_a_file_only_with_overwrite(tmp_path: Path) -> None:
	key_file = tmp_path / "pending.pem"
	key_file.write_text("old")
	key_file.chmod(0o644)
	key = generate_signing_keypair()

	with pytest.raises(SigningError, match="already exists"):
		save_pending_key(key, key_file=key_file)
	assert key_file.read_text() == "old"

	save_pending_key(key, key_file=key_file, overwrite=True)
	assert b"PRIVATE KEY" in key_file.read_bytes()
	assert key_file.stat().st_mode & 0o777 == 0o600


def test_save_pending_key_rejects_key_of_a_method_that_is_not_allowed(tmp_path: Path) -> None:
	with pytest.raises(SigningError, match="not of an allowed method"):
		save_pending_key(ec.generate_private_key(ec.SECP256R1()), key_file=tmp_path / "pending.pem")
	assert not (tmp_path / "pending.pem").exists()


def test_load_pending_key_raises_if_there_is_none(tmp_path: Path) -> None:
	with pytest.raises(SigningError, match="No pending signing key"):
		load_pending_key(key_file=tmp_path / "pending.pem")


@pytest.mark.posix
@pytest.mark.parametrize("passphrase", [None, "secret"], ids=["unencrypted", "encrypted"])
def test_install_signing_identity(tmp_path: Path, signing_pki: SigningPki, passphrase: str | None) -> None:
	key = generate_signing_keypair(signing_pki.algorithm)
	key_file = save_pending_key(key, passphrase, key_file=tmp_path / "pending.pem")
	cert, _ = signing_pki.issue_signer(key=key)

	validity = install_signing_identity(
		[cert, signing_pki.root_cert], passphrase=lambda: passphrase or "", directory=tmp_path / "signing", key_file=key_file
	)

	assert validity.identity == "CN=test signer"
	assert not key_file.exists()
	identity = load_signing_identity(tmp_path / "signing", passphrase=passphrase)
	assert identity.cert_chain == [cert]
	doc = create_signature_document({"schema_version": 1, "type": "test"}, identity.signer, identity.cert_chain)
	check_signature_entry(doc["signatures"][0], doc["data"])
	assert (b"ENCRYPTED PRIVATE KEY" in (tmp_path / "signing" / SIGNING_KEY_FILE_NAME).read_bytes()) == bool(passphrase)


@pytest.mark.posix
def test_install_signing_identity_does_not_ask_for_a_passphrase_of_an_unencrypted_key(tmp_path: Path, signing_pki: SigningPki) -> None:
	key = generate_signing_keypair(signing_pki.algorithm)
	key_file = save_pending_key(key, key_file=tmp_path / "pending.pem")
	cert, _ = signing_pki.issue_signer(key=key)

	def fail() -> str:
		raise AssertionError("must not ask for a passphrase")

	install_signing_identity([cert], passphrase=fail, directory=tmp_path / "signing", key_file=key_file)


@pytest.mark.posix
@pytest.mark.parametrize(
	("case", "message"),
	[
		("other_key", "does not belong to the pending key"),
		("root", "root certificate"),
		("expired", "not currently valid"),
		("wrong_purpose", "not authorized"),
		("empty", "No certificate"),
	],
)
def test_install_signing_identity_refuses_and_keeps_the_pending_key(
	tmp_path: Path, signing_pki: SigningPki, case: str, message: str
) -> None:
	key = generate_signing_keypair(signing_pki.algorithm)
	key_file = save_pending_key(key, key_file=tmp_path / "pending.pem")
	now = datetime.datetime.now(datetime.UTC)
	chain = {
		"other_key": lambda: [signing_pki.issue_signer()[0]],
		"root": lambda: [signing_pki.root_cert],
		"expired": lambda: [
			signing_pki.issue_signer(key=key, validity=(now - datetime.timedelta(days=2), now - datetime.timedelta(days=1)))[0]
		],
		"wrong_purpose": lambda: [signing_pki.issue_signer(key=key, eku=x509.ObjectIdentifier("1.3.6.1.4.1.23807.1.1.99"))[0]],
		"empty": list,
	}[case]()

	with pytest.raises(SigningError, match=message):
		install_signing_identity(chain, directory=tmp_path / "signing", key_file=key_file)

	assert key_file.exists()
	assert not (tmp_path / "signing").exists()


def test_install_signing_identity_requires_a_pending_key(tmp_path: Path, signing_pki: SigningPki) -> None:
	cert, _ = signing_pki.issue_signer()

	with pytest.raises(SigningError, match="No pending signing key"):
		install_signing_identity([cert], directory=tmp_path / "signing", key_file=tmp_path / "pending.pem")


@pytest.mark.posix
def test_install_signing_identity_replaces_an_existing_identity(tmp_path: Path, signing_pki: SigningPki) -> None:
	old_cert, old_key = signing_pki.issue_signer("old signer")
	save_signing_identity(old_key, [old_cert], tmp_path / "signing")
	key = generate_signing_keypair(signing_pki.algorithm)
	key_file = save_pending_key(key, key_file=tmp_path / "pending.pem")
	cert, _ = signing_pki.issue_signer("new signer", key=key)

	install_signing_identity([cert], directory=tmp_path / "signing", key_file=key_file)

	assert load_signing_identity(tmp_path / "signing").cert_chain == [cert]


def test_load_cert_chain_ignores_roots_after_the_signer(tmp_path: Path, signing_pki: SigningPki) -> None:
	cert, _ = signing_pki.issue_signer()
	cert_file = tmp_path / "chain.pem"
	cert_file.write_text(as_pem(cert) + as_pem(signing_pki.root_cert), encoding="ascii")

	assert load_cert_chain(cert_file) == [cert]
	assert load_cert_chain(str(cert_file)) == [cert]


@pytest.mark.parametrize("content", [None, "", "not a certificate"], ids=["missing", "empty", "garbage"])
def test_load_cert_chain_raises_if_the_file_is_not_usable(tmp_path: Path, content: str | None) -> None:
	cert_file = tmp_path / "chain.pem"
	if content is not None:
		cert_file.write_text(content)

	with pytest.raises(SigningError):
		load_cert_chain(cert_file)


def test_resolve_signing_passphrase_keeps_spaces_and_removes_only_the_line_break(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	passphrase_file = tmp_path / "passphrase"
	passphrase_file.write_bytes(b" pass phrase \r\n")
	monkeypatch.setenv(SIGNING_PASSPHRASE_FILE_ENV, str(passphrase_file))

	assert resolve_signing_passphrase() == " pass phrase "


def test_resolve_signing_passphrase_uses_the_sources_in_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	assert resolve_signing_passphrase(lambda: "asked") == "asked"
	monkeypatch.setenv(SIGNING_PASSPHRASE_ENV, "environment")
	assert resolve_signing_passphrase(lambda: "asked") == "environment"
	passphrase_file = tmp_path / "passphrase"
	passphrase_file.write_text("file")
	monkeypatch.setenv(SIGNING_PASSPHRASE_FILE_ENV, str(passphrase_file))
	assert resolve_signing_passphrase(lambda: "asked") == "file"
	assert resolve_signing_passphrase("given") == "given"


def test_resolve_signing_passphrase_raises_without_a_source_or_with_an_unreadable_file(
	tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
	with pytest.raises(SigningError, match="passphrase is required"):
		resolve_signing_passphrase()
	monkeypatch.setenv(SIGNING_PASSPHRASE_FILE_ENV, str(tmp_path / "missing"))
	with pytest.raises(SigningError, match="Could not read the passphrase file"):
		resolve_signing_passphrase()


def test_resolve_signing_passphrase_uses_different_environment_variables_when_given(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setenv(SIGNING_PASSPHRASE_ENV, "signer passphrase")
	monkeypatch.setenv(SIGNING_CA_PASSPHRASE_ENV, "ca passphrase")

	assert resolve_signing_passphrase() == "signer passphrase"
	assert resolve_signing_passphrase(file_env=SIGNING_CA_PASSPHRASE_FILE_ENV, value_env=SIGNING_CA_PASSPHRASE_ENV) == "ca passphrase"


@pytest.mark.posix
def test_load_signing_key_reads_a_key_file(tmp_path: Path, signing_pki: SigningPki) -> None:
	key_file = tmp_path / "ca-key.pem"
	key_file.write_bytes(as_pem(signing_pki.root_key).encode("ascii"))
	key_file.chmod(0o600)

	loaded = load_signing_key(key_file)

	assert loaded.public_key().public_bytes(*_SPKI) == signing_pki.root_key.public_key().public_bytes(*_SPKI)


def test_load_signing_key_raises_for_a_missing_file(tmp_path: Path) -> None:
	with pytest.raises(SigningError, match="does not exist"):
		load_signing_key(tmp_path / "missing.pem")


@pytest.mark.posix
def test_load_signing_key_uses_the_ca_passphrase_environment_variables(
	tmp_path: Path, signing_pki: SigningPki, monkeypatch: pytest.MonkeyPatch
) -> None:
	key_file = tmp_path / "ca-key.pem"
	key_file.write_bytes(as_pem(signing_pki.root_key, "ca secret").encode("ascii"))
	key_file.chmod(0o600)
	monkeypatch.setenv(SIGNING_CA_PASSPHRASE_ENV, "ca secret")

	loaded = load_signing_key(key_file, file_env=SIGNING_CA_PASSPHRASE_FILE_ENV, value_env=SIGNING_CA_PASSPHRASE_ENV)

	assert loaded.public_key().public_bytes(*_SPKI) == signing_pki.root_key.public_key().public_bytes(*_SPKI)


def _pending_key_and_chain(
	tmp_path: Path, signing_pki: SigningPki, *, with_intermediate: bool, other_pki: SigningPki | None = None
) -> tuple[Path, list[x509.Certificate]]:
	key = generate_signing_keypair(signing_pki.algorithm)
	key_file = save_pending_key(key, key_file=tmp_path / "pending.pem")
	if with_intermediate:
		ca_cert, ca_key = signing_pki.issue_ca()
		cert, _ = signing_pki.issue_signer(key=key, issuer=(ca_cert, ca_key))
		return key_file, [cert, ca_cert]
	cert, _ = (other_pki or signing_pki).issue_signer(key=key)
	return key_file, [cert]


@pytest.mark.posix
def test_install_signing_identity_accepts_a_chain_that_leads_to_a_trust_anchor(tmp_path: Path, signing_pki: SigningPki) -> None:
	key_file, chain = _pending_key_and_chain(tmp_path, signing_pki, with_intermediate=True)

	install_signing_identity(chain, directory=tmp_path / "signing", key_file=key_file, trust_store=signing_pki.trust_store)

	assert not key_file.exists()
	assert load_signing_identity(tmp_path / "signing").cert_chain == chain


@pytest.mark.posix
@pytest.mark.parametrize("case", ["missing_intermediate", "unknown_root"])
def test_install_signing_identity_refuses_an_untrusted_chain_in_enforce_mode(tmp_path: Path, signing_pki: SigningPki, case: str) -> None:
	if case == "missing_intermediate":
		key_file, chain = _pending_key_and_chain(tmp_path, signing_pki, with_intermediate=False)
		chain = [signing_pki.issue_signer(key=load_pending_key(key_file=key_file)[0], issuer=signing_pki.issue_ca())[0]]
	else:
		key_file, chain = _pending_key_and_chain(
			tmp_path, signing_pki, with_intermediate=False, other_pki=SigningPki.create(algorithm=signing_pki.algorithm)
		)

	with pytest.raises(SigningError, match="chain is not trusted"):
		install_signing_identity(chain, directory=tmp_path / "signing", key_file=key_file, trust_store=signing_pki.trust_store)

	assert key_file.exists()
	assert not (tmp_path / "signing").exists()


@pytest.mark.posix
@pytest.mark.parametrize(("mode", "installed", "warned"), [("warn", True, True), ("off", True, False)])
def test_install_signing_identity_only_warns_or_skips_the_chain_check_in_other_modes(
	tmp_path: Path, signing_pki: SigningPki, mode: str, installed: bool, warned: bool
) -> None:
	key_file, chain = _pending_key_and_chain(tmp_path, signing_pki, with_intermediate=False)
	trust_store = TrustStore(mode=mode, trusted_roots=[SigningPki.create().root_cert])  # ty: ignore[invalid-argument-type]

	with log_stream(LOG_WARNING, format="%(message)s") as stream:
		install_signing_identity(chain, directory=tmp_path / "signing", key_file=key_file, trust_store=trust_store)

	assert (tmp_path / "signing").exists() == installed
	assert ("chain is not trusted" in stream.getvalue()) == warned
