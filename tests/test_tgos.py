"""Tests for the authenticated TGOS HTTP contract."""

import json
import logging
import traceback
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote, quote_plus

import httpx
import pytest

from taigeotrans.providers.tgos import (
    TGOSClient,
    TGOSConfigurationError,
    TGOSRequestError,
    TGOSResponseError,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "tgos_queryaddr_exact_match.json"
FIXTURE_ADDRESS = "臺北市中山區行政里1鄰松江路469巷4號"


def _load_success_fixture() -> dict[str, object]:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _client_with_response(
    payload: object,
    address: str = FIXTURE_ADDRESS,
) -> TGOSClient:
    client = TGOSClient(app_id="test-app", api_key="test-key", max_retries=1)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["oAPPId"] == "test-app"
        assert request.url.params["oAPIKey"] == "test-key"
        assert request.url.params["oAddress"] == address
        assert request.url.params["oSRS"] == "EPSG:4326"
        return httpx.Response(200, json=payload, request=request)

    client._client = httpx.Client(transport=httpx.MockTransport(handler))
    return client


def test_geocode_uses_documented_parameters() -> None:
    client = _client_with_response(_load_success_fixture())

    try:
        lon, lat, matched_address, confidence = client.geocode_address(FIXTURE_ADDRESS)
    finally:
        client.close()

    assert lon == pytest.approx(121.53417880249)
    assert lat == pytest.approx(25.066292181482446)
    assert matched_address == FIXTURE_ADDRESS
    assert confidence == 1.0


def test_geocode_retries_server_error_then_succeeds() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            return httpx.Response(503, request=request)
        return httpx.Response(200, json=_load_success_fixture(), request=request)

    client = TGOSClient(
        app_id="test-app",
        api_key="test-key",
        max_retries=3,
        retry_delay=0,
    )
    client._client = httpx.Client(transport=httpx.MockTransport(handler))

    try:
        result = client.geocode_address(FIXTURE_ADDRESS)
    finally:
        client.close()

    assert calls == 3
    assert result[0] == pytest.approx(121.53417880249)


def test_geocode_retries_timeout_then_raises_request_error() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("simulated timeout", request=request)

    client = TGOSClient(
        app_id="test-app",
        api_key="test-key",
        max_retries=2,
        retry_delay=0,
    )
    client._client = httpx.Client(transport=httpx.MockTransport(handler))

    try:
        with pytest.raises(TGOSRequestError, match="after 2 attempts"):
            client.geocode_address(FIXTURE_ADDRESS)
    finally:
        client.close()

    assert calls == 2


def test_geocode_does_not_retry_client_error() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400, json={"error": "bad request"}, request=request)

    client = TGOSClient(
        app_id="test-app",
        api_key="test-key",
        max_retries=3,
        retry_delay=0,
    )
    client._client = httpx.Client(transport=httpx.MockTransport(handler))

    try:
        with pytest.raises(TGOSRequestError, match="HTTP 400"):
            client.geocode_address(FIXTURE_ADDRESS)
    finally:
        client.close()

    assert calls == 1


def test_geocode_rejects_invalid_json_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=(
                '<?xml version="1.0" encoding="utf-8"?>'
                '<string xmlns="http://tempuri.org/">'
                "認證授權失敗:應用程式 IP 不正確"
                "</string>"
            ),
            request=request,
        )

    client = TGOSClient(app_id="test-app", api_key="test-key", max_retries=1)
    client._client = httpx.Client(transport=httpx.MockTransport(handler))

    try:
        with pytest.raises(TGOSResponseError, match="invalid JSON"):
            client.geocode_address(FIXTURE_ADDRESS)
    finally:
        client.close()


def test_geocode_returns_empty_result_when_address_is_not_found() -> None:
    client = _client_with_response({"Info": [], "AddressList": []}, address="不存在的地址")
    try:
        result = client.geocode_address("不存在的地址")
    finally:
        client.close()

    assert result == (None, None, None, 0.0)


def test_geocode_rejects_missing_credentials() -> None:
    with pytest.raises(TGOSConfigurationError):
        TGOSClient().geocode_address("臺北市信義區市府路1號")


def test_geocode_rejects_unrecognized_response() -> None:
    client = _client_with_response(
        {"Info": []},
        address="臺北市信義區市府路1號",
    )
    try:
        with pytest.raises(TGOSResponseError):
            client.geocode_address("臺北市信義區市府路1號")
    finally:
        client.close()


def test_credentials_stay_out_of_http_client_logs(caplog: pytest.LogCaptureFixture) -> None:
    client = _client_with_response(_load_success_fixture())

    with caplog.at_level(logging.DEBUG):
        client.geocode_address(FIXTURE_ADDRESS)
    client.close()

    assert "HTTP Request: GET" in caplog.text
    assert "test-app" not in caplog.text
    assert "test-key" not in caplog.text


def _status(status_code: int, **headers: str) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(status_code, headers=headers, request=request)


def _raise(error: type[Exception]) -> Callable[[httpx.Request], httpx.Response]:
    """Fail the way a proxy or transport can: with the full request URL in the message."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise error(f"connection failed for url {request.url}")

    return handler


@pytest.mark.parametrize(
    ("handler", "reason"),
    [
        (_status(403), "HTTP 403"),
        (_status(500), "HTTP 500"),
        (_raise(httpx.ConnectError), "ConnectError"),
        (_raise(httpx.ReadTimeout), "ReadTimeout"),
        (_raise(httpx.ProxyError), "ProxyError"),
        (_raise(httpx.TooManyRedirects), "TooManyRedirects"),
        (_raise(httpx.InvalidURL), "InvalidURL"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
@pytest.mark.parametrize("method", ["geocode_address", "geocode_candidates"])
def test_credentials_stay_out_of_errors_and_their_logs(
    method: str,
    handler: Callable[[httpx.Request], httpx.Response],
    reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    app_id, api_key = "secret-app-id", "secret api+key/="
    client = TGOSClient(app_id=app_id, api_key=api_key, max_retries=2, retry_delay=0)
    client._client = httpx.Client(transport=httpx.MockTransport(handler))

    with caplog.at_level(logging.DEBUG), pytest.raises(TGOSRequestError, match=reason) as error:
        getattr(client, method)(FIXTURE_ADDRESS)
    logging.getLogger("application").error("geocoding failed", exc_info=error.value)
    client.close()

    output = "".join(traceback.format_exception(error.value)) + caplog.text
    for secret in (app_id, api_key, quote(api_key), quote(api_key, safe=""), quote_plus(api_key)):
        assert secret not in output
    assert error.value.__cause__ is None
    assert error.value.__context__ is None


@pytest.mark.parametrize(
    "location",
    [
        "/moved?oAPPId=secret-id&oAPIKey=secret%2Bkey&oSRS=EPSG%3A4326",
        "/moved?oappid=secret-id&oapikey=secret-key&oSRS=EPSG%3A4326",
        "/login?ReturnUrl=%2Fq%3FoAPPId%3Dsecret-id%26oAPIKey%3Dsecret%252Bkey%26oSRS%3DEPSG&x=1",
    ],
)
def test_credentials_in_a_redirect_stay_out_of_httpcore_logs(
    location: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        # httpcore logs the headers of every response in this form.
        logging.getLogger("httpcore.http11").debug(
            "receive_response_headers.complete return_value=%r",
            (b"HTTP/1.1", 302, b"Found", [(b"Location", location.encode())]),
        )

    assert "secret" not in caplog.text
    assert caplog.text.count("REDACTED") == 2
    assert "oSRS" in caplog.text


def test_credential_filter_leaves_other_log_records_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    other = logging.getLogger("httpx")

    with caplog.at_level(logging.DEBUG):
        other.info("HTTP Request: %s %s", "GET", "https://example.test/?key=value")
    record = caplog.records[-1]
    assert (record.msg, record.args) == (
        "HTTP Request: %s %s",
        ("GET", "https://example.test/?key=value"),
    )

    # logging reports a badly formatted call itself; the filter must not raise in the caller.
    broken = logging.LogRecord("httpx", logging.INFO, __file__, 1, "%d items", ("two",), None)
    assert all(rule.filter(broken) for rule in other.filters if isinstance(rule, logging.Filter))
