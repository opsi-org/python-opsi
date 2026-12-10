# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Any

from opsi.system.info import is_windows

WINDOWS_SYSTEM_SID = "S-1-5-18"
WINDOWS_ADMINISTRATORS_SID = "S-1-5-32-544"


def _current_user_sid(win32api: Any, win32security: Any) -> str:
	token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
	return win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])


def windows_acl_violations(path: Path) -> list[str]:
	"""Return the principals that are not allowed to have access to `path`. Only the user, the system and the administrators are."""
	import win32api  # ty: ignore[import-not-found]
	import win32security  # ty: ignore[import-not-found]

	descriptor = win32security.GetFileSecurity(str(path), win32security.DACL_SECURITY_INFORMATION)
	dacl = descriptor.GetSecurityDescriptorDacl()
	if dacl is None:
		return ["everyone (no access control list)"]
	allowed = {_current_user_sid(win32api, win32security), WINDOWS_SYSTEM_SID, WINDOWS_ADMINISTRATORS_SID}
	violations = []
	for index in range(dacl.GetAceCount()):
		(ace_type, _flags), _mask, sid = dacl.GetAce(index)
		sid_string = win32security.ConvertSidToStringSid(sid)
		if ace_type == win32security.ACCESS_ALLOWED_ACE_TYPE and sid_string not in allowed:
			violations.append(sid_string)
	return violations


def restrict_to_current_user_windows(path: Path) -> None:
	"""Remove all inherited and other permissions of `path`. Only the user and the system have access."""
	import ntsecuritycon  # ty: ignore[import-not-found]
	import win32api  # ty: ignore[import-not-found]
	import win32security  # ty: ignore[import-not-found]

	user_sid = win32security.ConvertStringSidToSid(_current_user_sid(win32api, win32security))
	system_sid = win32security.ConvertStringSidToSid(WINDOWS_SYSTEM_SID)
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


def write_private_file(path: Path | str, content: bytes, *, overwrite: bool = False) -> None:
	"""
	Create a file atomically that is accessible only for the current user from the beginning.

	The content is written to a temporary file in the same directory, which is then moved to `path`.
	On POSIX the file has the mode `0600`, on Windows only the user and the system have access.

	Parameters
	----------
	path : Path | str
		The path of the file. The directory must exist.
	content : bytes
		The content of the file.
	overwrite : bool
		Replace an existing file. If not set, an existing file is not touched.

	Raises
	------
	FileExistsError
		If `path` exists and `overwrite` is not set.
	"""
	path = Path(path)
	temp_path = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
	descriptor = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
	try:
		with os.fdopen(descriptor, "wb") as file:
			file.write(content)
		if is_windows():
			restrict_to_current_user_windows(temp_path)
		if overwrite:
			os.replace(temp_path, path)
		else:
			try:
				os.link(temp_path, path)
			except FileExistsError as err:
				raise FileExistsError(f"'{path}' already exists") from err
	finally:
		temp_path.unlink(missing_ok=True)
