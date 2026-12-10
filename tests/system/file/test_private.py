# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Tests for write_private_file of opsi.system.file.operation
"""

import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from opsi.system.file.operation import write_private_file
from opsi.system.file.operation._private import restrict_to_current_user_windows, windows_acl_violations

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")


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
def testwindows_acl_violations_lists_principals_that_are_not_allowed(aces: list[tuple[int, str]] | None, expected: list[str]) -> None:
	with patch.dict(sys.modules, _fake_win32(aces)):
		assert windows_acl_violations(Path("C:\\signing\\signing-key.pem")) == expected


def testrestrict_to_current_user_windows_sets_a_protected_acl_for_the_user_and_the_system() -> None:
	modules = _fake_win32([])
	win32security = modules["win32security"]

	with patch.dict(sys.modules, modules):
		restrict_to_current_user_windows(Path("C:\\signing"))

	dacl = win32security.ACL.return_value
	assert [call.args[2] for call in dacl.AddAccessAllowedAce.call_args_list] == ["S-1-5-21-1-2-3-1001", "S-1-5-18"]
	flags = win32security.SetNamedSecurityInfo.call_args.args[2]
	assert flags & win32security.PROTECTED_DACL_SECURITY_INFORMATION
	assert win32security.SetNamedSecurityInfo.call_args.args[5] is dacl


@posix_only
def test_write_private_file_is_only_accessible_for_the_user(tmp_path: Path) -> None:
	path = tmp_path / "secret"

	write_private_file(path, b"content")

	assert path.read_bytes() == b"content"
	assert stat.S_IMODE(path.stat().st_mode) == 0o600
	assert os.listdir(tmp_path) == ["secret"]


def test_write_private_file_does_not_replace_existing_file_by_default(tmp_path: Path) -> None:
	path = tmp_path / "secret"
	path.write_bytes(b"original")

	with pytest.raises(FileExistsError, match="already exists"):
		write_private_file(str(path), b"new")

	assert path.read_bytes() == b"original"
	assert os.listdir(tmp_path) == ["secret"]


@posix_only
def test_write_private_file_replaces_existing_file_if_overwrite(tmp_path: Path) -> None:
	path = tmp_path / "secret"
	path.write_bytes(b"original")
	path.chmod(0o644)

	write_private_file(path, b"new", overwrite=True)

	assert path.read_bytes() == b"new"
	assert stat.S_IMODE(path.stat().st_mode) == 0o600
	assert os.listdir(tmp_path) == ["secret"]


def test_write_private_file_restricts_the_acl_on_windows(tmp_path: Path) -> None:
	restricted = []

	with (
		patch("opsi.system.file.operation._private.is_windows", return_value=True),
		patch("opsi.system.file.operation._private.restrict_to_current_user_windows", side_effect=restricted.append),
	):
		write_private_file(tmp_path / "secret", b"content")

	assert len(restricted) == 1
	assert restricted[0].parent == tmp_path
