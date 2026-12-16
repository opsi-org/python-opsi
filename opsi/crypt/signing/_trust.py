# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Trust store (trust.toml) of the opsi signing: trust anchors, revoked fingerprints and the verification mode.

The trust store is shared by all signed objects (packages, repository metadata).
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, get_args

import tomlkit
from cryptography import x509

from opsi.crypt.signing._algorithm import SigningAlgorithm
from opsi.crypt.ssl import cert_fingerprint_sha256

if TYPE_CHECKING:
	from cryptography.x509 import Certificate

SigningVerifyMode = Literal["off", "warn", "enforce"]

# The trust.toml that is delivered with updates and the one that is managed by the administrator
SIGNING_TRUST_SHIPPED_FILE = Path("/usr/share/opsiconfd/signing-trust/trust.toml")
SIGNING_TRUST_LOCAL_FILE = Path("/etc/opsi/signing-trust/trust.toml")


class SigningError(Exception):
	"""Raised if signing fails or the signing configuration is invalid."""


@dataclass(slots=True, kw_only=True)
class TrustStore:
	"""
	Trust anchors and revocation list used to verify signatures.

	Attributes
	----------
	mode : SigningVerifyMode
		What the caller should do with a failing verification: "off", "warn" or "enforce".
	trusted_roots : list[Certificate]
		Self-signed root certificates that are trusted.
	revoked_fingerprints : set[str]
		SHA-256 fingerprints (lower case hex) of revoked certificates.
	required_methods : list[str]
		Signature methods of which at least one entry must be valid. Empty: any method is sufficient.
	"""

	mode: SigningVerifyMode = "warn"
	trusted_roots: list[Certificate] = field(default_factory=list)
	revoked_fingerprints: set[str] = field(default_factory=set)
	required_methods: list[str] = field(default_factory=list)

	def is_revoked(self, cert: Certificate) -> bool:
		"""Return `True` if the fingerprint of `cert` is on the revocation list."""
		return cert_fingerprint_sha256(cert) in self.revoked_fingerprints


def _load_trust_file(toml_path: Path) -> dict[str, Any]:
	return tomlkit.loads(toml_path.read_text(encoding="utf-8")).unwrap()


def _load_anchors(toml_path: Path, doc: dict[str, Any]) -> list[Certificate]:
	return [x509.load_pem_x509_certificate((toml_path.parent / anchor["file"]).read_bytes()) for anchor in doc.get("anchor", [])]


def load_trust_store(shipped: Path | None = None, local: Path | None = None) -> TrustStore:
	"""
	Load and merge the trust.toml of the shipped trust store and of the administrator.

	Anchors and revoked fingerprints of both files are merged. `mode` and `uib_anchor` only take
	effect from the file of the administrator (`local`), so that an update cannot change them.
	`required_methods` only takes effect from the file of the administrator as well.
	`uib_anchor = false` drops the anchors of the shipped file. Missing files are ignored.

	Expected shape per file::

		mode = "warn"                     # "off" | "warn" | "enforce" - admin file only
		uib_anchor = true                 # false disables the shipped anchor - admin file only
		required_methods = []             # e.g. ["ML-DSA-87"] - admin file only
		[[anchor]]
		name = "my-vendor"
		file = "my-vendor-root.pem"       # resolved relative to this trust.toml
		[revoked]
		fingerprints = ["<sha256 hex>", ...]

	Parameters
	----------
	shipped : Path, optional
		The trust.toml that is delivered with updates.
	local : Path, optional
		The trust.toml that is managed by the administrator.

	Raises
	------
	SigningError
		If the file of the administrator contains an invalid `mode` or invalid `required_methods`.
	"""
	store = TrustStore()
	shipped_anchors: list[Certificate] = []
	local_anchors: list[Certificate] = []
	uib_anchor_enabled = True
	for toml_path, is_local in ((shipped, False), (local, True)):
		if toml_path is None or not toml_path.exists():
			continue
		doc = _load_trust_file(toml_path)
		if is_local:
			if "mode" in doc:
				if doc["mode"] not in get_args(SigningVerifyMode):
					raise SigningError(f"Invalid mode '{doc['mode']}' in {toml_path}")
				store.mode = doc["mode"]
			uib_anchor_enabled = bool(doc.get("uib_anchor", True))
			required_methods = doc.get("required_methods", [])
			if not isinstance(required_methods, list) or any(method not in tuple(SigningAlgorithm) for method in required_methods):
				raise SigningError(f"Invalid required_methods {required_methods!r} in {toml_path}")
			store.required_methods = list(dict.fromkeys(required_methods))
			local_anchors = _load_anchors(toml_path, doc)
		else:
			shipped_anchors = _load_anchors(toml_path, doc)
		store.revoked_fingerprints.update(
			str(fingerprint).strip().lower() for fingerprint in doc.get("revoked", {}).get("fingerprints", [])
		)
	if uib_anchor_enabled:
		store.trusted_roots.extend(shipped_anchors)
	store.trusted_roots.extend(local_anchors)
	return store


def revoke_fingerprint(local: Path, fingerprint: str) -> bool:
	"""
	Block `fingerprint` immediately in the local `trust.toml` of the administrator (PKG-TRUST-12).

	Creates `local` and its parent directory if they do not exist yet. Keeps the rest of an existing
	file (anchors, `mode`, comments) unchanged.

	Parameters
	----------
	local : Path
		The `trust.toml` managed by the administrator, for example `SIGNING_TRUST_LOCAL_FILE`.
	fingerprint : str
		The SHA-256 fingerprint of the certificate to block, as 64 hex digits.

	Returns
	-------
	bool : `True` if the fingerprint was newly added, `False` if it was already blocked.

	Raises
	------
	SigningError
		If `fingerprint` is not a valid SHA-256 fingerprint, or the file cannot be read or written.
	"""
	fingerprint = fingerprint.strip().lower()
	if len(fingerprint) != 64 or any(char not in "0123456789abcdef" for char in fingerprint):
		raise SigningError(f"'{fingerprint}' is not a valid SHA-256 fingerprint (64 hex digits)")
	if local.exists():
		try:
			doc = tomlkit.loads(local.read_text(encoding="utf-8"))
		except Exception as err:
			raise SigningError(f"Could not read '{local}': {err}") from err
	else:
		doc = tomlkit.document()
	revoked = doc.get("revoked")
	if not isinstance(revoked, dict):
		revoked = tomlkit.table()
		doc["revoked"] = revoked
	fingerprints = revoked.get("fingerprints")
	if not isinstance(fingerprints, list):
		fingerprints = tomlkit.array()
		revoked["fingerprints"] = fingerprints
	if fingerprint in {str(item).strip().lower() for item in fingerprints}:
		return False
	fingerprints.append(fingerprint)
	tmp_file = local.with_name(local.name + ".tmp")
	try:
		local.parent.mkdir(parents=True, exist_ok=True)
		tmp_file.write_text(tomlkit.dumps(doc), encoding="utf-8")
		if local.exists():
			# Keep the permissions and the owner of the existing file
			shutil.copymode(local, tmp_file)
			if hasattr(os, "chown"):
				stat = local.stat()
				try:
					os.chown(tmp_file, stat.st_uid, stat.st_gid)
				except PermissionError:
					pass
		os.replace(tmp_file, local)
	except OSError as err:
		tmp_file.unlink(missing_ok=True)
		raise SigningError(f"Could not write '{local}': {err}") from err
	return True
