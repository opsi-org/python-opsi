# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import Mock, call, patch

import pytest
import requests

from opsi.retry import (
	NoRetry,
	Retry,
	RetryConfig,
	RetryConfigType,
	RetryDetails,
	add_retry_hook,
	get_retry_config,
	get_retry_hooks,
	http_retry_backoff,
	remove_retry_hook,
	retry,
)


def test_retry() -> None:
	attempts = 0
	for attempt in Retry(on=ValueError, attempts=4, delay=0):
		with attempt:
			attempts += 1
			if attempts == 3:
				break
			raise ValueError("Test error")

	assert attempts == 3


@pytest.mark.parametrize("config_attempts", [2, 1])
def test_retry_exhausted(config_attempts: int) -> None:
	attempts = 0
	with pytest.raises(ValueError, match="Test error"):
		for attempt in Retry(RetryConfig(on=ValueError, attempts=config_attempts, delay=0)):
			with attempt:
				attempts += 1
				raise ValueError("Test error")

	assert attempts == config_attempts


def test_retry_timeout_stops_before_server_delay() -> None:
	response = requests.Response()
	response.status_code = 503
	response.headers["Retry-After"] = "600"
	response.request = requests.Request("GET", "https://example.org").prepare()
	with patch("time.sleep") as sleep, pytest.raises(requests.HTTPError):
		for attempt in Retry(get_retry_config("http")):
			with attempt:
				response.raise_for_status()
	sleep.assert_not_called()


def test_no_retry() -> None:
	attempts = 0
	with pytest.raises(ValueError, match="Test error"):
		for attempt in Retry(NoRetry):
			with attempt:
				attempts += 1
				raise ValueError("Test error")

	assert attempts == 1


def test_retry_decorator() -> None:
	attempts = 0

	@retry(on=ValueError, attempts=4, delay=60)
	def test_func() -> str:
		"""Succeed on the third attempt."""
		nonlocal attempts
		attempts += 1
		if attempts == 3:
			return "Success"
		raise ValueError("Test error")

	with patch("time.sleep") as sleep:
		result = test_func()
	assert sleep.call_args_list == [call(60), call(60)]
	assert result == "Success"
	assert attempts == 3


def test_retry_exponential_delay_is_capped() -> None:
	with patch("time.sleep") as sleep, pytest.raises(OSError):
		for attempt in Retry(delay=2, backoff_factor=2, max_delay=5):
			with attempt:
				raise OSError
	assert sleep.call_args_list == [call(2), call(4), call(5), call(5)]


def test_retry_rejects_invalid_settings() -> None:
	with pytest.raises(ValueError, match="attempts"):
		RetryConfig(attempts=0)
	with pytest.raises(ValueError, match="max_delay"):
		retry(delay=60, max_delay=5)
	with pytest.raises(ValueError, match="retry_timeout"):
		Retry(delay=60, retry_timeout=45)
	with pytest.raises(ValueError, match="delay"):
		RetryConfig(delay=-1)
	with pytest.raises(ValueError, match="backoff_factor"):
		RetryConfig(backoff_factor=0.5)
	with pytest.raises(ValueError, match="jitter"):
		RetryConfig(jitter=-1)
	with pytest.raises(TypeError, match="not both"):
		retry(NoRetry, attempts=2)
	with pytest.raises(ValueError, match="invalid_type"):
		get_retry_config("invalid_type")


@pytest.mark.parametrize("preset", [RetryConfigType.FILE_IO, RetryConfigType.RUN_PROCESS])
def test_presets_retry_transient_io_errors(preset: RetryConfigType) -> None:
	operation = Mock(side_effect=[PermissionError(), "ok"])
	with patch("time.sleep"):
		assert retry(get_retry_config(preset))(operation)() == "ok"


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
def test_http_preset_honors_retry_after(status: int) -> None:
	response = requests.Response()
	response.status_code = status
	response.request = requests.Request("GET", "https://example.org").prepare()
	response.headers["Retry-After"] = "120"
	operation = Mock(side_effect=[requests.HTTPError(response=response), "ok"])
	with patch("time.sleep") as sleep:
		assert retry(get_retry_config("http"))(operation)() == "ok"
	sleep.assert_called_once_with(120)


def test_http_retry_after_date_and_invalid_header() -> None:
	response = requests.Response()
	response.request = requests.Request("GET", "https://example.org").prepare()
	response.status_code = 503
	error = requests.HTTPError(response=response)
	response.headers["Retry-After"] = format_datetime(datetime.now(UTC) + timedelta(seconds=90), usegmt=True)
	assert http_retry_backoff(error) == pytest.approx(90, abs=2)
	response.headers["Retry-After"] = "invalid"
	assert http_retry_backoff(error) is True


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_http_permanent_errors_are_not_retried(status: int) -> None:
	response = requests.Response()
	response.request = requests.Request("GET", "https://example.org").prepare()
	response.status_code = status
	assert http_retry_backoff(requests.HTTPError(response=response)) is False


@pytest.mark.parametrize("error", [requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError])
def test_http_transport_errors_require_idempotency(error: type[requests.RequestException]) -> None:
	assert http_retry_backoff(error(request=requests.Request("GET", "https://example.org").prepare())) is True
	post_error = error(request=requests.Request("POST", "https://example.org").prepare())
	assert http_retry_backoff(post_error) is False
	assert http_retry_backoff(post_error, retry_non_idempotent=True) is True


def test_retry_hook() -> None:
	hook_calls: list[RetryDetails] = []

	def test_hook(details: RetryDetails) -> None:
		hook_calls.append(details)

	for with_hook in True, False:
		hook_calls.clear()
		remove_retry_hook(test_hook)

		assert test_hook not in get_retry_hooks()
		if with_hook:
			add_retry_hook(test_hook)
			assert test_hook in get_retry_hooks()

		attempts = 0
		with pytest.raises(ValueError, match="Test error"):
			for attempt in Retry(on=ValueError, attempts=3, delay=0.1):
				with attempt:
					attempts += 1
					raise ValueError("Test error")

		assert attempts == 3
		if with_hook:
			assert len(hook_calls) == attempts - 1
			for details in hook_calls:
				assert details.caused_by.args[0] == "Test error"
				assert details.retry_num in (1, 2)
				assert details.wait_for >= 0.1
				assert details.waited_so_far >= 0.1 * (details.retry_num - 1)
