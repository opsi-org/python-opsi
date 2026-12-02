# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

import shlex
import shutil
import threading

from opsi.logging import get_logger
from opsi.process import Process, run_script

logger = get_logger("opsi")

_pending_lock = threading.Lock()
_pending_shutdown: Process | None = None


def _schedule(option: str, wait: int) -> None:
	global _pending_shutdown

	# shutdown is located in sbin, which is not necessarily in PATH
	script = [shlex.join([shutil.which("shutdown") or "shutdown", option, "now"])]
	if wait > 0:
		script.insert(0, f"sleep {wait}")

	with _pending_lock:
		# A new request replaces the pending one
		_abort_pending()
		# Detached, so that the scheduled command survives the calling process
		_pending_shutdown = run_script(script, wait=False, detach=True, discard_output="both")


def _abort_pending() -> None:
	global _pending_shutdown

	process, _pending_shutdown = _pending_shutdown, None
	if process is not None and process.is_running(wait=0):
		process.stop()


def reboot(wait: int = 0) -> None:
	"""
	Reboot the machine after `wait` seconds.

	Requires administrative privileges.
	"""
	wait = max(0, int(wait))
	logger.notice("Rebooting in %s seconds", wait)
	_schedule("-r", wait)


def shutdown(wait: int = 0) -> None:
	"""
	Shut down the machine after `wait` seconds.

	Requires administrative privileges.
	"""
	wait = max(0, int(wait))
	logger.notice("Shutting down in %s seconds", wait)
	_schedule("-h", wait)


def abort_shutdown() -> None:
	"""
	Abort a reboot or shutdown which was scheduled by this module and has not been executed yet.
	"""
	logger.notice("Aborting system shutdown")
	with _pending_lock:
		_abort_pending()
