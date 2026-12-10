# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

import win32api  # ty: ignore[import-not-found]
import win32con  # ty: ignore[import-not-found]
import win32security  # ty: ignore[import-not-found]

from opsi.logging import get_logger

logger = get_logger("opsi")


def _enable_shutdown_privilege() -> None:
	"""Enable the SeShutdownPrivilege for the current process."""
	token = win32security.OpenProcessToken(
		win32api.GetCurrentProcess(),
		win32con.TOKEN_ADJUST_PRIVILEGES | win32con.TOKEN_QUERY,
	)
	luid = win32security.LookupPrivilegeValue(None, win32security.SE_SHUTDOWN_NAME)
	win32security.AdjustTokenPrivileges(token, False, [(luid, win32security.SE_PRIVILEGE_ENABLED)])


def reboot(wait: int = 0) -> None:
	"""
	Reboot the machine after `wait` seconds.

	Requires administrative privileges.
	"""
	wait = max(0, int(wait))
	logger.notice("Rebooting in %s seconds", wait)
	_enable_shutdown_privilege()
	win32api.InitiateSystemShutdown(None, "OPSI reboot", wait, True, True)


def shutdown(wait: int = 0) -> None:
	"""
	Shut down the machine after `wait` seconds.

	Requires administrative privileges.
	"""
	wait = max(0, int(wait))
	logger.notice("Shutting down in %s seconds", wait)
	_enable_shutdown_privilege()
	win32api.InitiateSystemShutdown(None, "OPSI shutdown", wait, True, False)


def abort_shutdown() -> None:
	"""
	Abort a pending reboot or shutdown.

	Requires administrative privileges.
	"""
	logger.notice("Aborting system shutdown")
	_enable_shutdown_privilege()
	win32api.AbortSystemShutdown(None)
