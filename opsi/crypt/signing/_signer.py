# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Signers: the sources of signatures. The private key is a file key or stays in an external program.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from opsi.crypt.signing._algorithm import SigningAlgorithm, SigningPrivateKey, get_key_algorithm, sign_data
from opsi.crypt.signing._trust import SigningError
from opsi.process import ProcessError, run_command

if TYPE_CHECKING:
	from collections.abc import Sequence

SIGNING_EXTERNAL_COMMAND_TIMEOUT = 120.0


@runtime_checkable
class Signer(Protocol):
	"""Something that signs data with one of the allowed methods."""

	@property
	def algorithm(self) -> SigningAlgorithm:
		"""The method of the signatures."""
		...

	def sign(self, data: bytes) -> bytes:
		"""Sign `data`. The format of the signature follows from the method, see `sign_data`."""
		...


@dataclass(slots=True, frozen=True)
class KeySigner:
	"""Signs with a private key that is in memory."""

	private_key: SigningPrivateKey

	def __post_init__(self) -> None:
		self.algorithm  # noqa: B018 - raises for a key that is not allowed

	@property
	def algorithm(self) -> SigningAlgorithm:
		algorithm = get_key_algorithm(self.private_key)
		if algorithm is None:
			raise TypeError(
				f"Only the methods {', '.join(SigningAlgorithm)} are allowed for signing, got {type(self.private_key).__name__}"
			)
		return algorithm

	def sign(self, data: bytes) -> bytes:
		return sign_data(self.private_key, data)


@dataclass(slots=True, frozen=True)
class ExternalCommandSigner:
	"""
	Signs with an external program, so that the private key is never visible to the caller.

	The program is started without a shell. It gets the data on its standard input and writes the
	signature to its standard output. For `ECDSA-SHA384` it hashes the data with SHA-384 and writes the
	DER encoded signature, like `openssl dgst -sha384 -sign`. For `ML-DSA-87` it signs the data itself
	with an empty context.
	"""

	command: Sequence[str]
	algorithm: SigningAlgorithm
	timeout: float = SIGNING_EXTERNAL_COMMAND_TIMEOUT

	def __post_init__(self) -> None:
		if not self.command or isinstance(self.command, str) or not all(isinstance(part, str) and part for part in self.command):
			raise SigningError("The external signing command must be a list of the program and its arguments")

	def sign(self, data: bytes) -> bytes:
		try:
			process = run_command(list(self.command), stdin=data, timeout=self.timeout, capture_output="both")
		except ProcessError as err:
			raise SigningError(f"The external signing command failed: {err}") from err
		signature = process.get_stdout_bytes()
		if not signature:
			raise SigningError("The external signing command returned no signature")
		return signature


def as_signer(key_or_signer: SigningPrivateKey | Signer) -> Signer:
	"""Return a signer for a private key, or the signer itself."""
	if isinstance(key_or_signer, Signer):
		return key_or_signer
	return KeySigner(key_or_signer)
