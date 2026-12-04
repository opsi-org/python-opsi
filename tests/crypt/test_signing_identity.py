# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Tests for the signing identity of opsi.crypt.signing
"""

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from opsi.crypt.signing import (
	SigningAlgorithm,
	generate_signing_keypair,
	get_signing_dir,
	load_signing_identity,
	save_signing_identity,
)
from opsi.crypt.signing._identity import (
	SIGNING_CERT_FILE_NAME,
	SIGNING_CONFIG_FILE_NAME,
	SIGNING_KEY_FILE_NAME,
	SIGNING_PASSPHRASE_ENV,
	SIGNING_PASSPHRASE_FILE_ENV,
	_restrict_to_current_user_windows,
	_windows_acl_violations,
)
from opsi.crypt.signing._signer import ExternalCommandSigner, KeySigner
from opsi.crypt.signing._signing import check_signature_entry, create_signature_document
from opsi.crypt.signing._trust import SigningError
from opsi.crypt.ssl import as_pem
from opsi.logging import LOG_WARNING
from opsi.testing.helper import log_stream
from tests.conftest import SigningPki

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")


def _identity_dir(tmp_path: Path, signing_pki: SigningPki, passphrase: str | None = "secret") -> Path:
	cert, key = signing_pki.issue_signer()
	return save_signing_identity(key, [cert, signing_pki.root_cert], tmp_path / "signing", passphrase=passphrase)


@pytest.fixture(autouse=True)
def _no_passphrase_environment(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.delenv(SIGNING_PASSPHRASE_ENV, raising=False)
	monkeypatch.delenv(SIGNING_PASSPHRASE_FILE_ENV, raising=False)


@posix_only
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


@posix_only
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


@posix_only
def test_load_signing_identity_ignores_root_certificate_in_the_file(tmp_path: Path, signing_pki: SigningPki) -> None:
	cert, _ = signing_pki.issue_signer()
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)
	(directory / SIGNING_CERT_FILE_NAME).write_text(as_pem(cert) + as_pem(signing_pki.root_cert), encoding="utf-8")

	identity = load_signing_identity(directory)

	assert identity.cert_chain == [cert]


@posix_only
def test_load_signing_identity_rejects_more_than_three_certificates(tmp_path: Path, signing_pki: SigningPki) -> None:
	cert, _ = signing_pki.issue_signer()
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)
	other = [signing_pki.issue_signer(f"signer {i}")[0] for i in range(3)]
	(directory / SIGNING_CERT_FILE_NAME).write_text("".join(as_pem(c) for c in [cert, *other]), encoding="utf-8")

	with pytest.raises(SigningError, match="more than 3 certificates"):
		load_signing_identity(directory)


@posix_only
def test_load_signing_identity_warns_about_unencrypted_key(tmp_path: Path, signing_pki: SigningPki) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)

	with log_stream(LOG_WARNING, format="%(message)s") as stream:
		load_signing_identity(directory)

	assert "is not encrypted" in stream.getvalue()


@posix_only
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


@posix_only
def test_load_signing_identity_raises_without_or_with_wrong_passphrase(tmp_path: Path, signing_pki: SigningPki) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase="secret")

	with pytest.raises(SigningError, match="a passphrase is required"):
		load_signing_identity(directory)
	with pytest.raises(SigningError, match="passphrase is wrong"):
		load_signing_identity(directory, passphrase="wrong")


@posix_only
def test_load_signing_identity_raises_if_the_passphrase_file_cannot_be_read(
	tmp_path: Path, signing_pki: SigningPki, monkeypatch: pytest.MonkeyPatch
) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase="secret")
	monkeypatch.setenv(SIGNING_PASSPHRASE_FILE_ENV, str(tmp_path / "missing"))

	with pytest.raises(SigningError, match="Could not read the passphrase file"):
		load_signing_identity(directory)


@posix_only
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


@posix_only
def test_load_signing_identity_rejects_key_of_a_method_that_is_not_allowed(tmp_path: Path, signing_pki: SigningPki) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)
	(directory / SIGNING_KEY_FILE_NAME).write_text(as_pem(ec.generate_private_key(ec.SECP256R1())), encoding="utf-8")

	with pytest.raises(SigningError, match="not of an allowed method"):
		load_signing_identity(directory)


@posix_only
@pytest.mark.parametrize("missing", [SIGNING_KEY_FILE_NAME, SIGNING_CERT_FILE_NAME])
def test_load_signing_identity_raises_if_a_file_is_missing(tmp_path: Path, signing_pki: SigningPki, missing: str) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)
	(directory / missing).unlink()

	with pytest.raises(SigningError, match="does not exist"):
		load_signing_identity(directory)


def test_load_signing_identity_raises_if_the_directory_does_not_exist(tmp_path: Path) -> None:
	with pytest.raises(SigningError, match="No signing identity found"):
		load_signing_identity(tmp_path / "missing")


@posix_only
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


@posix_only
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


@posix_only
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


@posix_only
def test_save_signing_identity_does_not_overwrite_existing_files(tmp_path: Path, signing_pki: SigningPki) -> None:
	directory = _identity_dir(tmp_path, signing_pki)
	original = (directory / SIGNING_KEY_FILE_NAME).read_bytes()
	cert, key = signing_pki.issue_signer("other signer")

	with pytest.raises(SigningError, match="already exists"):
		save_signing_identity(key, [cert], directory, passphrase="other")
	assert (directory / SIGNING_KEY_FILE_NAME).read_bytes() == original

	save_signing_identity(key, [cert], directory, passphrase="other", overwrite=True)
	assert load_signing_identity(directory, passphrase="other").cert_chain == [cert]


@posix_only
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


def _fake_win32(dacl_aces: list[tuple[int, str]] | None, user_sid: str = "S-1-5-21-1-2-3-1001") -> dict[str, Any]:
	"""Fake pywin32 modules. `dacl_aces` are the ACEs of the file as pairs of the ACE type and the SID, `None` is no ACL."""
	dacl = None
	if dacl_aces is not None:
		dacl = MagicMock()
		dacl.GetAceCount.return_value = len(dacl_aces)
		dacl.GetAce.side_effect = lambda index: ((dacl_aces[index][0], 0), 0, dacl_aces[index][1])
	descriptor = MagicMock()
	descriptor.GetSecurityDescriptorDacl.return_value = dacl
	win32security = SimpleNamespace(
		DACL_SECURITY_INFORMATION=4,
		PROTECTED_DACL_SECURITY_INFORMATION=0x80000000,
		ACCESS_ALLOWED_ACE_TYPE=0,
		ACCESS_DENIED_ACE_TYPE=1,
		TOKEN_QUERY=8,
		TokenUser=1,
		ACL_REVISION=2,
		SE_FILE_OBJECT=1,
		GetFileSecurity=MagicMock(return_value=descriptor),
		OpenProcessToken=MagicMock(),
		GetTokenInformation=MagicMock(return_value=(user_sid,)),
		ConvertSidToStringSid=lambda sid: sid,
		ConvertStringSidToSid=lambda sid: sid,
		ACL=MagicMock(),
		SetNamedSecurityInfo=MagicMock(),
	)
	return {
		"win32security": win32security,
		"win32api": SimpleNamespace(GetCurrentProcess=MagicMock()),
		"ntsecuritycon": SimpleNamespace(FILE_ALL_ACCESS=0x1F01FF),
	}


@pytest.mark.parametrize(
	("aces", "expected"),
	[
		([(0, "S-1-5-21-1-2-3-1001"), (0, "S-1-5-18"), (0, "S-1-5-32-544")], []),
		([(0, "S-1-5-21-1-2-3-1001"), (0, "S-1-1-0"), (0, "S-1-5-32-545")], ["S-1-1-0", "S-1-5-32-545"]),
		([(0, "S-1-5-21-1-2-3-1001"), (1, "S-1-1-0")], []),
		(None, ["everyone (no access control list)"]),
	],
	ids=["only-allowed", "other-principals", "deny-entry-is-fine", "no-acl"],
)
def test_windows_acl_violations_lists_principals_that_are_not_allowed(aces: list[tuple[int, str]] | None, expected: list[str]) -> None:
	with patch.dict(sys.modules, _fake_win32(aces)):
		assert _windows_acl_violations(Path("C:\\signing\\signing-key.pem")) == expected


def test_load_signing_identity_rejects_windows_acl_that_is_too_open(tmp_path: Path, signing_pki: SigningPki) -> None:
	directory = _identity_dir(tmp_path, signing_pki, passphrase=None)

	with (
		patch("opsi.crypt.signing._identity.is_windows", return_value=True),
		patch("opsi.crypt.signing._identity._windows_acl_violations", return_value=["S-1-1-0"]),
		pytest.raises(SigningError, match="is accessible for: S-1-1-0"),
	):
		load_signing_identity(directory)


def test_restrict_to_current_user_windows_sets_a_protected_acl_for_the_user_and_the_system() -> None:
	modules = _fake_win32([])
	win32security = modules["win32security"]

	with patch.dict(sys.modules, modules):
		_restrict_to_current_user_windows(Path("C:\\signing"))

	dacl = win32security.ACL.return_value
	assert [call.args[2] for call in dacl.AddAccessAllowedAce.call_args_list] == ["S-1-5-21-1-2-3-1001", "S-1-5-18"]
	flags = win32security.SetNamedSecurityInfo.call_args.args[2]
	assert flags & win32security.PROTECTED_DACL_SECURITY_INFORMATION
	assert win32security.SetNamedSecurityInfo.call_args.args[5] is dacl


@posix_only
def test_save_signing_identity_restricts_the_acl_on_windows(tmp_path: Path, signing_pki: SigningPki) -> None:
	cert, key = signing_pki.issue_signer()
	restricted = []

	with (
		patch("opsi.crypt.signing._identity.is_windows", return_value=True),
		patch("opsi.crypt.signing._identity._restrict_to_current_user_windows", side_effect=restricted.append),
	):
		directory = save_signing_identity(key, [cert], tmp_path / "signing", passphrase="secret")

	assert directory in restricted
	assert len(restricted) == 3  # directory, key and certificate
	assert os.path.exists(directory / SIGNING_KEY_FILE_NAME)
