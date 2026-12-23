# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

import ctypes
import os
import shutil
import sys
import time
from collections.abc import Mapping
from contextlib import nullcontext
from enum import IntFlag
from getpass import getuser
from io import BufferedReader, RawIOBase
from pathlib import Path
from subprocess import list2cmdline
from types import ModuleType, SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import Mock, patch

import psutil
import pytest

from opsi.logging import LOG_DEBUG, LOG_NOTICE
from opsi.process import (
	DecodingErrors,
	InterpreterType,
	PowerShellMode,
	Process,
	ProcessError,
	_process,
	disable_file_system_redirection,
	run_command,
	run_script,
	run_script_file,
)
from opsi.process._process import (
	_filter_clixml,
	_get_interpreter_command,
	_powershell_file_command,
	_quote_powershell_argument,
	_read_segment,
	get_process_io_encoding,
	merge_environment_case_insensitive,
)
from opsi.system.info import is_windows
from opsi.system.session import DisplaySession, LinuxDisplaySessionType, WindowsDisplaySessionState, get_display_sessions
from opsi.testing.helper import environment
from tests.file.conftest import PATH_TYPES


@pytest.mark.parametrize(
	"interpreter, script_file, arguments, hide_window, expected_command",
	[
		(InterpreterType.CMD, Path("script_file.bat"), ["arg1", "arg2"], False, ["script_file.bat", "arg1", "arg2"]),
		(InterpreterType.CMD, "script_file.cmd", [], True, ["script_file.cmd"]),
		(InterpreterType.CMD, "-", None, False, ["cmd.exe", "/q", "/d", "/k", "@echo off"]),
		(
			InterpreterType.POWERSHELL,
			Path("script_file.ps1"),
			["arg1", "arg2"],
			False,
			[
				"powershell.exe",
				"-NoLogo",
				"-NonInteractive",
				"-NoProfile",
				"-ExecutionPolicy",
				"Bypass",
				"-Command",
				_powershell_file_command("script_file.ps1", ["arg1", "arg2"]),
			],
		),
		(
			InterpreterType.POWERSHELL,
			"-",
			None,
			True,
			[
				"powershell.exe",
				"-NoLogo",
				"-NonInteractive",
				"-NoProfile",
				"-WindowStyle",
				"Hidden",
				"-ExecutionPolicy",
				"Bypass",
				"-File",
				"-",
			],
		),
	]
	if is_windows()
	else [
		(InterpreterType.BASH, Path("script_file"), ["arg1", "arg2"], False, ["bash", "script_file", "arg1", "arg2"]),
		(InterpreterType.BASH, "-", None, False, ["bash", "-s", "--"]),
		(InterpreterType.BASH, "-", ["arg 1", "arg 2"], False, ["bash", "-s", "--", "arg 1", "arg 2"]),
	],
)
@pytest.mark.parametrize("path_type", PATH_TYPES)
def test_get_interpreter_command(
	interpreter: InterpreterType,
	script_file: Path | str,
	arguments: list[str] | None,
	hide_window: bool,
	expected_command: list[str],
	path_type,
) -> None:
	command = _get_interpreter_command(
		interpreter=interpreter, script_file=path_type(str(script_file)), arguments=arguments, hide_window=hide_window
	)
	command[0] = os.path.basename(command[0])
	assert command == expected_command

	if is_windows():
		with pytest.raises(ValueError, match="cmd.exe interpreter requires script file with .cmd or .bat extension"):
			_get_interpreter_command(interpreter=InterpreterType.CMD, script_file=path_type("script"))


@pytest.mark.parametrize("path_type", PATH_TYPES)
def test_get_interpreter_command_error(path_type) -> None:
	with pytest.raises(FileNotFoundError, match="Interpreter not found: unknown"):
		_get_interpreter_command(interpreter="unknown", script_file=path_type("-"))  # ty: ignore[invalid-argument-type]

	with pytest.raises(ProcessError, match=("WinError 2" if is_windows() else "No such file")) as exc_info:
		with Process(script="x", interpreter="unknown"):
			pass
	exc = exc_info.value
	assert isinstance(exc, ProcessError)
	assert isinstance(exc.cause, FileNotFoundError)
	assert exc.command_not_found


@pytest.mark.windows
def test_get_interpreter_command_powershell_hide_window_false() -> None:
	command = _get_interpreter_command(interpreter=InterpreterType.POWERSHELL, script_file="script_file.ps1", hide_window=False)
	command[0] = os.path.basename(command[0])

	assert command == [
		"powershell.exe",
		"-NoLogo",
		"-NonInteractive",
		"-NoProfile",
		"-ExecutionPolicy",
		"Bypass",
		"-Command",
		_powershell_file_command("script_file.ps1", None),
	]


def test_quote_powershell_argument() -> None:
	assert _quote_powershell_argument("arg") == "'arg'"
	assert _quote_powershell_argument("") == "''"
	# Embedded single quotes are escaped by doubling, everything else stays literal (no interpolation)
	assert _quote_powershell_argument("it's $a `b") == "'it''s $a `b'"


def test_powershell_file_command() -> None:
	command = _powershell_file_command("C:\\temp\\script.ps1", None)
	assert command.startswith("function Disable-ExecutionPolicy {")
	assert "_authorizationManager" in command
	assert command.endswith("& 'C:\\temp\\script.ps1'; exit $LASTEXITCODE")

	command = _powershell_file_command("script.ps1", ["arg1", "it's arg2"])
	assert command.endswith("& 'script.ps1' 'arg1' 'it''s arg2'; exit $LASTEXITCODE")


def _patch_process_os_name(monkeypatch: pytest.MonkeyPatch, os_name: str) -> None:
	"""
	Patch ``os.name`` as seen by ``opsi.process._process`` without touching the global ``os`` module.

	Patching the global ``os.name`` breaks ``pathlib`` (and thereby pytest's failure reporting)
	because ``pathlib.Path`` would try to instantiate ``WindowsPath`` on a POSIX system.
	"""

	class OsProxy:
		name = os_name

		def __getattr__(self, attr: str) -> Any:
			return getattr(os, attr)

	monkeypatch.setattr("opsi.process._process.os", OsProxy())


@pytest.mark.parametrize("hide_window", [True, False])
def test_process_hide_window_sets_windows_startupinfo(hide_window: bool, monkeypatch: pytest.MonkeyPatch) -> None:
	class FakeStartupInfo:
		dwFlags = 0
		wShowWindow = 0

	startupinfos: list[FakeStartupInfo | None] = []

	class FakePopen:
		pid = 42
		stdin = None
		stdout = None
		stderr = None

		def __init__(
			self,
			_command: list[str],
			*,
			startupinfo: FakeStartupInfo | None,
			**_kwargs: object,
		) -> None:
			startupinfos.append(startupinfo)

		def poll(self) -> int:
			return 0

	startf_useshowwindow = 1
	sw_hide = 0
	fake_subprocess_module = ModuleType("subprocess")
	cast(Any, fake_subprocess_module).STARTF_USESHOWWINDOW = startf_useshowwindow
	cast(Any, fake_subprocess_module).SW_HIDE = sw_hide
	cast(Any, fake_subprocess_module).STARTUPINFO = FakeStartupInfo
	cast(Any, fake_subprocess_module).check_output = lambda _command, shell=False: b"Active code page: 65001\r\n"

	def fake_get_subprocess_environment(env: Mapping[str, str] | None = None) -> dict[str, str]:
		return dict(env) if env else {}

	_patch_process_os_name(monkeypatch, "nt")
	monkeypatch.setitem(sys.modules, "subprocess", fake_subprocess_module)
	monkeypatch.setattr("opsi.process._process.subprocess", fake_subprocess_module)
	monkeypatch.setattr("opsi.process._process.Popen", FakePopen)
	monkeypatch.setattr("opsi.process._process.get_subprocess_environment", fake_get_subprocess_environment)
	monkeypatch.setattr("opsi.process._process.disable_file_system_redirection", nullcontext)

	proc = run_command(["cmd.exe", "/c", "exit", "0"], capture_output="none", hide_window=hide_window)

	assert proc.exit_code == 0
	assert len(startupinfos) == 1
	startupinfo = startupinfos[0]
	if hide_window:
		assert startupinfo is not None
		assert startupinfo.dwFlags == startf_useshowwindow
		assert startupinfo.wShowWindow == sw_hide
	else:
		assert startupinfo is None


@pytest.mark.parametrize(
	("os_name", "detach", "expected_creationflags", "expected_start_new_session"),
	[
		("posix", True, 0, True),
		("posix", False, 0, False),
		("nt", True, 3, False),
		("nt", False, 0, False),
	],
)
def test_process_detach_sets_popen_flags(
	os_name: str,
	detach: bool,
	expected_creationflags: int,
	expected_start_new_session: bool,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	creationflags_seen: list[int] = []
	start_new_sessions: list[bool] = []

	class FakePopen:
		pid = 42
		stdin = None
		stdout = None
		stderr = None

		def __init__(
			self,
			_command: list[str],
			*,
			creationflags: int,
			start_new_session: bool,
			**_kwargs: object,
		) -> None:
			creationflags_seen.append(creationflags)
			start_new_sessions.append(start_new_session)

		def poll(self) -> int:
			return 0

	def fake_get_subprocess_environment(env: Mapping[str, str] | None = None) -> dict[str, str]:
		return dict(env) if env else {}

	_patch_process_os_name(monkeypatch, os_name)
	monkeypatch.setattr("opsi.process._process.Popen", FakePopen)
	monkeypatch.setattr("opsi.process._process.get_subprocess_environment", fake_get_subprocess_environment)
	if os_name == "nt":
		fake_subprocess_module = ModuleType("subprocess")
		cast(Any, fake_subprocess_module).DETACHED_PROCESS = 1
		cast(Any, fake_subprocess_module).CREATE_NEW_PROCESS_GROUP = 2
		monkeypatch.setitem(sys.modules, "subprocess", fake_subprocess_module)
		# opsi.process._windows cannot be imported on non-Windows platforms
		fake_windows_module = ModuleType("opsi.process._windows")
		cast(Any, fake_windows_module).ProcessCreationFlags = IntFlag(
			"ProcessCreationFlags", {"DETACHED_PROCESS": 1, "CREATE_NEW_PROCESS_GROUP": 2}
		)
		monkeypatch.setitem(sys.modules, "opsi.process._windows", fake_windows_module)
		monkeypatch.setattr("opsi.process._process.disable_file_system_redirection", nullcontext)

	proc = run_command(["cmd", "/c", "exit", "0"], capture_output="none", hide_window=False, detach=detach)

	assert proc.exit_code == 0
	assert creationflags_seen == [expected_creationflags]
	assert start_new_sessions == [expected_start_new_session]


@pytest.mark.parametrize("interpreter", ["cmd", "powershell", None] if is_windows() else ["bash", None])
def test_get_process_io_encoding(interpreter: InterpreterType | None) -> None:
	get_process_io_encoding.cache_clear()
	encoding = get_process_io_encoding(interpreter)
	if is_windows():
		if interpreter == "powershell":
			assert encoding.lower() == "utf-8" or encoding.lower().startswith("cp")
		else:
			assert encoding.lower().startswith("cp")
	else:
		assert encoding.lower() == "utf-8"

	with (
		patch("opsi.process._process.locale.getpreferredencoding", side_effect=Exception("Failed")),
		patch("opsi.process._process.subprocess.check_output", side_effect=Exception("Failed")),
	):
		get_process_io_encoding.cache_clear()
		encoding = get_process_io_encoding(interpreter)
		assert encoding.lower() == "utf-8"


@pytest.mark.parametrize("size_limit", [1000, 120])
@pytest.mark.parametrize("capture_output", ["stdout", "stderr", "both", "combined", "none"])
@pytest.mark.parametrize("truncate", [True, False])
def test_process_read(size_limit: int, capture_output: Literal["stdout", "stderr", "both", "combined", "none"], truncate: bool) -> None:
	stdout_data = b""
	stderr_data = b""
	script = (
		(
			"echo stdout one stdout one stdout one stdout one",
			"echo stderr one stderr one stderr one stderr one>&2",
			"ping -n 2 127.0.0.1 >NUL",
			"echo stdout two stdout two stdout two stdout two",
			"echo stderr two stderr two stderr two stderr two>&2",
			"ping -n 2 127.0.0.1 >NUL",
			"echo stdout three stdout three stdout three stdout three",
			"echo stderr three stderr three stderr three stderr three>&2",
		)
		if is_windows()
		else (
			'echo "stdout one stdout one stdout one stdout one"',
			'echo "stderr one stderr one stderr one stderr one" 1>&2',
			"sleep 1",
			'echo "stdout two stdout two stdout two stdout two"',
			'echo "stderr two stderr two stderr two stderr two" 1>&2',
			"sleep 1",
			'echo "stdout three stdout three stdout three stdout three"',
			'echo "stderr three stderr three stderr three stderr three" 1>&2',
		)
	)
	with patch.object(Process, "_stderr_limit", size_limit), patch.object(Process, "_stdout_limit", size_limit):
		with Process(script=script, capture_output=capture_output) as proc:
			num = 0
			while proc.is_running():
				num += 1
				if num % 2 == 0:
					stdout, stderr = proc.read_bytes(truncate=truncate)
					if capture_output != "none" and proc.exit_code is None:
						assert stdout or stderr
				else:
					stderr = proc.read_stderr_bytes(timeout=0.1, truncate=truncate)
					stdout = proc.read_stdout_bytes(timeout=0.1, truncate=truncate)
				if stdout:
					stdout_data += stdout
				if stderr:
					stderr_data += stderr
			assert proc.read_bytes(stdout=False, stderr=False) == (b"", b"")  # Make no sense, just a test

	stdout_lines = [
		b"stdout one stdout one stdout one stdout one",
		b"stdout two stdout two stdout two stdout two",
		b"stdout three stdout three stdout three stdout three",
	]
	stderr_lines = [
		b"stderr one stderr one stderr one stderr one",
		b"stderr two stderr two stderr two stderr two",
		b"stderr three stderr three stderr three stderr three",
	]
	expected_stdout_lines = []
	expected_stderr_lines = []
	if capture_output == "stdout":
		expected_stdout_lines = stdout_lines
	elif capture_output == "stderr":
		expected_stderr_lines = stderr_lines
	elif capture_output == "both":
		expected_stdout_lines = stdout_lines
		expected_stderr_lines = stderr_lines
	elif capture_output == "combined":
		expected_stdout_lines = [line for lines in zip(stdout_lines, stderr_lines) for line in lines]
	elif capture_output == "none":
		pass

	linesep = os.linesep.encode()
	expected_stdout_data = (linesep.join(expected_stdout_lines) + linesep) if expected_stdout_lines else b""
	expected_stderr_data = (linesep.join(expected_stderr_lines) + linesep) if expected_stderr_lines else b""
	if not truncate:
		# If not truncating, the data stays in the buffer and no more data will be appended when the limit is reached
		expected_stdout_data = expected_stdout_data[:size_limit]
		expected_stderr_data = expected_stderr_data[:size_limit]

	print("==============================================================================")
	print("size_limit:", size_limit, ", capture_output:", capture_output, ", truncate:", truncate)
	print("==============================================================================")
	print(len(expected_stdout_data), expected_stdout_data)
	print(len(stdout_data), stdout_data)
	print(len(proc.get_stdout_bytes()), proc.get_stdout_bytes())
	print("==============================================================================")
	print(len(expected_stderr_data), expected_stderr_data)
	print(len(stderr_data), stderr_data)
	print(len(proc.get_stderr_bytes()), proc.get_stderr_bytes())
	print("==============================================================================")

	assert stdout_data == expected_stdout_data
	assert stderr_data == expected_stderr_data

	assert proc.exit_code == 0
	assert proc.wait(timeout=1)
	assert not proc.is_running()

	# All data should be already read
	assert proc.read_stdout_bytes(truncate=truncate) == b""
	assert proc.read_stderr_bytes(truncate=truncate) == b""

	if truncate:
		# If truncating, the data is removed from the buffer
		assert proc.get_stdout_bytes() == b""
		assert proc.get_stderr_bytes() == b""
	else:
		# If not truncating, the data stays in the buffer
		assert proc.get_stdout_bytes() == expected_stdout_data
		assert proc.get_stderr_bytes() == expected_stderr_data
		assert proc.get_stdout_lines() == expected_stdout_data.decode(proc._encoding).splitlines()
		assert proc.get_stderr_lines() == expected_stderr_data.decode(proc._encoding).splitlines()

	if proc._manager_thread:
		assert not proc._manager_thread.is_alive()
	if proc._stderr_reader:
		assert not proc._stderr_reader.is_alive()
	if proc._stdout_reader:
		assert not proc._stdout_reader.is_alive()


def test_decoding_error_handling_mode() -> None:
	proc = run_script("exit 0")
	for mode in (
		DecodingErrors.IGNORE,
		DecodingErrors.REPLACE,
		DecodingErrors.STRICT,
		"ignore",
		"replace",
		"strict",
	):
		assert proc.get_stdout_text(errors=mode) == ""
	with pytest.raises(
		ValueError,
		match="Invalid value 'invalid_value' for decoding error handling mode, supported values are: 'strict', 'ignore', 'replace'",
	):
		proc.get_stdout_text(errors="invalid_value")


def test_process_read_long(tmp_path: Path) -> None:
	file_path = tmp_path / "data.bin"
	text = (
		"Lorem ipsum dolor sit amet, consetetur sadipscing elitr, sed diam nonumy eirmod tempor invidunt ut labore et dolore magna aliquyam"
	)
	with file_path.open("w", encoding="utf-8") as file:
		for i in range(5000):
			file.write(f"{i + 1} - {text}\n")

	# Test that reading long output works and does not cause a timeout due to too long reading time.
	timeout = 5
	if is_windows():
		script = f"@echo off && type {file_path}"
		out = run_script(script=script, interpreter="cmd", timeout=timeout).read_stdout_text()
	else:
		out = run_command(command=["cat", str(file_path)], timeout=timeout).read_stdout_text()
	lines = out.strip().split("\n")
	assert len(lines) == 5000
	assert lines[0].strip() == f"1 - {text}"
	assert lines[-1].strip() == f"5000 - {text}"


def test_process_read_max(tmp_path: Path) -> None:
	data = b"A" * 500_000
	file_path = tmp_path / "data.bin"
	file_path.write_bytes(data)

	stdout_data = b""
	with patch.object(Process, "_read_max", 10_000):
		if is_windows():
			script = f"@echo off && type {file_path}"
			with Process(script=script, interpreter="cmd") as proc:
				while proc.is_running():
					stdout, _ = proc.read_bytes(timeout=10)
					if stdout:
						stdout_data += stdout
		else:
			with Process(command=["cat", str(file_path)]) as proc:
				while proc.is_running():
					stdout, _ = proc.read_bytes(timeout=10)
					if stdout:
						stdout_data += stdout

		stdout, _ = proc.read_bytes(timeout=10)
		if stdout:
			stdout_data += stdout

	assert stdout_data == data
	assert proc.runtime < 5


@pytest.mark.windows
@pytest.mark.parametrize("interpreter", ["cmd", "powershell", None])
@pytest.mark.parametrize("pipe_script", [True, False])
@pytest.mark.parametrize("script_file", [True, False])
def test_process_interpreter_windows(tmp_path: Path, interpreter: str | None, pipe_script: bool, script_file: bool) -> None:
	user = os.environ.get("USERNAME", "")
	if interpreter == "powershell":
		script = 'Write-Output "Multi line script"\r\necho "$env:USERNAME"\r\necho "end of script"'
	else:
		script = "@echo off\r\necho Multi line script\r\necho %USERNAME%\r\necho end of script"
	if script_file:
		script_path = tmp_path / f"script.{'ps1' if interpreter == 'powershell' else 'cmd'}"
		script_path.write_text(script)
		script_arg: str | Path = script_path
	else:
		script_arg = script
	# Set the PowerShell mode explicitly to control piping (redundant with "auto" since "file" now matches,
	# but keeps the intent explicit)
	powershell_mode = "stdin" if pipe_script else "file"
	with (
		patch.object(Process, "_pipe_script", pipe_script),
		Process(
			script=script_arg, interpreter=interpreter, powershell_mode=powershell_mode if interpreter == "powershell" else "auto"
		) as proc,
	):
		assert proc._pipe_script == pipe_script

	out = proc.get_output_text().strip()
	if interpreter == "powershell" and pipe_script:
		# PowerShell will echo commands and show prompt
		# Bug in PowerShell 5.3?
		assert "Multi line script\r\n" in out
		assert f"{user}\r\n" in out
		assert "end of script" in out
	else:
		assert out == f"Multi line script\r\n{user}\r\nend of script"
		lines = proc.get_output_lines()
		assert lines == ["Multi line script", user, "end of script"]


POWERSHELL_MULTILINE_CONSTRUCTS_SCRIPT = """\
$value = 1
if ($value -eq 2) {
    Write-Output ("if-branch-" + (10 + 1))
}
else {
    Write-Output ("else-branch-" + (20 + 2))
}
function Get-Double {
    param([int]$n)
    return $n * 2
}
Write-Output ("function-" + (Get-Double 21))
foreach ($i in 1..3) {
    Write-Output ("loop-" + ($i * 10))
}
try {
    throw "boom"
}
catch {
    Write-Output ("catch-" + (3 + 4))
}
finally {
    Write-Output ("finally-" + (5 + 6))
}
$text = @"
here-string-line
"@
Write-Output ("here-" + $text.Trim().Length)
"""


@pytest.mark.windows
@pytest.mark.parametrize("powershell_mode", ["encoded", "stdin", "file"])
def test_process_powershell_multiline_constructs(powershell_mode: str) -> None:
	# PowerShell parses piped stdin line by line.
	# Constructs where a statement continues on the next line ("}" followed by "else", "catch", "finally")
	# must still be parsed as one statement.
	# Expected values are computed in the script so they do not match the echoed command text.
	with Process(
		script=POWERSHELL_MULTILINE_CONSTRUCTS_SCRIPT,
		interpreter="powershell",
		powershell_mode=powershell_mode,
		capture_output="combined",
		success_exit_codes=None,
	) as proc:
		assert proc._powershell_mode == PowerShellMode(powershell_mode)

	out = proc.get_output_text()
	for expected in (
		"else-branch-22",
		"function-42",
		"loop-10",
		"loop-20",
		"loop-30",
		"catch-7",
		"finally-11",
		"here-16",
	):
		assert expected in out, f"{expected!r} missing in output:\n{out}"
	assert "if-branch-11" not in out
	assert "is not recognized" not in out, out
	assert "CLIXML" not in out, out
	assert proc.exit_code == 0, out


@pytest.mark.windows
@pytest.mark.parametrize("powershell_mode", ["auto", "encoded", "stdin", "file"])
def test_process_powershell_mode_exit_code_and_encoding(powershell_mode: str) -> None:
	# Non-ASCII characters must survive every mode, the exit code of "exit N" must be passed on
	script = 'Write-Output ("umlauts-" + "\u00e4\u00f6\u00fc\u00df".Length)\nexit 3'
	with Process(
		script=script, interpreter="powershell", powershell_mode=powershell_mode, capture_output="combined", success_exit_codes=None
	) as proc:
		pass
	assert proc.exit_code == 3, proc.get_output_text()
	assert "umlauts-4" in proc.get_output_text()


def test_filter_clixml() -> None:
	clixml = (
		'<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04">'
		'<S S="Error">Write-Error "a &amp; b"_x000D__x000A_</S><S S="Error"> : a &amp; b_x000D__x000A_</S></Objs>\r\n'
	)
	assert _filter_clixml(b"#< CLIXML\r\n", "utf-8") == b""
	assert _filter_clixml(clixml.encode("utf-8"), "utf-8") == b'Write-Error "a & b"\r\n : a & b\r\n'
	progress = '<Objs Version="1.1.0.1"><Obj S="progress" RefId="0"><TN RefId="0"></TN></Obj></Objs>'
	assert _filter_clixml(progress.encode("utf-8"), "utf-8") == b""
	assert _filter_clixml(b"normal line\r\n", "utf-8") == b"normal line\r\n"
	assert _filter_clixml(b"<Objs incomplete", "utf-8") == b"<Objs incomplete"


@pytest.mark.windows
def test_process_powershell_encoded_no_clixml() -> None:
	# Progress records and errors must not be written as CLIXML to the output
	script = 'Write-Progress -Activity "activity" -Status "status"\nWrite-Output "stdout-text"\nWrite-Error "stderr-text"'
	with Process(
		script=script, interpreter="powershell", powershell_mode="encoded", capture_output="combined", success_exit_codes=None
	) as proc:
		pass
	out = proc.get_output_text()
	assert "stdout-text" in out
	assert "stderr-text" in out
	assert "CLIXML" not in out, out


@pytest.mark.windows
@pytest.mark.parametrize("powershell_mode", ["auto", "encoded", "file"])
def test_process_powershell_mode_output_is_clean(powershell_mode: str) -> None:
	# No prompts or echoed commands, only the output of the script
	# (mode "stdin" is excluded, PowerShell echoes prompts and commands for piped input)
	script = 'Write-Output "marker-1"\nif ($true) {\n\tWrite-Output "marker-2"\n}'
	with Process(script=script, interpreter="powershell", powershell_mode=powershell_mode, capture_output="combined") as proc:
		pass
	lines = [line.strip() for line in proc.get_output_lines() if line.strip()]
	assert lines == ["marker-1", "marker-2"], proc.get_output_text()


@pytest.mark.windows
def test_process_powershell_mode_auto_resolution() -> None:
	with Process(script="Write-Output 'ok'", interpreter="powershell") as proc:
		assert proc._powershell_mode == PowerShellMode.FILE
		assert not proc._pipe_script
		assert proc._temp_script_file is not None

	# stdin stays available for the caller
	with Process(script="Write-Output 'ok'", interpreter="powershell", stdin="\n") as proc:
		assert proc._powershell_mode == PowerShellMode.FILE
		assert not proc._pipe_script
		assert proc._temp_script_file is not None

	# Arguments work with "file" mode
	with Process(script="Write-Output $args[0]", interpreter="powershell", arguments=["arg1"], capture_output="combined") as proc:
		assert proc._powershell_mode == PowerShellMode.FILE
		assert proc._temp_script_file is not None
	assert "arg1" in proc.get_output_text()


@pytest.mark.windows
@pytest.mark.parametrize("powershell_mode", ["encoded", "stdin"])
def test_process_powershell_mode_arguments_error(powershell_mode: str) -> None:
	with pytest.raises(ProcessError, match="Cannot use arguments with PowerShell mode"):
		Process(script="Write-Output 'ok'", interpreter="powershell", arguments=["arg1"], powershell_mode=powershell_mode)


@pytest.mark.windows
def test_process_powershell_mode_script_too_long() -> None:
	# Base64 of UTF-16LE needs about 2.7 characters per script character
	script = f"# {'x' * 20_000}\nWrite-Output ('long-' + (40 + 2))"

	# auto uses file mode, which has no command line length limit
	with Process(script=script, interpreter="powershell", capture_output="combined") as proc:
		assert proc._powershell_mode == PowerShellMode.FILE
	assert "long-42" in proc.get_output_text()

	# stdin has no length limit
	with Process(script=script, interpreter="powershell", powershell_mode="stdin", capture_output="combined") as proc:
		assert proc._powershell_mode == PowerShellMode.STDIN
	assert "long-42" in proc.get_output_text()

	# an explicit mode must not fall back
	with pytest.raises(ProcessError, match="too long"):
		with Process(script=script, interpreter="powershell", powershell_mode="encoded"):
			pass


@pytest.mark.windows
def test_get_interpreter_command_powershell_encoded() -> None:
	command = _get_interpreter_command(interpreter=InterpreterType.POWERSHELL, hide_window=True, encoded_command="QUJD")
	command[0] = os.path.basename(command[0])
	assert command == [
		"powershell.exe",
		"-NoLogo",
		"-NonInteractive",
		"-NoProfile",
		"-WindowStyle",
		"Hidden",
		"-ExecutionPolicy",
		"Bypass",
		"-OutputFormat",
		"Text",
		"-EncodedCommand",
		"QUJD",
	]
	with pytest.raises(ValueError, match="Cannot use arguments with PowerShell encoded command"):
		_get_interpreter_command(interpreter=InterpreterType.POWERSHELL, arguments=["arg1"], encoded_command="QUJD")


def test_process_powershell_mode_invalid() -> None:
	with pytest.raises(ProcessError, match="Invalid value 'bogus' for PowerShell mode"):
		Process(script="echo test", interpreter="bash", powershell_mode="bogus")
	# Only valid for the powershell interpreter
	with pytest.raises(ProcessError, match="'powershell_mode' can only be used with 'powershell' interpreter"):
		Process(script="echo test", interpreter="bash", powershell_mode="file")


@pytest.mark.windows
@pytest.mark.parametrize("working_dir", [None, Path("working directory")])
def test_elevated_process_shell_execute_arguments(monkeypatch: pytest.MonkeyPatch, working_dir: Path | None) -> None:
	from opsi.process import _windows

	handle = object()
	shell_execute = Mock(return_value={"hProcess": handle})
	co_initialize = Mock()
	co_uninitialize = Mock()
	monkeypatch.setattr(_windows.shell, "ShellExecuteEx", shell_execute)
	monkeypatch.setattr(_windows.pythoncom, "CoInitialize", co_initialize)
	monkeypatch.setattr(_windows.pythoncom, "CoUninitialize", co_uninitialize)
	monkeypatch.setattr(_windows.win32process, "GetProcessId", Mock(return_value=4711))

	process = _windows.ElevatedProcess(["setup.exe", "argument with spaces"], working_dir=working_dir)

	assert process.pid == 4711
	co_initialize.assert_called_once_with()
	co_uninitialize.assert_called_once_with()
	expected = {
		"fMask": _windows.shellcon.SEE_MASK_NOCLOSEPROCESS | _windows.SEE_MASK_NOASYNC | _windows.shellcon.SEE_MASK_FLAG_NO_UI,
		"lpVerb": "runas",
		"lpFile": "setup.exe",
		"lpParameters": '"argument with spaces"',
		"nShow": _windows.win32con.SW_SHOWNORMAL,
	}
	if working_dir is not None:
		expected["lpDirectory"] = str(working_dir)
	shell_execute.assert_called_once_with(**expected)


def _patch_elevated_process(monkeypatch: pytest.MonkeyPatch, elevated_process: type) -> None:
	# opsi.process._windows cannot be imported on non-Windows platforms
	fake_windows_module = ModuleType("opsi.process._windows")
	cast(Any, fake_windows_module).ElevatedProcess = elevated_process
	monkeypatch.setitem(sys.modules, "opsi.process._windows", fake_windows_module)
	monkeypatch.setattr("opsi.process._process.is_windows", lambda: True)
	monkeypatch.setattr("opsi.process._process.Popen", Mock(side_effect=AssertionError("Popen must not be used")))


def test_process_elevate_uses_elevated_process(monkeypatch: pytest.MonkeyPatch) -> None:
	started: list[tuple[list[str], Path | None, bool]] = []

	class FakeElevatedProcess:
		stdin = None
		stdout = None
		stderr = None
		pid = 4711

		def __init__(self, command: list[str], *, working_dir: Path | None, hide_window: bool) -> None:
			started.append((command, working_dir, hide_window))

		def poll(self) -> int:
			return 5

	_patch_elevated_process(monkeypatch, FakeElevatedProcess)

	with Process(command=["setup.exe", "/S"], elevate=True, working_dir="workdir", hide_window=True, success_exit_codes=None) as proc:
		pass

	assert started == [(["setup.exe", "/S"], Path("workdir"), True)]
	assert proc.pid == 4711
	assert proc.exit_code == 5
	assert proc.get_output_bytes() == b""

	with pytest.raises(ProcessError, match="exited with code 5"):
		with Process(command=["setup.exe", "/S"], elevate=True):
			pass


def test_process_elevate_start_failure_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
	attempts: list[int] = []

	class FailingElevatedProcess:
		def __init__(self, command: list[str], *, working_dir: Path | None, hide_window: bool) -> None:
			attempts.append(1)
			raise OSError("The operation was canceled by the user")

	_patch_elevated_process(monkeypatch, FailingElevatedProcess)

	with pytest.raises(ProcessError, match="Failed to start elevated process: The operation was canceled by the user"):
		with Process(command=["setup.exe"], elevate=True):
			pass
	assert len(attempts) == 1


@pytest.mark.parametrize(
	"kwargs, message",
	[
		({"command": ["app"], "stdin": "x"}, "Cannot use stdin with 'elevate'"),
		({"command": ["app"], "close_stdin": False}, "Cannot use stdin with 'elevate'"),
		({"command": ["app"], "environment": {"A": "B"}}, "Cannot use 'environment' with 'elevate'"),
		({"command": ["app"], "session_id": "1"}, "cannot be combined with 'session_id'"),
		({"script": "echo test"}, "can only be used with 'command'"),
	],
)
def test_process_elevate_errors(monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, Any], message: str) -> None:
	monkeypatch.setattr("opsi.process._process.is_windows", lambda: True)
	with pytest.raises(ProcessError, match=message):
		Process(elevate=True, **kwargs)


@pytest.mark.skipif(is_windows(), reason="Only relevant on non-Windows platforms")
def test_process_elevate_not_supported_on_non_windows() -> None:
	with pytest.raises(ProcessError, match="only supported on Windows"):
		Process(command=["app"], elevate=True)


@pytest.mark.posix
@pytest.mark.parametrize("interpreter", ["bash", None])
@pytest.mark.parametrize("pipe_script", [True, False])
@pytest.mark.parametrize("script_file", [True, False])
def test_process_interpreter_posix(tmp_path: Path, interpreter: str | None, pipe_script: bool, script_file: bool) -> None:
	user = os.environ.get("USER", "")
	script = "echo Multi line script\necho $USER\necho $1 - $2 - $3\necho end of script"
	if script_file:
		script_path = tmp_path / "script.sh"
		script_path.write_text(script)
		script_arg: str | Path = script_path
	else:
		script_arg = script
	with patch.object(Process, "_pipe_script", pipe_script):
		with Process(script=script_arg, arguments=["arg1", 2, 0.3], interpreter=interpreter) as proc:
			assert proc._pipe_script == pipe_script
	assert proc.get_output_text().strip() == f"Multi line script\n{user}\narg1 - 2 - 0.3\nend of script"
	lines = proc.get_output_lines()
	assert lines == ["Multi line script", user, "arg1 - 2 - 0.3", "end of script"]


def test_process_stop() -> None:
	command = ["ping", "/n" if is_windows() else "-c", "10", "127.0.0.1"]
	pid = None
	with Process(command=command) as proc:
		pid = proc.pid
		assert pid is not None
		time.sleep(2)
		assert not proc.stop()

	assert not proc.is_running()
	assert proc.runtime < 5
	assert proc.pid == pid

	stdout_data, stderr_data = proc.read_bytes(truncate=False)
	assert b"127.0.0.1" in stdout_data
	assert stderr_data == b""

	assert proc.wait(timeout=1)
	assert proc.exit_code != 0
	assert proc.get_stderr_bytes() == stderr_data
	assert proc.get_stdout_bytes() == stdout_data
	if proc._manager_thread:
		assert not proc._manager_thread.is_alive()
	if proc._stderr_reader:
		assert not proc._stderr_reader.is_alive()
	if proc._stdout_reader:
		assert not proc._stdout_reader.is_alive()
	with Process(command=command) as proc:
		time.sleep(1)
		assert not proc.stop()
		assert not proc.is_running()


def test_process_stop_wait_before_stop() -> None:
	proc = Process(script="import time; time.sleep(1)", interpreter=Path(sys.executable))
	with proc:
		start = time.time()
		assert not proc.stop(wait_before_stop=5)
		assert 1 < time.time() - start < 5

	assert proc.exit_code == 0
	assert proc.runtime < 5

	proc = Process(script="import time; time.sleep(5)", interpreter=sys.executable)
	with proc:
		start = time.time()
		assert not proc.stop(wait_before_stop=2)
		assert 2 < time.time() - start < 5

	assert proc.exit_code != 0
	assert proc.runtime > 2


def test_process_stop_wait_after_stop() -> None:
	with patch("opsi.process._process.Process._stop") as mock_stop:
		proc = Process(script="import time; time.sleep(4)", interpreter=sys.executable)
		with proc:
			start = time.time()
			assert proc.stop(wait_after_stop=2)  # Still running
			assert 2 < time.time() - start < 3
			mock_stop.assert_called_once()

			assert not proc.exit_code
			assert proc.is_running()


def test_process_timeout() -> None:
	command = ["ping", "/n" if is_windows() else "-c", "5", "127.0.0.1"]
	with pytest.raises(ProcessError, match="Failed to run process after 1 attempts: Process timed out after") as exc_info:
		with Process(command=command, timeout=2) as proc:
			proc.wait(timeout=10)

	assert exc_info.value.process == proc
	assert proc.timed_out
	assert not proc.is_running()
	assert proc.exit_code != 0
	if proc._manager_thread:
		assert not proc._manager_thread.is_alive()
	if proc._stderr_reader:
		assert not proc._stderr_reader.is_alive()
	if proc._stdout_reader:
		assert not proc._stdout_reader.is_alive()

	for timeout in (None, -1, 0, -2):
		proc = Process(command=command, timeout=timeout)
		assert proc._timeout is None


def test_process_stdin() -> None:
	command = ["findstr" if is_windows() else "grep", "opsi"]
	proc = Process(command=command)
	with patch.object(Process, "_start_wait_timeout", 1.0):
		with pytest.raises(RuntimeError, match="Process is not running or stdin is closed"):
			proc.write_text("opsi2\n")

	with Process(command=command, stdin="start\nopsi\nend\n") as proc:
		pass

	assert not proc.is_running()
	assert proc.get_output_text() == "opsi\n"

	with Process(command=command, stdin="opsi1\n", close_stdin=False) as proc:
		proc.write_text("opsi2\n")
		proc.write_text("other\n")
		proc.write_text("opsi3\n", close=True)

	assert not proc.is_running()
	assert proc.get_output_text() == "opsi1\nopsi2\nopsi3\n"


def test_process_run_time() -> None:
	command = ["ping", "-n", "3", "-w", "1000", "localhost"] if is_windows() else ["sleep", "3"]
	proc = Process(command=command)
	assert proc.runtime == 0.0

	with Process(command=command) as proc:
		assert proc.runtime < 1.0

	assert not proc.is_running()
	assert proc.exit_code == 0
	assert proc.runtime > 2.0
	assert proc.runtime < 4.0


def test_process_working_dir(tmp_path: Path) -> None:
	for filename in "test.txt", "ÜÖÄöäü.txt":
		(tmp_path / filename).touch()
	command = "dir" if is_windows() else "ls"
	with Process(script=command, working_dir=tmp_path) as proc:
		pass

	assert proc.exit_code == 0
	out = proc.get_output_text().strip()
	assert "test.txt" in out
	assert "ÜÖÄöäü.txt" in out


def test_process_environment() -> None:
	script = "echo %ENV_TEST1%" if is_windows() else "echo $ENV_TEST1"
	with Process(script=script, environment={"ENV_TEST1": "value 1"}) as proc:
		pass

	assert proc.exit_code == 0
	assert proc.get_output_text().strip() == "value 1"


def test_process_arguments() -> None:
	command = ["ping"]
	arguments = ["/n", "1", "127.0.0.1"] if is_windows() else ["-c", "1", "127.0.0.1"]
	with Process(command=command, arguments=arguments) as proc:
		pass

	assert proc.exit_code == 0


@pytest.mark.linux
@pytest.mark.parametrize(
	"ld_library_path_orig, ld_library_path, expected_ld_library_path",
	(
		# LD_LIBRARY_PATH_ORIG is set to a valid value, LD_LIBRARY_PATH must be set to that value
		("/orig/ld/path", "/some/path:/usr/lib/opsiclientd:/usr/lib/opsiconfd", "/orig/ld/path"),
		# LD_LIBRARY_PATH_ORIG is not set, LD_LIBRARY_PATH must be removed
		(None, "/usr/lib/opsi_component", None),
		# LD_LIBRARY_PATH_ORIG is empty, LD_LIBRARY_PATH must be removed (never fall back to current value)
		("", "/some/path:/usr/lib/opsiclientd:/usr/lib/opsiconfd", ""),
		("", "/some/path:/usr/lib:/usr/lib/opsiclientd/_internal", ""),
	),
)
def test_process_ld_library_path(ld_library_path_orig: str, ld_library_path: str, expected_ld_library_path: str) -> None:
	frozen = getattr(sys, "frozen", False)
	cast(Any, sys).frozen = True
	try:
		env_vars = {"_MEIPASS2": "/tmp/foobar", "_PYI_APPLICATION_HOME_DIR": "/tmp/foobar", "_PYI_LINUX_PROCESS_NAME": "frozen-proc"}
		if ld_library_path_orig is not None:
			env_vars["LD_LIBRARY_PATH_ORIG"] = ld_library_path_orig
		if ld_library_path is not None:
			env_vars["LD_LIBRARY_PATH"] = ld_library_path
		with (
			environment(env_vars),
		):
			assert os.environ.get("LD_LIBRARY_PATH_ORIG") == ld_library_path_orig
			assert os.environ.get("LD_LIBRARY_PATH") == ld_library_path
			with run_command(["sleep", "1"]) as proc:
				ps_proc = psutil.Process(proc.pid)
				assert ps_proc
				proc_env = ps_proc.environ()
				assert proc_env.get("LD_LIBRARY_PATH_ORIG") == ld_library_path_orig
				assert proc_env.get("LD_LIBRARY_PATH") == expected_ld_library_path
				assert proc_env.get("_MEIPASS2") is None
				assert proc_env.get("_PYI_APPLICATION_HOME_DIR") is None
				assert proc_env.get("_PYI_LINUX_PROCESS_NAME") is None
				proc.wait()
			assert os.environ.get("LD_LIBRARY_PATH_ORIG") == ld_library_path_orig
			assert os.environ.get("LD_LIBRARY_PATH") == ld_library_path
			assert os.environ.get("_MEIPASS2") == "/tmp/foobar"
			assert os.environ.get("_PYI_APPLICATION_HOME_DIR") == "/tmp/foobar"
			assert os.environ.get("_PYI_LINUX_PROCESS_NAME") == "frozen-proc"
	finally:
		cast(Any, sys).frozen = frozen


def test_path_cleanup() -> None:
	path = ["/usr/local/sbin", "", "/usr/local/bin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "", "/bin"]
	clean_path = ["/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"]
	# Do not use /bin/sleep here: on macOS it is SIP protected and psutil cannot read its environment.
	cmd = [sys.executable, "-c", "import time; time.sleep(1)"]
	if os.name == "nt":
		path = [
			r"C:\Program Files (x86)\Python311-32\Scripts",
			r"C:\Program Files (x86)\Python311-32",
			r"C:\Program Files (x86)\Python311-32",
			r"",
			r"C:\WINDOWS\system32",
			r"C:\WINDOWS",
			r"",
			r"C:\WINDOWS\System32\Wbem",
			r"C:\WINDOWS\System32\WindowsPowerShell\v1.0",
			r"C:\Program Files (x86)\Git\cmd",
			r"C:\Program Files (x86)\opsi.org\opsi-client-agent\opsiclientd_bin\pywin32_system32",
			r"C:\Program Files (x86)\opsi.org\opsi-client-agent\opsiclientd_bin\pywin32_system32",
			r"C:\WINDOWS",
		]
		clean_path = [
			r"C:\Program Files (x86)\Python311-32\Scripts",
			r"C:\Program Files (x86)\Python311-32",
			r"C:\WINDOWS\system32",
			r"C:\WINDOWS",
			r"C:\WINDOWS\System32\Wbem",
			r"C:\WINDOWS\System32\WindowsPowerShell\v1.0",
			r"C:\Program Files (x86)\Git\cmd",
		]
		# Do not use "timeout" here, it fails with "ERROR: Input redirection is not supported"
		# if stdin is not an interactive console (as in CI runners).
		cmd = ["ping", "-n", "2", "127.0.0.1"]

	with environment({"PATH": os.pathsep.join(path)}):
		assert os.environ["PATH"].split(os.pathsep) == path
		with run_command(cmd) as proc:
			ps_proc = psutil.Process(proc.pid)
			proc_env = ps_proc.environ()
			assert proc_env["PATH"].split(os.pathsep) == clean_path
			proc.wait()
		assert os.environ["PATH"].split(os.pathsep) == path


def test_merge_environment_case_insensitive() -> None:
	base = {"Path": r"C:\base", "ProgramFiles": r"C:\Program Files", "PSModulePath": r"%ProgramFiles%\Modules", "windir": r"C:\Windows"}
	overrides = {"PATH": r"C:\override", "PROGRAMFILES": r"C:\Program Files", "PSMODULEPATH": r"C:\Modules", "NO_PROXY": "localhost"}
	merged = merge_environment_case_insensitive(base, overrides)
	# Spelling of the base is kept, override values win, no case-insensitive duplicates
	assert merged == {
		"Path": r"C:\override",
		"ProgramFiles": r"C:\Program Files",
		"PSModulePath": r"C:\Modules",
		"windir": r"C:\Windows",
		"NO_PROXY": "localhost",
	}
	assert len({k.upper() for k in merged}) == len(merged)
	# Inputs are not modified
	assert base["Path"] == r"C:\base"


def test_merge_environment_case_insensitive_duplicates_in_input() -> None:
	merged = merge_environment_case_insensitive({"A": "1", "a": "2"}, {"B": "3", "b": "4"})
	assert merged == {"a": "2", "B": "4"}


def test_process_argument_validation() -> None:
	with pytest.raises(ProcessError, match="'command' and 'script' are mutually exclusive"):
		Process(command="echo test", script="echo test")
	with pytest.raises(ProcessError, match="Either 'command' or 'script' must be provided"):
		Process()
	with pytest.raises(ProcessError, match="'interpreter' can only be used with 'script', not with 'command'"):
		Process(command="echo test", interpreter="python")
	with pytest.raises(ProcessError, match="'exit_on_error' can only be used with 'bash' or 'powershell' interpreter"):
		Process(script="exit 0", interpreter="cmd", exit_on_error=True)
	with pytest.raises(
		ProcessError,
		match="Invalid value 'invalid_value' for output capture mode, supported values are: 'stdout', 'stderr', 'both', 'combined', 'none'",
	):
		Process(script="exit 0", interpreter="bash", capture_output="invalid_value")
	with pytest.raises(
		ProcessError,
		match="Invalid value 'invalid_value' for output discard mode, supported values are: 'stdout', 'stderr', 'both', 'none'",
	):
		Process(script="exit 0", interpreter="bash", discard_output="invalid_value")


@pytest.mark.parametrize(
	("capture_output", "discard_output", "expected_stdout", "expected_stderr"),
	[
		("none", "both", "", ""),
		("stdout", "stderr", "stdout", ""),
		("stderr", "stdout", "", "stderr"),
		("both", "both", "", ""),
		("combined", "stderr", "stdout", ""),
	],
)
def test_process_discard_output(
	capture_output: Literal["stdout", "stderr", "both", "combined", "none"],
	discard_output: Literal["stdout", "stderr", "both", "none"],
	expected_stdout: str,
	expected_stderr: str,
	capfd: pytest.CaptureFixture[str],
) -> None:
	command = [
		sys.executable,
		"-c",
		"import sys; print('stdout', flush=True); print('stderr', file=sys.stderr, flush=True)",
	]

	proc = run_command(command=command, capture_output=capture_output, discard_output=discard_output)
	captured = capfd.readouterr()

	assert captured.out == ""
	assert captured.err == ""
	assert proc.get_stdout_text().strip() == expected_stdout
	assert proc.get_stderr_text().strip() == expected_stderr


def test_process_discard_output_in_script_wrappers(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
	proc = run_script(
		script="import sys; print('stdout', flush=True); print('stderr', file=sys.stderr, flush=True)",
		interpreter=[sys.executable],
		capture_output="none",
		discard_output="both",
	)
	captured = capfd.readouterr()
	assert captured.out == ""
	assert captured.err == ""
	assert proc.get_output_text() == ""

	script_file = tmp_path / "script.py"
	script_file.write_text("import sys\nprint('stdout', flush=True)\nprint('stderr', file=sys.stderr, flush=True)\n", encoding="utf-8")
	proc = run_script_file(
		script_file=script_file,
		interpreter=[sys.executable],
		capture_output="none",
		discard_output="both",
	)
	captured = capfd.readouterr()
	assert captured.out == ""
	assert captured.err == ""
	assert proc.get_output_text() == ""


def test_command_and_script() -> None:
	for script in ('echo "OPSI is great!"', ["echo", "OPSI is great!"]):
		script_str = script if isinstance(script, str) else list2cmdline(script)
		with Process(script=script_str) as proc:
			pass
		assert proc.exit_code == 0
		if is_windows():
			assert proc.get_script() == "@echo off" + os.linesep + 'echo "OPSI is great!"' + os.linesep
			assert proc.get_output_text().strip() == '"OPSI is great!"'
		else:
			assert proc.get_script() == 'echo "OPSI is great!"' + os.linesep
			assert proc.get_output_text().strip() == "OPSI is great!"

	for command in (
		("ping /n 1 127.0.0.1", ["ping", "/n", "1", "127.0.0.1"])
		if is_windows()
		else ("ping -c 1 127.0.0.1", ["ping", "-c", "1", "127.0.0.1"])
	):
		with Process(command=command) as proc:
			pass
		assert proc.exit_code == 0
		if is_windows():
			assert proc.get_command() == "ping /n 1 127.0.0.1"
		else:
			assert proc.get_command() == "ping -c 1 127.0.0.1"


def test_process_detect_interpreter() -> None:
	for extension in ("cmd", "bat", "ps1") if is_windows() else ("sh",):
		with patch.object(Process, "_pipe_script", True):
			proc = Process(script=Path(f"test_script.{extension}"))
		if extension in ("cmd", "bat"):
			assert proc._command[0].endswith("cmd.exe")
		elif extension == "ps1":
			assert proc._command[0].endswith("powershell.exe")
		else:
			assert proc._command[0].endswith("bash")


def test_process_custom_interpreter_list() -> None:
	with Process(
		script="import sys; print(f'Running with uv: {sys.argv[1]}')", interpreter=["uv", "run", "python"], arguments=["arg1"]
	) as proc:
		pass
	assert proc.exit_code == 0
	assert proc.get_stdout_text().strip() == "Running with uv: arg1"


@pytest.mark.posix
def test_process_custom_interpreter_string() -> None:
	with Process(script='echo "from shell: $1"', interpreter="sh", arguments=["arg1"]) as proc:
		pass
	assert proc.exit_code == 0
	assert proc.get_stdout_text().strip() == "from shell: arg1"


@pytest.mark.parametrize("exit_on_error", [True, False])
def test_process_script_exit_on_error(exit_on_error: bool) -> None:
	with Process(
		script="Invoke-WebRequest https://localhost:1234\nexit 0" if is_windows() else "ls -l /notexisting\nexit 0",
		interpreter="powershell" if is_windows() else "bash",
		exit_on_error=exit_on_error,
		success_exit_codes=None,
	) as proc:
		pass
	if exit_on_error:
		assert proc.exit_code != 0
		script = proc.get_script()
		assert script
		if is_windows():
			assert '$ErrorActionPreference = "Stop"' in script
		else:
			assert "set -e" in script
	else:
		assert proc.exit_code == 0


def test_process_script_exit_on_error_error() -> None:
	for interpreter in ("cmd", "zsh", ["uv", "run"]):
		with pytest.raises(ProcessError, match="'exit_on_error' can only be used with 'bash' or 'powershell' interpreter"):
			with Process(script="exit 0", interpreter=interpreter, exit_on_error=True):
				pass


def test_process_error(tmp_path: Path) -> None:
	with pytest.raises(ProcessError, match=r"Process with PID \d+ exited with code 3") as exc_info, Process(script="exit 3"):
		pass
	assert exc_info.value.script == ("@echo off" + os.linesep if is_windows() else "") + "exit 3" + os.linesep
	assert exc_info.value.exit_code == 3

	with Process(script="echo exit 3 && exit 3", success_exit_codes=(0, 3)) as proc:
		proc.wait()
		assert proc.exit_code == 3
		assert proc.get_script() == ("@echo off" + os.linesep if is_windows() else "") + "echo exit 3 && exit 3" + os.linesep
		assert proc.get_output_text().strip() == "exit 3"

	with (
		pytest.raises(
			ProcessError, match="Failed to run process after 1 attempts.*" + ("WinError 2" if is_windows() else "No such file")
		) as exc_info,
		Process(command=["not_available_command", "arg1"]),
	):
		pass
	assert exc_info.value.command == "not_available_command arg1"
	assert exc_info.value.exit_code is None

	not_executable = tmp_path / "not_executable"
	not_executable.write_text("echo not executable")
	not_executable.chmod(0o644)
	with (
		pytest.raises(
			ProcessError, match="Failed to run process after 5 attempts.*" + ("WinError 193" if is_windows() else "Permission denied")
		) as exc_info,
		Process(command=[str(not_executable)]),
	):
		pass
	assert exc_info.value.command == str(not_executable)
	assert exc_info.value.exit_code is None
	assert exc_info.value.process._attempts == 5


def test_process_error_max_output_length(tmp_path: Path) -> None:
	stderr_data = "E" * 1000
	stderr_file = tmp_path / "stderr.txt"
	stderr_file.write_bytes(stderr_data.encode("ascii"))
	stdout_data = "O" * 1000
	stdout_file = tmp_path / "stdout.txt"
	stdout_file.write_bytes(stdout_data.encode("ascii"))

	if is_windows():
		script = f"@echo off && type {stderr_file} 1>&2 && type {stdout_file} && exit 1"
	else:
		script = f"cat {stderr_file} 1>&2 && cat {stdout_file} && exit 1"

	with patch.object(ProcessError, "max_output_length", 100):
		with pytest.raises(ProcessError, match=r"Process with PID \d+ exited with code 1") as exc_info, Process(script=script) as proc:
			pass

		assert exc_info.value.exit_code == 1
		assert exc_info.value.output == stdout_data + stderr_data
		err_lines = str(exc_info.value).split("\n")
		assert err_lines[0] == f"Process with PID {proc.pid} exited with code 1"
		assert err_lines[1].startswith("Command:")
		assert err_lines[2] == "Exit code: 1"
		assert err_lines[3] == "Output:"
		assert err_lines[4] == "..." + "E" * 97


def test_run_command() -> None:
	with pytest.raises(
		ProcessError, match="Failed to run process after 1 attempts.*" + ("WinError 2" if is_windows() else "No such file")
	) as exc_info:
		run_command(command=["not_available_command", "arg1"])
	assert exc_info.value.command == "not_available_command arg1"
	with pytest.raises(
		ProcessError, match="Failed to run process after 1 attempts.*" + ("WinError 2" if is_windows() else "No such file")
	) as exc_info:
		run_command(command=["not_available_command", "arg1"], wait=False)
	assert exc_info.value.command == "not_available_command arg1"

	proc = run_command(command=[sys.executable, "-c", "import time; time.sleep(1); print('OPSI')"], wait=False)
	try:
		assert proc.pid is not None
		assert proc.is_running(wait=0)
		assert proc.exit_code is None
		assert proc.wait(timeout=5)
		assert proc.exit_code == 0
		assert proc.get_stdout_text().strip() == "OPSI"
	finally:
		if proc.is_running(wait=0):
			proc.stop()


@pytest.mark.parametrize("start_log_level", (None, LOG_DEBUG))
@pytest.mark.parametrize("function", ("run_command", "run_script", "run_script_file"))
def test_process_start_log_level(tmp_path: Path, function: str, start_log_level: int | None) -> None:
	kwargs: dict[str, Any] = {} if start_log_level is None else {"start_log_level": start_log_level}
	script_file = tmp_path / "script.py"
	script_file.write_text("print('OPSI')")
	with patch.object(_process.logger, "log", wraps=_process.logger.log) as log:
		if function == "run_command":
			proc = run_command([sys.executable, str(script_file)], **kwargs)
		elif function == "run_script":
			proc = run_script(script_file.read_text(), interpreter=[sys.executable], **kwargs)
		else:
			proc = run_script_file(script_file, interpreter=[sys.executable], **kwargs)
	assert proc.get_stdout_text().strip() == "OPSI"

	levels = [call.args[0] for call in log.call_args_list if call.args[1].startswith("Starting process with command")]
	assert levels == [LOG_NOTICE if start_log_level is None else start_log_level]


def test_run_script(tmp_path: Path) -> None:

	stderr_data = "E" * 10
	stderr_file = tmp_path / "stderr.txt"
	stderr_file.write_bytes(stderr_data.encode("ascii"))
	stdout_data = "O" * 10
	stdout_file = tmp_path / "stdout.txt"
	stdout_file.write_bytes(stdout_data.encode("ascii"))

	if is_windows():
		script = ["@echo off", f"type {stderr_file} 1>&2", f"type {stdout_file}"]
	else:
		script = [f"cat {stderr_file} 1>&2", f"cat {stdout_file}"]

	proc = run_script(script=script, capture_output="both", wait=True)
	assert proc.get_output_text().strip() == stdout_data + stderr_data
	assert proc.get_stderr_text().strip() == stderr_data
	assert proc.get_stdout_text().strip() == stdout_data
	assert proc.get_stderr_bytes().strip() == stderr_data.encode("ascii")
	assert proc.get_stdout_bytes().strip() == stdout_data.encode("ascii")
	assert proc.read_text(truncate=False) == (stdout_data, stderr_data)
	proc._stdout_read_position = proc._stderr_read_position = 0
	assert proc.read_stderr_text(truncate=False).strip() == stderr_data
	assert proc.read_stdout_text(truncate=False).strip() == stdout_data
	proc._stdout_read_position = proc._stderr_read_position = 0
	assert proc.read_bytes(truncate=False) == (stdout_data.encode("ascii"), stderr_data.encode("ascii"))
	proc._stdout_read_position = proc._stderr_read_position = 0
	assert proc.read_stderr_bytes(truncate=False).strip() == stderr_data.encode("ascii")
	assert proc.read_stdout_bytes(truncate=False).strip() == stdout_data.encode("ascii")

	with pytest.raises(ProcessError, match=r"Process with PID \d+ exited with code 3") as exc_info:
		run_script(script="exit 3")
	assert exc_info.value.script == ("@echo off" + os.linesep if is_windows() else "") + "exit 3" + os.linesep

	with pytest.raises(ProcessError):
		run_script(
			script="Invoke-WebRequest https://localhost:1234\nexit 0" if is_windows() else "ls -l /notexisting\nexit 0",
			interpreter="powershell" if is_windows() else "bash",
			exit_on_error=True,
		)

	wait_script = "ping -n 2 127.0.0.1 >NUL\necho OPSI" if is_windows() else "sleep 2\necho OPSI"
	proc = run_script(script=wait_script, wait=False)
	try:
		assert proc.pid is not None
		assert proc.is_running(wait=0)
		assert proc.wait(timeout=5)
		assert proc.exit_code == 0
		assert proc.get_stdout_text().strip() == "OPSI"
	finally:
		if proc.is_running(wait=0):
			proc.stop()


@pytest.mark.parametrize("path_type", PATH_TYPES)
def test_run_script_file(tmp_path: Path, path_type) -> None:
	for extension in (True, False):
		ext = ""
		if extension:
			ext = ".cmd" if is_windows() else ".sh"
		script_path = tmp_path / f"test_script{ext}"
		script_path.write_text(("@echo off" + os.linesep if is_windows() else "") + "echo OPSI" + os.linesep)
		for script_arg in (script_path, str(script_path)):
			proc = run_script_file(script_file=path_type(str(script_arg)))
			assert proc.get_output_text().strip() == "OPSI"

	ext = ".cmd" if is_windows() else ".sh"
	script_path = tmp_path / f"test_script_wait_false{ext}"
	script_path.write_text(
		("@echo off" + os.linesep if is_windows() else "")
		+ ("ping -n 2 127.0.0.1 >NUL" if is_windows() else "sleep 2")
		+ os.linesep
		+ "echo OPSI"
		+ os.linesep
	)
	proc = run_script_file(script_file=path_type(str(script_path)), wait=False)
	try:
		assert proc.pid is not None
		assert proc.is_running(wait=0)
		assert proc.wait(timeout=5)
		assert proc.exit_code == 0
		assert proc.get_stdout_text().strip() == "OPSI"
	finally:
		if proc.is_running(wait=0):
			proc.stop()


# TODO
@pytest.mark.windows
@pytest.mark.xfail(reason="Sometimes fails with CreateProcessAsUser 'Access is denied' in CI")
def test_run_process_in_session_windows() -> None:
	sessions = [
		s for s in get_display_sessions() if s.windows_state in (WindowsDisplaySessionState.ACTIVE, WindowsDisplaySessionState.CONNECTED)
	]
	if not sessions:
		raise RuntimeError(f"No active or connected display sessions found: {sessions}")

	run_script(script="set", session_id=sessions[0].id)


@pytest.mark.linux
@pytest.mark.parametrize(
	"command, env, session, as_session_user, full_user_env, expected_command, expected_env",
	[
		(
			["command", "arg1"],
			{"COMMON_VAR": "common_original", "HOME": "/root", "PATH": "/original/path", "USER": "root"},
			DisplaySession(
				id="x11::0",
				user="test",
				linux_session_type=LinuxDisplaySessionType.X11,
				environment={
					"COMMON_VAR": "common_session",
					"DISPLAY": ":0",
					"HOME": "/home/test",
					"LD_PRELOAD": "/session/preload",
					"PATH": "/session/path",
					"USER": "test",
					"XAUTHORITY": "/tmp/xauthority",
				},
			),
			True,  # as_session_user
			True,  # full_user_env
			[
				"sudo",
				"-n",
				"-u",
				"test",
				"COMMON_VAR=common_session",
				"DISPLAY=:0",
				"HOME=/home/test",
				"PATH=/original/path",
				"USER=test",
				"XAUTHORITY=/tmp/xauthority",
				"--",
				"command",
				"arg1",
			],
			{
				"COMMON_VAR": "common_session",
				"DISPLAY": ":0",
				"HOME": "/home/test",
				"PATH": "/original/path",
				"USER": "test",
				"XAUTHORITY": "/tmp/xauthority",
			},
		),
		(
			["command", "arg1"],
			{"COMMON_VAR": "common_original", "HOME": "/root", "PATH": "/original/path", "USER": "root"},
			DisplaySession(
				id="wayland:/tmp/xdg_runtime_dir/wayland-0",
				user="test",
				linux_session_type=LinuxDisplaySessionType.WAYLAND,
				environment={
					"COMMON_VAR": "common_session",
					"DISPLAY": ":0",
					"HOME": "/home/test",
					"NEW_VAR": "session_value",
					"PATH": "/session/path",
					"USER": "test",
					"WAYLAND_DISPLAY": "wayland-0",
					"XDG_RUNTIME_DIR": "/tmp/xdg_runtime_dir",
				},
			),
			True,  # as_session_user
			False,  # full_user_env
			[
				"sudo",
				"-n",
				"-u",
				"test",
				"COMMON_VAR=common_original",
				"DISPLAY=:0",
				"HOME=/home/test",
				"PATH=/original/path",
				"USER=test",
				"WAYLAND_DISPLAY=wayland-0",
				"XDG_RUNTIME_DIR=/tmp/xdg_runtime_dir",
				"--",
				"command",
				"arg1",
			],
			{
				"COMMON_VAR": "common_original",
				"DISPLAY": ":0",
				"HOME": "/home/test",
				"PATH": "/original/path",
				"USER": "test",
				"WAYLAND_DISPLAY": "wayland-0",
				"XDG_RUNTIME_DIR": "/tmp/xdg_runtime_dir",
			},
		),
		(
			["command", "arg1"],
			{"COMMON_VAR": "common_original", "HOME": "/root", "PATH": "/original/path", "USER": "root"},
			DisplaySession(
				id="wayland:/tmp/xdg_runtime_dir/wayland-0",
				user="test",
				linux_session_type=LinuxDisplaySessionType.WAYLAND,
				environment={
					"COMMON_VAR": "common_session",
					"DISPLAY": ":0",
					"HOME": "/home/test",
					"NEW_VAR": "session_value",
					"PATH": "/session/path",
					"USER": "test",
					"WAYLAND_DISPLAY": "wayland-0",
					"XDG_RUNTIME_DIR": "/tmp/xdg_runtime_dir",
				},
			),
			False,  # as_session_user
			False,  # full_user_env
			["command", "arg1"],
			{
				"COMMON_VAR": "common_original",
				"DISPLAY": ":0",
				"HOME": "/root",
				"PATH": "/original/path",
				"USER": "root",
				"WAYLAND_DISPLAY": "wayland-0",
				"XDG_RUNTIME_DIR": "/tmp/xdg_runtime_dir",
			},
		),
	],
)
def test_prepare_run_in_session(
	command: list[str],
	env: dict[str, str],
	session: DisplaySession,
	as_session_user: bool,
	full_user_env: bool,
	expected_command: list,
	expected_env: dict,
) -> None:
	from opsi.process._linux import prepare_run_in_session

	with patch("opsi.process._linux.get_display_sessions", return_value=[session]) as discover:
		command, env, _user = prepare_run_in_session(
			session_id=session.id, command=command, env=env, as_session_user=as_session_user, full_user_env=full_user_env
		)
		assert command == expected_command
		assert env == expected_env
		discover.assert_called_once_with(one_session_per_user=False)


@pytest.mark.linux
def test_prepare_run_in_session_error() -> None:
	from opsi.process._linux import prepare_run_in_session

	session = DisplaySession(id="x11::0", user="test")
	with patch("opsi.process._linux.get_display_sessions", return_value=[session]):
		with pytest.raises(RuntimeError, match="Session 'x11::3' not found"):
			prepare_run_in_session(session_id="x11::3", command=["echo", "test"], env={}, as_session_user=False, full_user_env=False)


@pytest.mark.linux
def test_prepare_run_in_session_removes_unrelated_display_environment() -> None:
	"""Missing target display variables must not leak from the launching process."""
	from opsi.process._linux import prepare_run_in_session

	session = DisplaySession(
		id="wayland:/run/user/1000/wayland-0", user="test", environment={"WAYLAND_DISPLAY": "/run/user/1000/wayland-0"}
	)
	env = {"DISPLAY": ":5", "XAUTHORITY": "/root/.Xauthority", "XDG_RUNTIME_DIR": "/run/user/0"}
	with patch("opsi.process._linux.get_display_sessions", return_value=[session]):
		_, result, _ = prepare_run_in_session(session_id=session.id, command=["true"], env=env, as_session_user=False)
	assert result == session.environment


@pytest.mark.linux
@pytest.mark.admin_permissions
def test_run_script_in_session_linux() -> None:
	sessions = [s for s in get_display_sessions() if s.user and s.user != "root"]
	if not sessions:
		pytest.skip("No display sessions found, might be running in a headless Linux environment")

	proc = run_script(script="env", session_id=sessions[0].id)
	env = {}
	for line in proc.get_output_lines():
		if "=" in line:
			key, value = line.split("=", 1)
			env[key] = value

	session = sessions[0]
	assert session.user is not None
	session_env = session.environment
	if "DISPLAY" in session_env:
		assert env.get("DISPLAY") == session_env["DISPLAY"]

	assert env.get("USER") == session.user
	assert session.user in env.get("HOME", "")
	assert env.get("SUDO_USER") == getuser()


@pytest.mark.linux
@pytest.mark.admin_permissions
def test_run_process_in_session_linux() -> None:
	sessions = [s for s in get_display_sessions() if s.user and s.user != "root"]
	if not sessions:
		pytest.skip("No display sessions found, might be running in a headless Linux environment")
	if not shutil.which("xrandr"):
		pytest.skip("xrandr not found, required for testing running process in session")

	proc = run_command(command=["gnome-text-editor"], session_id=sessions[0].id)
	print(proc.get_output_text())


@pytest.mark.macos
def test_run_process_in_session_macos() -> None:
	with pytest.raises(ProcessError, match="Parameter 'session_id' is only supported on Windows and Linux"):
		Process(command=["sleep", "1"], session_id="1")


@pytest.mark.windows
def test_process_integrity_level() -> None:
	from opsi.process import ProcessIntegrityLevel, get_process_integrity_level

	assert ProcessIntegrityLevel.from_sid("S-1-16-0") == ProcessIntegrityLevel.UNTRUSTED
	assert ProcessIntegrityLevel.from_sid("S-1-16-4096") == ProcessIntegrityLevel.LOW
	assert ProcessIntegrityLevel.from_sid("S-1-16-4352") == ProcessIntegrityLevel.MEDIUM_LOW
	assert ProcessIntegrityLevel.from_sid("S-1-16-8192") == ProcessIntegrityLevel.MEDIUM
	assert ProcessIntegrityLevel.from_sid("S-1-16-8448") == ProcessIntegrityLevel.MEDIUM_PLUS
	assert ProcessIntegrityLevel.from_sid("S-1-16-12288") == ProcessIntegrityLevel.HIGH
	assert ProcessIntegrityLevel.from_sid("S-1-16-16384") == ProcessIntegrityLevel.SYSTEM
	assert ProcessIntegrityLevel.from_sid("S-1-16-20480") == ProcessIntegrityLevel.PROTECTED_PROCESS
	assert ProcessIntegrityLevel.from_sid("S-1-16-28672") == ProcessIntegrityLevel.SECURE_PROCESS

	assert ProcessIntegrityLevel.from_int(-1) == ProcessIntegrityLevel.UNTRUSTED
	assert ProcessIntegrityLevel.from_int(0) == ProcessIntegrityLevel.UNTRUSTED
	assert ProcessIntegrityLevel.from_int(1000) == ProcessIntegrityLevel.UNTRUSTED
	assert ProcessIntegrityLevel.from_int(4096) == ProcessIntegrityLevel.LOW
	assert ProcessIntegrityLevel.from_int(33333) == ProcessIntegrityLevel.SECURE_PROCESS

	assert ProcessIntegrityLevel.UNTRUSTED < ProcessIntegrityLevel.LOW
	assert ProcessIntegrityLevel.PROTECTED_PROCESS < ProcessIntegrityLevel.SECURE_PROCESS

	process_level = get_process_integrity_level()
	assert isinstance(process_level, ProcessIntegrityLevel)
	assert process_level >= ProcessIntegrityLevel.UNTRUSTED


def _fake_kernel32(monkeypatch: pytest.MonkeyPatch, *, disable_success: int) -> Mock:
	"""Patch os.name and ctypes.windll to simulate a Windows environment with a mocked kernel32."""
	kernel32 = Mock()
	kernel32.Wow64DisableWow64FsRedirection.return_value = disable_success
	_patch_process_os_name(monkeypatch, "nt")
	monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel32), raising=False)
	return kernel32


def test_disable_file_system_redirection_is_noop_on_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
	_patch_process_os_name(monkeypatch, "posix")

	# Must not touch ctypes.windll (which does not exist on non-Windows platforms)
	with disable_file_system_redirection():
		pass


def test_disable_file_system_redirection_disables_and_reverts_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
	kernel32 = _fake_kernel32(monkeypatch, disable_success=1)

	with disable_file_system_redirection():
		kernel32.Wow64DisableWow64FsRedirection.assert_called_once()
		kernel32.Wow64RevertWow64FsRedirection.assert_not_called()

	kernel32.Wow64RevertWow64FsRedirection.assert_called_once()
	assert isinstance(kernel32.Wow64RevertWow64FsRedirection.call_args.args[0], ctypes.c_long)


def test_disable_file_system_redirection_reverts_on_exception(monkeypatch: pytest.MonkeyPatch) -> None:
	kernel32 = _fake_kernel32(monkeypatch, disable_success=1)

	with pytest.raises(RuntimeError, match="test error"), disable_file_system_redirection():
		raise RuntimeError("test error")

	kernel32.Wow64RevertWow64FsRedirection.assert_called_once()


def test_disable_file_system_redirection_skips_revert_if_disable_fails(monkeypatch: pytest.MonkeyPatch) -> None:
	kernel32 = _fake_kernel32(monkeypatch, disable_success=0)

	with disable_file_system_redirection():
		pass

	kernel32.Wow64DisableWow64FsRedirection.assert_called_once()
	kernel32.Wow64RevertWow64FsRedirection.assert_not_called()


PROGRESS_SCRIPT = (
	"import sys\n"
	"sys.stdout.buffer.write(b'copy 50%\\r')\n"
	"sys.stdout.buffer.flush()\n"
	"sys.stderr.buffer.write(b'ready\\n')\n"
	"sys.stderr.buffer.flush()\n"
	"sys.stdin.readline()\n"
	"sys.stdout.buffer.write(b'copy 51%\\rdone\\n')\n"
)
PROGRESS_OUTPUT = "copy 50%\rcopy 51%\rdone\n"


class _ChunkedRaw(RawIOBase):
	"""A raw stream that returns the given chunks one per read."""

	def __init__(self, chunks: list[bytes]) -> None:
		self._chunks = list(chunks)

	def readable(self) -> bool:
		return True

	def readinto(self, buffer: Any) -> int:
		if not self._chunks:
			return 0
		chunk = self._chunks.pop(0)
		size = min(len(buffer), len(chunk))
		buffer[:size] = chunk[:size]
		if size < len(chunk):
			self._chunks.insert(0, chunk[size:])
		return size


def _read_segments(chunks: list[bytes], max_size: int = 100_000) -> list[bytes]:
	pipe = cast("BufferedReader", BufferedReader(_ChunkedRaw(chunks)))
	segments: list[bytes] = []
	pending = b""
	while True:
		segment, pending = _read_segment(pipe, pending, max_size)
		if not segment:
			return segments
		segments.append(segment)


@pytest.mark.parametrize(
	("chunks", "max_size", "expected"),
	[
		([b"a\rb\nc\r\nd"], 100, [b"a\r", b"b\n", b"c\r\n", b"d"]),
		([b"abc\r\n", b"def\n"], 100, [b"abc\r\n", b"def\n"]),
		([b"abc\r", b"\ndef\n"], 100, [b"abc\r", b"\n", b"def\n"]),
		([b"50%\r", b"51%\r", b"done\n"], 100, [b"50%\r", b"51%\r", b"done\n"]),
		([b"ab", b"cd\n"], 100, [b"abcd\n"]),
		([b"\r"], 100, [b"\r"]),
		([b"abcdef"], 4, [b"abcd", b"ef"]),
		([b"abc\r\ndef"], 4, [b"abc\r", b"\n", b"def"]),
		([], 100, []),
	],
	ids=[
		"several-lines-in-one-chunk",
		"crlf-in-one-read",
		"crlf-split-across-reads",
		"progress-updates",
		"line-split-across-reads",
		"lone-cr-at-end",
		"max-size",
		"crlf-at-max-size",
		"no-data",
	],
)
def test_read_segment_returns_one_segment_per_call(chunks: list[bytes], max_size: int, expected: list[bytes]) -> None:
	assert _read_segments(chunks, max_size) == expected
	assert b"".join(expected) == b"".join(chunks)


def test_read_segment_returns_trailing_carriage_return_without_reading_more() -> None:
	raw = _ChunkedRaw([b"copy 50%\r", b"copy 51%\r"])
	pipe = cast("BufferedReader", BufferedReader(raw))

	segment, pending = _read_segment(pipe, b"", 100)

	assert (segment, pending) == (b"copy 50%\r", b"")
	assert raw._chunks == [b"copy 51%\r"]


def test_read_segment_with_clixml_filter_removes_header_and_extracts_error() -> None:
	clixml = (
		'<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04">'
		'<S S="Error">Write-Error "a &amp; b"_x000D__x000A_</S><S S="Error"> : a &amp; b_x000D__x000A_</S></Objs>\r\n'
	)
	data = b"#< CLIXML\r\n" + clixml.encode("utf-8") + b"plain\r\n"

	filtered = b"".join(_filter_clixml(segment, "utf-8") for segment in _read_segments([data]))

	assert filtered == b'Write-Error "a & b"\r\n : a & b\r\nplain\r\n'


def test_process_carriage_return_ends_line_makes_progress_readable_while_running() -> None:
	command = [sys.executable, "-u", "-c", PROGRESS_SCRIPT]

	with Process(command=command, close_stdin=False, carriage_return_ends_line=True) as proc:
		assert proc.read_stderr_text(timeout=10, truncate=False) == "ready\n"
		assert proc.read_stdout_text(timeout=10, truncate=False) == "copy 50%\r"
		assert proc.is_running()
		proc.write_text("go\n", close=True)

	assert proc.get_stdout_text() == PROGRESS_OUTPUT


def test_process_without_carriage_return_ends_line_waits_for_the_line_feed() -> None:
	command = [sys.executable, "-u", "-c", PROGRESS_SCRIPT]

	with Process(command=command, close_stdin=False) as proc:
		assert proc.read_stderr_text(timeout=10, truncate=False) == "ready\n"
		assert proc.read_stdout_text(timeout=0.2, truncate=False) == ""
		assert proc.is_running()
		proc.write_text("go\n", close=True)

	assert proc.get_stdout_text() == PROGRESS_OUTPUT


@pytest.mark.parametrize("carriage_return_ends_line", [False, True])
def test_process_output_is_the_same_with_and_without_carriage_return_ends_line(carriage_return_ends_line: bool) -> None:
	script = "import sys\nsys.stdout.buffer.write(b'a\\rb\\nc\\r\\nd')\n"

	with Process(command=[sys.executable, "-c", script], carriage_return_ends_line=carriage_return_ends_line) as proc:
		pass

	assert proc.get_stdout_text() == "a\rb\nc\r\nd"
