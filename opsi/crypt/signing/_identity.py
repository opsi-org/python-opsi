# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
The signing identity of a user: certificate chain and key source in the directory `signing`.

- `signing-cert.pem`: PEM chain, the signer certificate first, then intermediate certificates
- `signing-key.pem`: private key in PEM format, PKCS#8, preferably encrypted
- `signing.toml`: optional configuration of the key source, see `load_signing_identity`

The key of a certificate request waits in `signing-key-pending.pem` next to the directory until the certificate is
installed, see `save_pending_key` and `install_signing_identity`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import tomlkit
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from opsi.crypt.signing._algorithm import SigningAlgorithm, SigningPrivateKey, get_key_algorithm
from opsi.crypt.signing._signer import SIGNING_EXTERNAL_COMMAND_TIMEOUT, ExternalCommandSigner, KeySigner, Signer
from opsi.crypt.signing._signing import EKU_OPSI_PACKAGE, SignerValidity, _check_certificate_chain, check_signer_for_signing
from opsi.crypt.signing._trust import SigningError, TrustStore
from opsi.crypt.ssl import as_pem
from opsi.logging import get_logger
from opsi.system.file.operation import write_private_file
from opsi.system.file.operation._private import restrict_to_current_user_windows, windows_acl_violations
from opsi.system.info import is_windows

if TYPE_CHECKING:
	from collections.abc import Callable

	from cryptography.x509 import Certificate

logger = get_logger("opsi.crypt.signing")

SIGNING_CERT_FILE_NAME = "signing-cert.pem"
SIGNING_KEY_FILE_NAME = "signing-key.pem"
SIGNING_PENDING_KEY_FILE_NAME = "signing-key-pending.pem"
SIGNING_CONFIG_FILE_NAME = "signing.toml"
SIGNING_PASSPHRASE_ENV = "OPSI_SIGNING_PASSPHRASE"
SIGNING_PASSPHRASE_FILE_ENV = "OPSI_SIGNING_PASSPHRASE_FILE"
SIGNING_CA_PASSPHRASE_ENV = "OPSI_SIGNING_CA_PASSPHRASE"
SIGNING_CA_PASSPHRASE_FILE_ENV = "OPSI_SIGNING_CA_PASSPHRASE_FILE"
SIGNING_MAX_CERTS_IN_FILE = 3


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
	source : str
		The key source that was actually chosen: "file" or "external".
	"""

	signer: Signer
	cert_chain: list[Certificate]
	source: str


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


def _check_permissions(path: Path, description: str, *, allow_open_permissions: bool) -> None:
	"""Check that only the user has access to `path`. Raise `SigningError` or only warn if `allow_open_permissions`."""
	if is_windows():
		violations = windows_acl_violations(path)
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


def resolve_signing_passphrase(
	passphrase: str | Callable[[], str] | None = None,
	*,
	file_env: str = SIGNING_PASSPHRASE_FILE_ENV,
	value_env: str = SIGNING_PASSPHRASE_ENV,
) -> str:
	"""
	Return the passphrase of a signing key.

	The sources are used in this order: `passphrase` if it is a string, the content of the file named in
	`file_env` (without the line break at the end), `value_env`, and `passphrase` if it is a function that
	asks for it. Use this for a new key as well, so that the passphrase is the same one that
	`load_signing_identity` finds later.

	Parameters
	----------
	file_env, value_env : str
		Names of the environment variables to check. The defaults are `OPSI_SIGNING_PASSPHRASE_FILE` and
		`OPSI_SIGNING_PASSPHRASE`. Pass different names for a different key, for example the key of an
		intermediate CA (PKG-ISS-6), so that it cannot be mixed up with the passphrase of a signer.

	Raises
	------
	SigningError
		If the passphrase file cannot be read, or there is no source for the passphrase.
	"""
	if isinstance(passphrase, str):
		return passphrase
	passphrase_file = os.environ.get(file_env)
	if passphrase_file:
		try:
			return Path(passphrase_file).read_text(encoding="utf-8").rstrip("\r\n")
		except OSError as err:
			raise SigningError(f"Could not read the passphrase file '{passphrase_file}': {err}") from err
	value = os.environ.get(value_env)
	if value:
		return value
	if callable(passphrase):
		return passphrase()
	raise SigningError(f"A passphrase is required: pass it, set {file_env} or {value_env}")


def _load_private_key(
	key_file: Path,
	passphrase: str | Callable[[], str] | None,
	*,
	allow_open_permissions: bool,
	file_env: str = SIGNING_PASSPHRASE_FILE_ENV,
	value_env: str = SIGNING_PASSPHRASE_ENV,
) -> tuple[SigningPrivateKey, str | None]:
	"""Load a key. Return it with the passphrase that decrypted it, or `None` if the key is not encrypted."""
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
		password = resolve_signing_passphrase(passphrase, file_env=file_env, value_env=value_env)
	else:
		logger.warning("The signing key '%s' is not encrypted", key_file)
	try:
		key = serialization.load_pem_private_key(data, password.encode("utf-8") if password else None)
	except (ValueError, TypeError, UnsupportedAlgorithm) as err:
		raise SigningError(f"Could not load the signing key '{key_file}': the passphrase is wrong or the key is invalid") from err
	if get_key_algorithm(key) is None:
		raise SigningError(f"The signing key '{key_file}' is not of an allowed method: {', '.join(SigningAlgorithm)}")
	return key, password  # ty: ignore[invalid-explicit-return]


def load_signing_key(
	key_file: Path | str,
	passphrase: str | Callable[[], str] | None = None,
	*,
	allow_open_permissions: bool = False,
	file_env: str = SIGNING_PASSPHRASE_FILE_ENV,
	value_env: str = SIGNING_PASSPHRASE_ENV,
) -> SigningPrivateKey:
	"""
	Load a private key file (PKCS#8 PEM) that is not part of a signing identity directory.

	Use this for the key of an intermediate CA (`--ca-key`, PKG-ISS-6), with `file_env`/`value_env` set to
	`SIGNING_CA_PASSPHRASE_FILE_ENV`/`SIGNING_CA_PASSPHRASE_ENV`, since those names differ from the ones
	of a signer's own key.

	Raises
	------
	SigningError
		If the file does not exist, is not of an allowed method, or the passphrase is wrong.
	"""
	key, _ = _load_private_key(
		Path(key_file), passphrase, allow_open_permissions=allow_open_permissions, file_env=file_env, value_env=value_env
	)
	return key


def load_cert_chain(cert_file: Path | str) -> list[Certificate]:
	"""
	Load the certificate chain of a signer from a PEM file: the signer certificate first, then intermediate certificates.

	Root certificates after the first one are ignored, trust never comes from the file.

	Raises
	------
	SigningError
		If the file does not exist, contains no certificate, is not valid, or has more than
		`SIGNING_MAX_CERTS_IN_FILE` certificates.
	"""
	cert_file = Path(cert_file)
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
	directory: Path | str | None = None,
	*,
	passphrase: str | Callable[[], str] | None = None,
	allow_open_permissions: bool = False,
	key_source: str = "auto",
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
	key_source : str, default: "auto"
		"auto" uses `[key] source` in `signing.toml` if it sets one, otherwise `signing-key.pem`. "file" or
		"external" overrides `signing.toml` and selects that source directly. There is no fallback: if the
		chosen source cannot be used, this raises instead of trying another one.

	Raises
	------
	SigningError
		If a file is missing or invalid, the permissions are too open, the passphrase is wrong, or
		`key_source` is not "auto", "file" or "external".
	"""
	if key_source not in ("auto", "file", "external"):
		raise SigningError(f"Unknown key source '{key_source}', it must be 'auto', 'file' or 'external'")
	directory = Path(directory) if directory else get_signing_dir()
	if not directory.is_dir():
		raise SigningError(f"No signing identity found, '{directory}' does not exist")
	_check_permissions(directory, "The signing directory", allow_open_permissions=allow_open_permissions)
	config_file = directory / SIGNING_CONFIG_FILE_NAME
	config = _load_config(config_file, allow_open_permissions=allow_open_permissions)
	key_config = config.get("key")
	configured_source = key_config.get("source") if isinstance(key_config, dict) else None
	source = (configured_source or "file") if key_source == "auto" else key_source
	cert_chain = load_cert_chain(directory / SIGNING_CERT_FILE_NAME)
	if source == "external":
		return SigningIdentity(signer=_external_signer(config, config_file), cert_chain=cert_chain, source=source)
	if source != "file":
		raise SigningError(f"Unknown key source '{source}' in '{config_file}', it must be 'file' or 'external'")
	key, _ = _load_private_key(directory / SIGNING_KEY_FILE_NAME, passphrase, allow_open_permissions=allow_open_permissions)
	return SigningIdentity(signer=KeySigner(key), cert_chain=cert_chain, source=source)


def _save_private_file(path: Path, content: bytes, *, overwrite: bool) -> None:
	try:
		write_private_file(path, content, overwrite=overwrite)
	except FileExistsError as err:
		raise SigningError(f"'{path}' already exists") from err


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
			restrict_to_current_user_windows(directory)
		else:
			directory.chmod(0o700)
	if not overwrite:
		for name in (SIGNING_KEY_FILE_NAME, SIGNING_CERT_FILE_NAME):
			if (directory / name).exists():
				raise SigningError(f"'{directory / name}' already exists")
	if not passphrase:
		logger.warning("The signing key is saved to '%s' without encryption", directory)
	chain = [cert_chain[0], *(cert for cert in cert_chain[1:] if cert.issuer != cert.subject)]
	_save_private_file(directory / SIGNING_KEY_FILE_NAME, as_pem(private_key, passphrase).encode("ascii"), overwrite=overwrite)
	_save_private_file(directory / SIGNING_CERT_FILE_NAME, "".join(as_pem(cert) for cert in chain).encode("ascii"), overwrite=overwrite)
	return directory


def get_pending_key_file() -> Path:
	"""
	Return the file in which the key of a certificate request waits until its certificate is installed.

	The file is next to the signing directory, not in it. The signing directory only gets its restrictive permissions
	when `save_signing_identity` creates it. Creating it earlier, with the default permissions, would make that
	function reject it later.
	"""
	return get_signing_dir().parent / SIGNING_PENDING_KEY_FILE_NAME


def save_pending_key(
	private_key: SigningPrivateKey, passphrase: str | None = None, *, overwrite: bool = False, key_file: Path | str | None = None
) -> Path:
	"""
	Save the key of a certificate request until its certificate is installed with `install_signing_identity`.

	The file is created atomically with the permissions `0600` (on Windows only for the user). The key is encrypted
	if `passphrase` is given, otherwise it is saved unencrypted.

	Parameters
	----------
	private_key : SigningPrivateKey
		The key.
	passphrase : str, optional
		The passphrase to encrypt the key with.
	overwrite : bool, default: False
		Replace an existing pending key.
	key_file : Path | str, optional
		The file. The default is `get_pending_key_file()`.

	Returns
	-------
	Path : The file.

	Raises
	------
	SigningError
		If the key is not of an allowed method, or the file exists and `overwrite` is not set.
	"""
	if get_key_algorithm(private_key) is None:
		raise SigningError(f"The key is not of an allowed method: {', '.join(SigningAlgorithm)}")
	key_file = Path(key_file) if key_file else get_pending_key_file()
	key_file.parent.mkdir(parents=True, exist_ok=True)
	_save_private_file(key_file, as_pem(private_key, passphrase).encode("ascii"), overwrite=overwrite)
	return key_file


def load_pending_key(
	passphrase: str | Callable[[], str] | None = None, *, key_file: Path | str | None = None
) -> tuple[SigningPrivateKey, str | None]:
	"""
	Load the key saved with `save_pending_key`.

	Parameters
	----------
	passphrase : str | Callable[[], str], optional
		The passphrase of an encrypted key, or a function that asks for it. It is used in this order: a string,
		the content of the file named in `OPSI_SIGNING_PASSPHRASE_FILE`, `OPSI_SIGNING_PASSPHRASE`, the function.
		It is not used if the key is not encrypted.
	key_file : Path | str, optional
		The file. The default is `get_pending_key_file()`.

	Returns
	-------
	tuple[SigningPrivateKey, str | None] : The key and the passphrase that decrypted it, `None` if it is not encrypted.

	Raises
	------
	SigningError
		If there is no pending key, the permissions are too open, or the passphrase is wrong.
	"""
	key_file = Path(key_file) if key_file else get_pending_key_file()
	if not key_file.is_file():
		raise SigningError(f"No pending signing key found at '{key_file}', create a certificate request first")
	return _load_private_key(key_file, passphrase, allow_open_permissions=False)


def install_signing_identity(
	cert_chain: list[Certificate],
	*,
	passphrase: str | Callable[[], str] | None = None,
	directory: Path | str | None = None,
	key_file: Path | str | None = None,
	required_eku: x509.ObjectIdentifier = EKU_OPSI_PACKAGE,
	trust_store: TrustStore | None = None,
) -> SignerValidity:
	"""
	Save the pending key and the issued certificate chain as the signing identity, and delete the pending key.

	The certificate has to belong to the pending key. The signer certificate has to be valid now and to be usable
	for `required_eku` (see `check_signer_for_signing`). A root certificate is refused as signer certificate.
	The key keeps its passphrase. An existing signing identity is replaced.

	If `trust_store` is given, the chain has to lead to one of its trust anchors, which means that it has to
	contain all intermediate certificates. The mode of the trust store decides what a chain that does not do so
	causes: "enforce" refuses it, "warn" logs a warning and "off" skips the check.

	Parameters
	----------
	cert_chain : list[Certificate]
		The signer certificate first, then intermediate certificates.
	passphrase : str | Callable[[], str], optional
		The passphrase of the pending key, see `load_pending_key`.
	directory : Path | str, optional
		The directory of the signing identity. The default is `get_signing_dir()`.
	key_file : Path | str, optional
		The pending key. The default is `get_pending_key_file()`.
	required_eku : ObjectIdentifier, default: EKU_OPSI_PACKAGE
		The purpose that the signer certificate has to be authorized for.
	trust_store : TrustStore, optional
		The trust anchors to check the chain against.

	Returns
	-------
	SignerValidity : The identity of the signer and the end of the validity of the chain.

	Raises
	------
	SigningError
		If the certificate cannot be installed, or there is no pending key.
	"""
	if not cert_chain:
		raise SigningError("No certificate to install")
	signer_cert = cert_chain[0]
	if signer_cert.issuer == signer_cert.subject:
		raise SigningError("The certificate is a root certificate, not a signer certificate")
	validity = check_signer_for_signing(cert_chain, required_eku)
	if (
		trust_store is not None
		and trust_store.mode != "off"
		and (reason := _check_certificate_chain(cert_chain, trust_store, required_eku))
	):
		if trust_store.mode == "enforce":
			raise SigningError(f"The certificate chain is not trusted: {reason}")
		logger.warning("The certificate chain is not trusted: %s", reason)
	key_file = Path(key_file) if key_file else get_pending_key_file()
	key, key_passphrase = load_pending_key(passphrase, key_file=key_file)
	if signer_cert.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo) != key.public_key().public_bytes(
		Encoding.DER, PublicFormat.SubjectPublicKeyInfo
	):
		raise SigningError(f"The certificate does not belong to the pending key '{key_file}'")
	save_signing_identity(key, cert_chain, directory, passphrase=key_passphrase, overwrite=True)
	key_file.unlink()
	return validity
