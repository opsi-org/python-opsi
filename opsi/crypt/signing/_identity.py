# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
The signing identity of a user: certificate chain and key source in the directory `signing`.

- `signing-cert.pem`: PEM chain, the signer certificate first, then intermediate certificates
- `signing-key.pem`: private key in PEM format, PKCS#8, preferably encrypted
- `signing.toml`: optional configuration of the key source, see `load_signing_identity`
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import tomlkit
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization

from opsi.crypt.signing._algorithm import SigningAlgorithm, SigningPrivateKey, get_key_algorithm
from opsi.crypt.signing._signer import SIGNING_EXTERNAL_COMMAND_TIMEOUT, ExternalCommandSigner, KeySigner, Signer
from opsi.crypt.signing._trust import SigningError
from opsi.crypt.ssl import as_pem
from opsi.logging import get_logger
from opsi.system.info import is_windows

if TYPE_CHECKING:
	from collections.abc import Callable

	from cryptography.x509 import Certificate

logger = get_logger("opsi.crypt.signing")

SIGNING_CERT_FILE_NAME = "signing-cert.pem"
SIGNING_KEY_FILE_NAME = "signing-key.pem"
SIGNING_CONFIG_FILE_NAME = "signing.toml"
SIGNING_PASSPHRASE_ENV = "OPSI_SIGNING_PASSPHRASE"
SIGNING_PASSPHRASE_FILE_ENV = "OPSI_SIGNING_PASSPHRASE_FILE"
SIGNING_MAX_CERTS_IN_FILE = 3
_WINDOWS_SYSTEM_SID = "S-1-5-18"
_WINDOWS_ADMINISTRATORS_SID = "S-1-5-32-544"


@dataclass(slots=True, frozen=True)
class SigningIdentity:
	"""
	A signer and its certificate chain.

	Attributes
	----------
	signer : Signer
		The source of the signatures.
	cert_chain : list[Certificate]
		The signer certificate first, then intermediate certificates.
	"""

	signer: Signer
	cert_chain: list[Certificate]


def get_signing_dir() -> Path:
	"""
	Return the default directory of the signing identity of the user.

	Windows: `%APPDATA%\\opsi\\signing`. Others: `$XDG_CONFIG_HOME/opsi/signing`, default `~/.config/opsi/signing`.
	"""
	if is_windows():
		appdata = os.environ.get("APPDATA")
		base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
	else:
		xdg_config_home = os.environ.get("XDG_CONFIG_HOME")
		base = Path(xdg_config_home) if xdg_config_home and Path(xdg_config_home).is_absolute() else Path.home() / ".config"
	return base / "opsi" / "signing"


def _current_user_sid(win32api: Any, win32security: Any) -> str:
	token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
	return win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])


def _windows_acl_violations(path: Path) -> list[str]:
	"""Return the principals that are not allowed to have access to `path`. Only the user, the system and the administrators are."""
	import win32api  # ty: ignore[import-not-found]
	import win32security  # ty: ignore[import-not-found]

	descriptor = win32security.GetFileSecurity(str(path), win32security.DACL_SECURITY_INFORMATION)
	dacl = descriptor.GetSecurityDescriptorDacl()
	if dacl is None:
		return ["everyone (no access control list)"]
	allowed = {_current_user_sid(win32api, win32security), _WINDOWS_SYSTEM_SID, _WINDOWS_ADMINISTRATORS_SID}
	violations = []
	for index in range(dacl.GetAceCount()):
		(ace_type, _flags), _mask, sid = dacl.GetAce(index)
		sid_string = win32security.ConvertSidToStringSid(sid)
		if ace_type == win32security.ACCESS_ALLOWED_ACE_TYPE and sid_string not in allowed:
			violations.append(sid_string)
	return violations


def _restrict_to_current_user_windows(path: Path) -> None:
	"""Remove all inherited and other permissions of `path`. Only the user and the system have access."""
	import ntsecuritycon  # ty: ignore[import-not-found]
	import win32api  # ty: ignore[import-not-found]
	import win32security  # ty: ignore[import-not-found]

	user_sid = win32security.ConvertStringSidToSid(_current_user_sid(win32api, win32security))
	system_sid = win32security.ConvertStringSidToSid(_WINDOWS_SYSTEM_SID)
	dacl = win32security.ACL()
	dacl.AddAccessAllowedAce(win32security.ACL_REVISION, ntsecuritycon.FILE_ALL_ACCESS, user_sid)
	dacl.AddAccessAllowedAce(win32security.ACL_REVISION, ntsecuritycon.FILE_ALL_ACCESS, system_sid)
	win32security.SetNamedSecurityInfo(
		str(path),
		win32security.SE_FILE_OBJECT,
		win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
		None,
		None,
		dacl,
		None,
	)


def _check_permissions(path: Path, description: str, *, allow_open_permissions: bool) -> None:
	"""Check that only the user has access to `path`. Raise `SigningError` or only warn if `allow_open_permissions`."""
	if is_windows():
		violations = _windows_acl_violations(path)
		problem = f"{description} '{path}' is accessible for: {', '.join(violations)}" if violations else ""
	else:
		stat = path.stat()
		if stat.st_uid != os.geteuid():
			problem = f"{description} '{path}' is not owned by the current user"
		elif stat.st_mode & 0o077:
			problem = f"{description} '{path}' is accessible for group or others (mode {stat.st_mode & 0o777:04o}), it must be accessible only for the user"
		else:
			problem = ""
	if not problem:
		return
	if allow_open_permissions:
		logger.warning(problem)
		return
	raise SigningError(problem)


def _load_config(config_file: Path, *, allow_open_permissions: bool) -> dict[str, Any]:
	if not config_file.exists():
		return {}
	# The configuration can contain a command that is executed
	_check_permissions(config_file, "The signing configuration", allow_open_permissions=allow_open_permissions)
	try:
		return tomlkit.loads(config_file.read_text(encoding="utf-8")).unwrap()
	except Exception as err:
		raise SigningError(f"Could not read the signing configuration '{config_file}': {err}") from err


def _external_signer(config: dict[str, Any], config_file: Path) -> ExternalCommandSigner:
	external = config.get("external")
	if not isinstance(external, dict):
		raise SigningError(f"The key source 'external' needs the section [external] in '{config_file}'")
	unknown = set(external) - {"command", "algorithm", "timeout"}
	if unknown:
		raise SigningError(f"Unknown settings in [external] of '{config_file}': {', '.join(sorted(unknown))}")
	if external.get("algorithm") not in tuple(SigningAlgorithm):
		raise SigningError(f"[external] 'algorithm' in '{config_file}' must be one of: {', '.join(SigningAlgorithm)}")
	timeout = external.get("timeout", SIGNING_EXTERNAL_COMMAND_TIMEOUT)
	if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
		raise SigningError(f"[external] 'timeout' in '{config_file}' must be a number of seconds greater than 0")
	return ExternalCommandSigner(
		command=external.get("command") or [], algorithm=SigningAlgorithm(external["algorithm"]), timeout=float(timeout)
	)


def _resolve_passphrase(passphrase: str | Callable[[], str] | None) -> str:
	"""The passphrase: the argument, the file in OPSI_SIGNING_PASSPHRASE_FILE, OPSI_SIGNING_PASSPHRASE or the callback, in this order."""
	if isinstance(passphrase, str):
		return passphrase
	passphrase_file = os.environ.get(SIGNING_PASSPHRASE_FILE_ENV)
	if passphrase_file:
		try:
			return Path(passphrase_file).read_text(encoding="utf-8").rstrip("\r\n")
		except OSError as err:
			raise SigningError(f"Could not read the passphrase file '{passphrase_file}': {err}") from err
	value = os.environ.get(SIGNING_PASSPHRASE_ENV)
	if value:
		return value
	if callable(passphrase):
		return passphrase()
	raise SigningError(
		f"The signing key is encrypted, a passphrase is required: pass it, set {SIGNING_PASSPHRASE_FILE_ENV} or {SIGNING_PASSPHRASE_ENV}"
	)


def _load_private_key(key_file: Path, passphrase: str | Callable[[], str] | None, *, allow_open_permissions: bool) -> SigningPrivateKey:
	if not key_file.is_file():
		raise SigningError(f"The signing key '{key_file}' does not exist")
	_check_permissions(key_file, "The signing key", allow_open_permissions=allow_open_permissions)
	data = key_file.read_bytes()
	if b"Proc-Type: 4,ENCRYPTED" in data:
		raise SigningError(
			f"The signing key '{key_file}' is encrypted with the legacy OpenSSL method, which is not supported. "
			"Convert it to PKCS#8, for example with 'openssl pkcs8 -topk8'"
		)
	password = None
	if b"-----BEGIN ENCRYPTED PRIVATE KEY-----" in data:
		password = _resolve_passphrase(passphrase).encode("utf-8")
	else:
		logger.warning("The signing key '%s' is not encrypted", key_file)
	try:
		key = serialization.load_pem_private_key(data, password)
	except (ValueError, TypeError, UnsupportedAlgorithm) as err:
		raise SigningError(f"Could not load the signing key '{key_file}': the passphrase is wrong or the key is invalid") from err
	if get_key_algorithm(key) is None:
		raise SigningError(f"The signing key '{key_file}' is not of an allowed method: {', '.join(SigningAlgorithm)}")
	return key  # ty: ignore[invalid-return-type]


def _load_cert_chain(cert_file: Path) -> list[Certificate]:
	if not cert_file.is_file():
		raise SigningError(f"The signer certificate '{cert_file}' does not exist")
	try:
		certs = x509.load_pem_x509_certificates(cert_file.read_bytes())
	except ValueError as err:
		raise SigningError(f"Could not read the certificates in '{cert_file}': {err}") from err
	# A root certificate in the file is ignored: trust never comes from the file
	chain = [certs[0], *(cert for cert in certs[1:] if cert.issuer != cert.subject)]
	if len(chain) > SIGNING_MAX_CERTS_IN_FILE:
		raise SigningError(f"'{cert_file}' has more than {SIGNING_MAX_CERTS_IN_FILE} certificates (signer and at most two intermediates)")
	return chain


def load_signing_identity(
	directory: Path | str | None = None, *, passphrase: str | Callable[[], str] | None = None, allow_open_permissions: bool = False
) -> SigningIdentity:
	"""
	Load the signing identity of a user from `directory`.

	The files are described in the module documentation. The directory, the key and the configuration
	must be accessible only for the user (`0700`/`0600`; on Windows only the user, the system and the
	administrators may be in the access control list). An unencrypted key is accepted with a warning.
	A root certificate in `signing-cert.pem` is ignored.

	`signing.toml` selects the key source. Without it the key is read from `signing-key.pem`::

		[key]
		source = "external"        # file (default) | external

		[external]
		command = ["/usr/local/bin/sign-with-kms", "--key", "alias/opsi"]
		algorithm = "ML-DSA-87"    # ML-DSA-87 | ECDSA-SHA384
		timeout = 120              # seconds

	Parameters
	----------
	directory : Path | str, optional
		The directory. The default is `get_signing_dir()`.
	passphrase : str | Callable[[], str], optional
		The passphrase of an encrypted key, or a function that asks for it. It is used in this order: a string,
		the content of the file named in `OPSI_SIGNING_PASSPHRASE_FILE`, `OPSI_SIGNING_PASSPHRASE`, the function.
	allow_open_permissions : bool, default: False
		Only warn instead of raising an error if the permissions are too open.

	Raises
	------
	SigningError
		If a file is missing or invalid, the permissions are too open, or the passphrase is wrong.
	"""
	directory = Path(directory) if directory else get_signing_dir()
	if not directory.is_dir():
		raise SigningError(f"No signing identity found, '{directory}' does not exist")
	_check_permissions(directory, "The signing directory", allow_open_permissions=allow_open_permissions)
	config_file = directory / SIGNING_CONFIG_FILE_NAME
	config = _load_config(config_file, allow_open_permissions=allow_open_permissions)
	key_config = config.get("key")
	source = key_config.get("source", "file") if isinstance(key_config, dict) else "file"
	cert_chain = _load_cert_chain(directory / SIGNING_CERT_FILE_NAME)
	if source == "external":
		return SigningIdentity(signer=_external_signer(config, config_file), cert_chain=cert_chain)
	if source != "file":
		raise SigningError(f"Unknown key source '{source}' in '{config_file}', it must be 'file' or 'external'")
	key = _load_private_key(directory / SIGNING_KEY_FILE_NAME, passphrase, allow_open_permissions=allow_open_permissions)
	return SigningIdentity(signer=KeySigner(key), cert_chain=cert_chain)


def _write_private_file(path: Path, content: bytes, *, overwrite: bool) -> None:
	"""Create `path` atomically, readable only for the user from the beginning."""
	temp_path = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
	descriptor = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
	try:
		with os.fdopen(descriptor, "wb") as file:
			file.write(content)
		if is_windows():
			_restrict_to_current_user_windows(temp_path)
		if overwrite:
			os.replace(temp_path, path)
		else:
			try:
				os.link(temp_path, path)
			except FileExistsError as err:
				raise SigningError(f"'{path}' already exists") from err
	finally:
		temp_path.unlink(missing_ok=True)


def save_signing_identity(
	private_key: SigningPrivateKey,
	cert_chain: list[Certificate],
	directory: Path | str | None = None,
	*,
	passphrase: str | None = None,
	overwrite: bool = False,
) -> Path:
	"""
	Save the signing identity to `directory`: the private key as PKCS#8 and the certificate chain.

	The directory is created with the permissions `0700` (on Windows only for the user), the files are
	created with `0600`. The key is encrypted if `passphrase` is given, otherwise it is saved unencrypted with a warning.
	Root certificates in `cert_chain` are not saved.

	Returns
	-------
	Path : The directory.

	Raises
	------
	SigningError
		If the key is not of an allowed method, a file exists and `overwrite` is not set, or the permissions
		of an existing directory are too open.
	"""
	if get_key_algorithm(private_key) is None:
		raise SigningError(f"The key is not of an allowed method: {', '.join(SigningAlgorithm)}")
	if not cert_chain:
		raise SigningError("No certificate to save")
	directory = Path(directory) if directory else get_signing_dir()
	if directory.exists():
		_check_permissions(directory, "The signing directory", allow_open_permissions=False)
	else:
		directory.mkdir(mode=0o700, parents=True)
		if is_windows():
			_restrict_to_current_user_windows(directory)
		else:
			directory.chmod(0o700)
	if not overwrite:
		for name in (SIGNING_KEY_FILE_NAME, SIGNING_CERT_FILE_NAME):
			if (directory / name).exists():
				raise SigningError(f"'{directory / name}' already exists")
	if not passphrase:
		logger.warning("The signing key is saved to '%s' without encryption", directory)
	chain = [cert_chain[0], *(cert for cert in cert_chain[1:] if cert.issuer != cert.subject)]
	_write_private_file(directory / SIGNING_KEY_FILE_NAME, as_pem(private_key, passphrase).encode("ascii"), overwrite=overwrite)
	_write_private_file(directory / SIGNING_CERT_FILE_NAME, "".join(as_pem(cert) for cert in chain).encode("ascii"), overwrite=overwrite)
	return directory
