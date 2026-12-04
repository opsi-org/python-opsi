# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Trust store (trust.toml) of the opsi signing: trust anchors, revoked fingerprints and the verification mode.

The trust store is shared by all signed objects (packages, repository metadata).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, get_args

import tomlkit
from cryptography import x509

from opsi.crypt.ssl import cert_fingerprint_sha256

if TYPE_CHECKING:
	from cryptography.x509 import Certificate

SigningVerifyMode = Literal["off", "warn", "enforce"]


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
	"""

	mode: SigningVerifyMode = "warn"
	trusted_roots: list[Certificate] = field(default_factory=list)
	revoked_fingerprints: set[str] = field(default_factory=set)

	def is_revoked(self, cert: Certificate) -> bool:
		"""Return `True` if the fingerprint of `cert` is on the revocation list."""
		return cert_fingerprint_sha256(cert) in self.revoked_fingerprints


def load_trust_store(*toml_paths: Path) -> TrustStore:
	"""
	Load and merge one or more trust.toml files.

	Pass the uib-shipped path first, then the admin-managed local path. `mode` and `uib_anchor`
	only take effect from the LAST file that sets them (these settings apply only from the
	administrator's file). `uib_anchor = false` disables anchors from the FIRST (shipped) path
	specifically. Anchors and revoked fingerprints from every file are merged regardless of order.
	Missing files are ignored.

	Expected shape per file::

		mode = "warn"                     # "off" | "warn" | "enforce" - admin file only
		uib_anchor = true                 # false disables the shipped anchor - admin file only
		[[anchor]]
		name = "my-vendor"
		file = "my-vendor-root.pem"       # resolved relative to this trust.toml
		[revoked]
		fingerprints = ["<sha256 hex>", ...]

	Raises
	------
	SigningError
		If a file contains an invalid `mode`.
	"""
	store = TrustStore()
	uib_anchor_enabled = True
	anchor_batches: list[list[Certificate]] = []
	for toml_path in toml_paths:
		if not toml_path.exists():
			anchor_batches.append([])
			continue
		doc = tomlkit.loads(toml_path.read_text(encoding="utf-8")).unwrap()
		if "mode" in doc:
			if doc["mode"] not in get_args(SigningVerifyMode):
				raise SigningError(f"Invalid mode '{doc['mode']}' in {toml_path}")
			store.mode = doc["mode"]
		if "uib_anchor" in doc:
			uib_anchor_enabled = bool(doc["uib_anchor"])
		batch = []
		for anchor in doc.get("anchor", []):
			anchor_file = toml_path.parent / anchor["file"]
			batch.append(x509.load_pem_x509_certificate(anchor_file.read_bytes()))
		anchor_batches.append(batch)
		for fingerprint in doc.get("revoked", {}).get("fingerprints", []):
			store.revoked_fingerprints.add(fingerprint.lower())
	if anchor_batches and not uib_anchor_enabled:
		anchor_batches[0] = []
	for batch in anchor_batches:
		store.trusted_roots.extend(batch)
	return store
