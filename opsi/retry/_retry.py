# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

import enum
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from math import inf, isfinite
from typing import TYPE_CHECKING, TypedDict, Unpack

from stamina import retry as _retry_decorator
from stamina import retry_context as _retry_context
from stamina._core import ExcOrBackoffHook, _RetryContextIterator
from stamina.instrumentation import RetryDetails, RetryHook, get_on_retry_hooks, set_on_retry_hooks

from opsi.logging import get_logger
from opsi.util.pattern import MappedStrEnum

if TYPE_CHECKING:
	from collections.abc import Callable

logger = get_logger("opsi")


"""
Retry helpers and predefined retry configurations.

This module wraps stamina retry primitives used across opsi and provides
shared retry presets for common retry scenarios.
"""


class RetryConfigType(MappedStrEnum):
	"""Predefined retry policies."""

	FILE_IO = "file_io"
	RUN_PROCESS = "run_process"
	HTTP = "http"

	_NAME = enum.nonmember("retry config type")


@dataclass(kw_only=True, slots=True, frozen=True)
class RetryConfig:
	"""
	Configuration for retry decorators and retry contexts.

	Attributes
	----------
	on : ExcOrBackoffHook, default: OSError
		Exception type(s) to retry on, or a hook callable that receives the exception
		and returns True to retry. The hook may instead return a float or
		datetime.timedelta as a custom backoff, bypassing the exponential backoff parameters.

	attempts : int | None, default: 5
		Total number of attempts including the initial one. None means unlimited.

	retry_timeout : float | None, default: None
		Budget in seconds for scheduling retries. Does not interrupt an operation.
		Set attempts=None without a timeout to explicitly retry indefinitely.

	delay : float, default: 0.1
		Seconds before the first retry and every retry with fixed backoff.

	max_delay : float | None, default: None
		Optional cap including jitter, not applied to custom hook delays.

	jitter : float, default: 0.0
		Maximum random jitter in seconds added to each backoff delay.

	backoff_factor : float, default: 1.0
		Multiplier for each successive delay. Use 2 for exponential backoff.

	Examples
	--------
	Reuse a policy that waits 2, 4, 5 and 5 seconds between five attempts::

		from pathlib import Path
		from opsi.retry import RetryConfig, retry

		file_retry = RetryConfig(on=PermissionError, attempts=5, delay=2, backoff_factor=2, max_delay=5)

		@retry(file_retry)
		def read_config(path: Path) -> str:
			return path.read_text(encoding="utf-8")
	"""

	on: ExcOrBackoffHook = OSError
	attempts: int | None = 5
	retry_timeout: float | None = None
	delay: float = 0.1
	max_delay: float | None = None
	jitter: float = 0.0
	backoff_factor: float = 1.0

	def __post_init__(self) -> None:
		if self.attempts is not None and (not isinstance(self.attempts, int) or self.attempts < 1):
			raise ValueError("attempts must be a positive integer or None")
		if not isfinite(self.delay) or self.delay < 0:
			raise ValueError("delay must be finite and non-negative")
		if self.max_delay is not None and (not isfinite(self.max_delay) or self.max_delay < self.delay):
			raise ValueError("max_delay must be finite and greater than or equal to delay")
		if not isfinite(self.jitter) or self.jitter < 0:
			raise ValueError("jitter must be finite and non-negative")
		if not isfinite(self.backoff_factor) or self.backoff_factor < 1:
			raise ValueError("backoff_factor must be finite and at least 1")
		if self.retry_timeout is not None:
			if not isfinite(self.retry_timeout) or self.retry_timeout <= 0:
				raise ValueError("retry_timeout must be finite and positive")
			if self.attempts != 1 and self.retry_timeout <= self.delay and isinstance(self.on, (type, tuple)):
				raise ValueError("retry_timeout must exceed delay to allow a retry")


NoRetry = RetryConfig(on=lambda exc: False, attempts=1)


class _RetryOptions(TypedDict, total=False):
	on: ExcOrBackoffHook
	attempts: int | None
	retry_timeout: float | None
	delay: float
	max_delay: float | None
	jitter: float
	backoff_factor: float


def _resolve_config(config: RetryConfig | None, options: _RetryOptions) -> RetryConfig:
	if config is None:
		return RetryConfig(**options)
	if options:
		raise TypeError("Pass either a RetryConfig or retry keyword arguments, not both")
	return config


def retry[**P, T](retry_config: RetryConfig | None = None, **options: Unpack[_RetryOptions]) -> Callable[[Callable[P, T]], Callable[P, T]]:
	"""
	Decorate a function with either a RetryConfig or inline options.

	Examples
	--------
	Retry once after 60 seconds if the file is not yet available.
	If the second attempt fails, the exception propagates to the caller::

		from pathlib import Path
		from opsi.retry import retry

		@retry(on=FileNotFoundError, attempts=2, delay=60)
		def read_report(path: Path) -> bytes:
			return path.read_bytes()
	"""
	config = _resolve_config(retry_config, options)
	return _retry_decorator(
		on=config.on,
		attempts=config.attempts,
		timeout=config.retry_timeout,
		wait_initial=config.delay,
		wait_max=config.max_delay if config.max_delay is not None else inf,
		wait_jitter=config.jitter,
		wait_exp_base=config.backoff_factor,
	)


def Retry(retry_config: RetryConfig | None = None, **options: Unpack[_RetryOptions]) -> _RetryContextIterator:
	"""
	Iterate retry attempts with either a RetryConfig or inline options.

	Examples
	--------
	Retry only the operations inside ``with attempt``. Stop scheduling retries
	when the next one would reach the ten-second budget::

		from pathlib import Path
		from opsi.retry import Retry

		for attempt in Retry(on=PermissionError, attempts=None, delay=1, retry_timeout=10):
			with attempt:
				content = Path("report.txt").read_text(encoding="utf-8")
		print(content)
	"""
	config = _resolve_config(retry_config, options)
	return _retry_context(
		on=config.on,
		attempts=config.attempts,
		timeout=config.retry_timeout,
		wait_initial=config.delay,
		wait_max=config.max_delay if config.max_delay is not None else inf,
		wait_jitter=config.jitter,
		wait_exp_base=config.backoff_factor,
	)


def _file_io_backoff_hook(exception: BaseException) -> bool:
	"""
	Return whether a file I/O exception should be retried.
	"""
	if isinstance(exception, OSError):
		winerror = getattr(exception, "winerror", None)
		# Windows REPARSE errors will persist
		return not winerror or not 4390 <= winerror <= 4394
	return False


def _run_process_backoff_hook(exception: BaseException) -> bool:
	"""
	Return whether a process execution exception should be retried.
	"""
	from opsi.process import ProcessError

	# TODO: Retry on FileNotFoundError on Windows?
	return not isinstance(exception, (ProcessError, FileNotFoundError, TimeoutError))


def http_retry_backoff(exception: BaseException, *, retry_non_idempotent: bool = False) -> bool | float:
	"""
	Retry transient requests errors, honoring Retry-After seconds and HTTP dates.

	Only known idempotent methods are retried unless retry_non_idempotent is set.
	Opt in only if replaying the entire operation is safe, including when the method is unknown.

	Examples
	--------
	Adapt the HTTP preset for a read-only search endpoint that uses POST::

		from dataclasses import replace
		from functools import partial
		import requests
		from opsi.retry import get_retry_config, http_retry_backoff, retry

		search_retry = replace(get_retry_config("http"), on=partial(http_retry_backoff, retry_non_idempotent=True))

		@retry(search_retry)
		def search(url: str, query: str) -> str:
			response = requests.post(url, json={"query": query}, timeout=10)
			response.raise_for_status()
			return response.text
	"""
	import requests

	if not isinstance(exception, requests.RequestException):
		return False
	request = exception.request
	if not retry_non_idempotent and (request is None or request.method not in {"GET", "HEAD", "PUT", "DELETE", "OPTIONS", "TRACE"}):
		return False
	if not isinstance(exception, requests.HTTPError):
		return isinstance(exception, (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError))
	response = exception.response
	if response is None or response.status_code not in (408, 429, 500, 502, 503, 504):
		return False
	value = response.headers.get("Retry-After", "").strip()
	if not value:
		return True
	if value.isascii() and value.isdecimal():
		return float(value)
	try:
		when = parsedate_to_datetime(value)
	except (ValueError, OverflowError):
		return True
	if when.tzinfo is None:
		when = when.replace(tzinfo=UTC)
	return max(0.0, (when - datetime.now(UTC)).total_seconds())


def get_retry_config(type: RetryConfigType | str = RetryConfigType.FILE_IO) -> RetryConfig:
	"""
	Return a predefined retry configuration.

	The HTTP preset retries idempotent requests on connection failures, timeouts,
	interrupted transfers and HTTP 408, 429, 500, 502, 503 and 504. Retry-After
	overrides exponential backoff but cannot exceed the remaining retry budget.

	Parameters
	----------
	type : RetryConfigType, default: RetryConfigType.FILE_IO
		Name of the retry configuration preset.

	Returns
	-------
	RetryConfig
		The requested retry configuration.

	Raises
	------
	ValueError
		If the retry configuration type is unknown.

	Examples
	--------
	Call ``raise_for_status()`` inside the decorated function so the HTTP
	preset can evaluate the status code and any Retry-After header::

		import requests
		from opsi.retry import RetryConfigType, get_retry_config, retry

		@retry(get_retry_config(RetryConfigType.HTTP))
		def download(url: str) -> bytes:
			response = requests.get(url, timeout=10)
			response.raise_for_status()
			return response.content
	"""
	type = RetryConfigType(type)
	if type == RetryConfigType.HTTP:
		return RetryConfig(on=http_retry_backoff, attempts=4, retry_timeout=300, delay=2, max_delay=60, jitter=1, backoff_factor=2)
	hook = _file_io_backoff_hook if type == RetryConfigType.FILE_IO else _run_process_backoff_hook
	return RetryConfig(on=hook, retry_timeout=45, max_delay=5, jitter=1, backoff_factor=2)


def logging_hook(details: RetryDetails) -> None:
	"""
	Log information about a scheduled retry.

	Parameters
	----------
	details : RetryDetails
		Retry metadata provided by stamina.
	"""
	logger.notice(
		"A retry has been scheduled: error=%r, retry_num=%d, wait_for=%0.2fs, waited_so_far=%0.2fs",
		details.caused_by,
		details.retry_num,
		details.wait_for,
		details.waited_so_far,
	)


def add_retry_hook(hook: RetryHook) -> None:
	"""
	Add a hook to be called after a retry has been scheduled.

	Parameters
	----------
	hook : RetryHook
		Hook to call after a retry has been scheduled. To deactivate instrumentation, pass an empty iterable to set_on_retry_hooks.
	"""
	current_hooks = get_on_retry_hooks()
	if hook in current_hooks:
		return  # Avoid adding the same hook multiple times
	set_on_retry_hooks(current_hooks + (hook,))


def get_retry_hooks() -> tuple[RetryHook, ...]:
	"""
	Return the currently registered retry hooks.

	Returns
	-------
	tuple[RetryHook, ...]
		Currently registered retry hooks.
	"""
	return get_on_retry_hooks()


def remove_retry_hook(hook: RetryHook) -> None:
	"""
	Remove a previously added retry hook.

	Parameters
	----------
	hook : RetryHook
		Hook to remove from the list of hooks called after a retry has been scheduled.
	"""
	current_hooks = get_on_retry_hooks()
	new_hooks = tuple(h for h in current_hooks if h != hook)
	if len(new_hooks) == len(current_hooks):
		return  # Hook was not found, no changes needed
	set_on_retry_hooks(new_hooks)


add_retry_hook(logging_hook)
