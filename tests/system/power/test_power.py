# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from opsi.process import run_script
from opsi.system.power import abort_shutdown, reboot, shutdown

if TYPE_CHECKING:
	from collections.abc import Callable


@pytest.fixture
def fake_run_script(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
	import opsi.system.power._posix as posix_power

	run = MagicMock()
	monkeypatch.setattr(posix_power, "run_script", run)
	monkeypatch.setattr(posix_power.shutil, "which", lambda name: f"/usr/sbin/{name}")
	monkeypatch.setattr(posix_power, "_pending_shutdown", None)
	return run


@pytest.mark.posix
@pytest.mark.parametrize(
	("function", "wait", "expected"),
	[
		(reboot, 10, ["sleep 10", "/usr/sbin/shutdown -r now"]),
		(shutdown, "5", ["sleep 5", "/usr/sbin/shutdown -h now"]),
		(reboot, 0, ["/usr/sbin/shutdown -r now"]),
		(shutdown, -3, ["/usr/sbin/shutdown -h now"]),
	],
)
def test_schedule_command(fake_run_script: MagicMock, function: Callable[[int | str], None], wait: int | str, expected: list[str]) -> None:
	function(wait)
	args, kwargs = fake_run_script.call_args
	assert args[0] == expected
	assert kwargs["detach"] is True
	assert kwargs["wait"] is False


@pytest.mark.posix
def test_abort_without_pending_shutdown(fake_run_script: MagicMock) -> None:
	abort_shutdown()
	fake_run_script.assert_not_called()


@pytest.mark.posix
def test_abort_pending_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
	import opsi.system.power._posix as posix_power

	process = run_script(["sleep 60"], wait=False, detach=True, discard_output="both")
	monkeypatch.setattr(posix_power, "_pending_shutdown", process)
	abort_shutdown()
	assert not process.is_running(wait=0)
	assert posix_power._pending_shutdown is None


@pytest.mark.windows
def test_windows_power(monkeypatch: pytest.MonkeyPatch) -> None:
	import opsi.system.power._windows as windows_power

	initiate = MagicMock()
	abort = MagicMock()
	monkeypatch.setattr(windows_power, "_enable_shutdown_privilege", MagicMock())
	monkeypatch.setattr(windows_power.win32api, "InitiateSystemShutdown", initiate)
	monkeypatch.setattr(windows_power.win32api, "AbortSystemShutdown", abort)

	reboot(7)
	initiate.assert_called_with(None, "OPSI reboot", 7, True, True)
	shutdown(3)
	initiate.assert_called_with(None, "OPSI shutdown", 3, True, False)
	abort_shutdown()
	abort.assert_called_once_with(None)
