"""Authenticated REST client for the Kohler Konnect cloud API: every product's reads.

Wraps :class:`~.auth.KohlerAuth` with the headers every call needs and token refresh,
and turns both of Kohler's error channels into exceptions: the HTTP status, and a
``statusCode`` inside the body (``900`` offline, ``901``/``902`` running, the rest in
``const.STATUS_MESSAGES``). An HTTP 200 can still have done nothing; see
`docs/protocol/platform.md` §2.1.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
import urllib.parse
import uuid
from email.utils import parsedate_to_datetime
from typing import Any

import aiohttp

from .auth import AuthError, KohlerAuth
from .const import (
    API_BASE,
    APIM_SUBSCRIPTION_KEY,
    CUSTOMER_DEVICE,
    CUSTOMER_EXPERIENCE,
    CUSTOMER_HOME_DEVICE,
    EVO_FIRMWARE,
    EVO_USAGE,
    FAUCET_CONFIGURATION,
    FAUCET_EXPERIENCE,
    FAUCET_FIRMWARE,
    FAUCET_SKUS,
    FAUCET_STATE,
    FAUCET_USAGE,
    GCS_ABOUT,
    GCS_ADVANCE_STATE,
    GCS_CONFIGURATION,
    GCS_DIAGNOSTICS,
    GCS_FIRMWARE,
    GCS_GATEWAY_FIRMWARE,
    GCS_PRESETS,
    GCS_STATE,
    GCS_USAGE,
    HUB_CONFIGURATION,
    HUB_DIAGNOSTICS,
    HUB_DIAGNOSTICS_ACTIVE,
    HUB_EXPERIENCES,
    HUB_FAVORITES,
    HUB_FIRMWARE,
    HUB_STATE,
    MOBILE_SETTINGS,
    NUMI_FIRMWARE,
    PUREWASH_FIRMWARE,
    SFC_FIRMWARE,
    SKU_GCS,
    SKU_HUB,
    STATUS_DEVICE_OFFLINE,
    STATUS_DEVICE_RUNNING,
    STATUS_DEVICE_RUNNING_ALT,
    STATUS_MESSAGES,
    TOILET_USAGE,
)
from .products import FAUCET, PRODUCT_KINDS, ProductKind

_LOGGER = logging.getLogger(__name__)

#: The id segment of a device-management path, up to the next `/` or `?`. Keyed off the
#: endpoint prefix, since ids (`gcs-…`, `hub-…`, bare GUIDs) have no single shape.
_ID_IN_PATH = re.compile(
    r"/((?:gcs|hub|faucet|customer|sfc|numi|blade|evo|ibh)-[a-z-]*/(?:[a-z]+/)?)[^/?]+",
    re.IGNORECASE,
)
#: The firmware family puts the id after a bare product name instead —
#: `/platform/api/v1/firmware/gcs/gateway/<id>?releasetarget=Public`.
_ID_IN_FIRMWARE_PATH = re.compile(
    r"(/firmware/(?:gcs|hub|sensate|sfc|numi|blade|evo)/(?:gateway/)?)[^/?]+",
    re.IGNORECASE,
)
#: The faucet preset list takes its id as a query parameter, and unregistering the stream's
#: identity puts the tenant and the identity after `mobile/settings`.
_ID_IN_QUERY = re.compile(r"(DeviceIds=)[^&]+", re.IGNORECASE)
_ID_IN_MOBILE_PATH = re.compile(r"(/mobile/settings/)[^?]+", re.IGNORECASE)
#: The account record's update names the home after the tenant:
#: `customer-device/<tenant>/<home>/device`.
_HOME_IN_PATH = re.compile(
    r"(/customer-device/[^/?]+/)[^/?]+(?=/device)", re.IGNORECASE
)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)


def status_code(payload: Any) -> str | None:
    """Kohler's in-body ``statusCode`` as text, or None when the body has none.

    Compared as a string: Konnect models it as one, and an int comparison misses ``"900"``.
    """
    raw = payload.get("statusCode") if isinstance(payload, dict) else None
    if raw is None or isinstance(raw, bool):
        return None
    return str(raw).strip() or None


def _retry_after(status: int, header: str | None) -> float | None:
    """Seconds Kohler asked a throttled client to wait (``Retry-After`` on a 429 or 503)."""
    if status not in (429, 503) or not header:
        return None
    try:
        seconds = float(header)
    except ValueError:
        pass
    else:
        # `float` also reads "inf" and "nan", which no wait can be.
        return max(0.0, seconds) if math.isfinite(seconds) else None
    try:
        return max(0.0, parsedate_to_datetime(header).timestamp() - time.time())
    except (TypeError, ValueError, OverflowError):
        return None


class KohlerError(Exception):
    """A Kohler API call failed."""

    def __init__(
        self,
        message: str,
        payload: Any = None,
        status: int | None = None,
        *,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.payload = payload
        #: HTTP status when this came from a response, else None. Lets a caller tell, say,
        #: a 404 on a collection endpoint ("empty") from a failure.
        self.status = status
        #: Seconds to wait before asking again, when Kohler throttled the request.
        self.retry_after = retry_after

    @property
    def code(self) -> str | None:
        """Kohler's in-body ``statusCode``, such as ``"906"``, when the reply carried one."""
        return status_code(self.payload)

    @property
    def rejected(self) -> bool:
        """True when Kohler refused the request, rather than failing to answer it.

        A run of these is worth telling the owner about — the device left the account, or
        the API moved. Outages, throttling and an expired token fix themselves.
        """
        return (
            self.status is not None
            and 400 <= self.status < 500
            and self.status not in (401, 408, 429)
        )


class UnexpectedResponse(KohlerError):
    """Kohler answered with something this integration cannot read."""

    @property
    def rejected(self) -> bool:
        return True


class DeviceOffline(KohlerError):
    """The device is powered off or has lost its cloud link (statusCode 900).

    Expected and transient — surface it gently rather than as a failure.
    """


class DeviceRunning(KohlerError):
    """The device is running and refuses the change (statusCode 902, or 901).

    For example editing a HUB favorite; see :mod:`.hub`.
    """


class Device:
    """One device on the account."""

    def __init__(self, raw: dict[str, Any]) -> None:
        self.raw = raw
        self.device_id: str = raw.get("deviceId") or raw.get("deviceid") or ""
        self.sku: str = raw.get("sku") or ""
        self.name: str = raw.get("logicalName") or raw.get("name") or self.device_id
        self.serial_number: str | None = raw.get("serialNumber")

    @property
    def is_faucet(self) -> bool:
        """A Sensate or Setra faucet."""
        return self.sku.upper() in FAUCET_SKUS

    def __repr__(self) -> str:
        return f"<Device {self.sku} {self.device_id} {self.name!r}>"


class Customer:
    """The account record, which also holds the device list and display units.

    Devices are nested under ``customerHome[].devices[]`` (singular key).
    """

    def __init__(self, raw: dict[str, Any]) -> None:
        self.raw = raw
        # "Fahrenheit" or "Celsius": a display preference only, never the wire unit. REST
        # and the GCS valve report °C, and HUB favorites carry °F, whatever this says; it
        # decides only how a value typed in the account's unit is converted.
        self.temperature_unit: str = raw.get("temperatureUnit") or "Fahrenheit"
        self.water_units: str = raw.get("waterUnits") or "Standard"
        self.devices: list[Device] = [
            Device(device)
            for home in _as_list(raw.get("customerHome") or raw.get("homes"))
            if isinstance(home, dict)
            for device in _as_list(home.get("devices"))
            if isinstance(device, dict)
        ]

    def record(self, device_id: str) -> tuple[str, dict[str, Any]] | None:
        """The home id and the account's record of one device, or None if it isn't listed."""
        for home in _as_list(self.raw.get("customerHome")):
            if not isinstance(home, dict) or not isinstance(home.get("homeId"), str):
                continue
            for device in _as_list(home.get("devices")):
                if isinstance(device, dict) and device.get("deviceId") == device_id:
                    return home["homeId"], device
        return None

    def device(self, sku: str) -> Device | None:
        """The first device with the given SKU, or None."""
        return next((d for d in self.devices if d.sku == sku), None)

    def devices_of(self, sku: str) -> list[Device]:
        """Every device with the given SKU."""
        return [d for d in self.devices if d.sku == sku]

    @property
    def gcs_devices(self) -> list[Device]:
        """Anthem digital valves on the account."""
        return self.devices_of(SKU_GCS)

    @property
    def hub_devices(self) -> list[Device]:
        """Anthem Plus system controllers on the account."""
        return self.devices_of(SKU_HUB)

    def product_devices(self, kind: ProductKind) -> list[Device]:
        """Every device of one product beyond the Anthem shower (`products.py`)."""
        return [d for d in self.devices if kind.owns(d.sku)]

    @property
    def faucet_devices(self) -> list[Device]:
        """Sensate and Setra faucets on the account."""
        return self.product_devices(FAUCET)

    @property
    def has_gcs(self) -> bool:
        """Whether the account has at least one Anthem digital valve."""
        return bool(self.gcs_devices)

    @property
    def has_hub(self) -> bool:
        """Whether the account has at least one Anthem Plus controller."""
        return bool(self.hub_devices)

    @property
    def has_faucet(self) -> bool:
        """Whether the account has at least one Sensate or Setra faucet."""
        return bool(self.faucet_devices)

    @property
    def other_devices(self) -> list[Device]:
        """Devices this integration does not support (DTV+, Moxie, Verdera, PerfectFill, Aquifer, …).

        They share the account and must be ignored, not treated as malformed devices.
        """
        return [
            d
            for d in self.devices
            if d.sku not in (SKU_GCS, SKU_HUB)
            and not any(kind.owns(d.sku) for kind in PRODUCT_KINDS)
        ]

    @property
    def supported_devices(self) -> list[Device]:
        """Every device this integration can drive."""
        return [
            *self.gcs_devices,
            *self.hub_devices,
            *(d for kind in PRODUCT_KINDS for d in self.product_devices(kind)),
        ]

    def describe(self) -> str:
        """A short human summary of what was found, for logs and the config flow.

        A GCS and a HUB are counted separately even when they are one physical shower
        (`docs/protocol/gcs_valve.md` §1).
        """
        parts = []
        if self.has_gcs:
            parts.append(f"{len(self.gcs_devices)} Anthem valve(s)")
        if self.has_hub:
            parts.append(f"{len(self.hub_devices)} Anthem Plus controller(s)")
        for kind in PRODUCT_KINDS:
            if devices := self.product_devices(kind):
                parts.append(f"{len(devices)} {kind.noun}(s)")
        if not parts:
            return "no supported Kohler devices found on this account"
        summary = (
            ", ".join(parts[:-1]) + (" and " if len(parts) > 1 else "") + parts[-1]
        )
        if self.other_devices:
            skus = ", ".join(sorted({d.sku or "no SKU" for d in self.other_devices}))
            summary += f" (ignoring other Kohler devices: {skus})"
        return summary


def _app_date(iso: str) -> str:
    """A `yyyy-MM-dd` date as the Konnect app sends it to the usage reads: `MM-dd-yyyy`."""
    year, month, day = iso.split("-")
    return f"{month}-{day}-{year}"


class KohlerClient:
    """Authenticated access to the Kohler Konnect cloud API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        auth: KohlerAuth,
        tenant_id: str | None = None,
    ) -> None:
        self._session = session
        self._auth = auth
        self._tenant_id = tenant_id

    @property
    def auth(self) -> KohlerAuth:
        """The underlying auth handler, for persisting a rotated refresh token."""
        return self._auth

    @property
    def tenant_id(self) -> str | None:
        """The account id every device call is keyed on."""
        return self._tenant_id or self._auth.tenant_id

    async def async_tenant_id(self) -> str:
        """The account id, signing in for it first if nothing has yet.

        A client given no stored id learns it from the first access token. Calls whose
        path or body carry the id ask here, so they work as the first call too.
        """
        if not self.tenant_id:
            await self._auth.async_get_access_token()
        if not (tenant_id := self.tenant_id):
            raise AuthError("No tenant id available; sign in first.")
        return tenant_id

    async def async_request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        allow_retry: bool = True,
    ) -> Any:
        """Make an authenticated request, refreshing the token once on a 401.

        Returns the parsed JSON, the raw text if the body is not JSON, or None if empty.
        Raises `KohlerError` (see `_raise_for_payload`) or an `AuthError` from sign-in.
        """
        token = await self._auth.async_get_access_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Ocp-Apim-Subscription-Key": APIM_SUBSCRIPTION_KEY,
            "Accept": "application/json",
        }
        if json_body is not None:
            headers["Content-Type"] = "application/json"

        try:
            async with self._session.request(
                method,
                f"{API_BASE}{path}",
                json=json_body,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                # `errors="replace"`: a non-UTF-8 body (a gateway's error page) must not
                # raise `UnicodeDecodeError` past callers' `except KohlerError`.
                text = await resp.text(errors="replace")
                status = resp.status
                retry_after = _retry_after(status, resp.headers.get("Retry-After"))
        except (aiohttp.ClientError, TimeoutError) as err:
            # `TimeoutError` too: aiohttp raises it bare when `REQUEST_TIMEOUT` runs out,
            # and it is not a `ClientError`.
            raise KohlerError(
                f"Network error calling {self.safe_path(path)}: "
                f"{str(err) or type(err).__name__}"
            ) from err

        # A 401 usually means the access token aged out mid-flight: retry once with a new
        # one. Retrying more would mask a real auth failure.
        if status == 401 and allow_retry:
            # INFO, not DEBUG: it is rare, and the only thing here that can make one call
            # take seconds, so a slow call should be explainable from default logs.
            _LOGGER.info(
                "401 from %s — the access token aged out mid-request; refreshing it and "
                "retrying once. Expect this call to take a few seconds longer than usual",
                self.safe_path(path),
            )
            # Never `async_refresh` directly: the refresh must stay serialised (see
            # `KohlerAuth.async_get_access_token`). Naming the refused token lets parallel
            # 401s share one refresh.
            self._auth.invalidate_access_token(token)
            await self._auth.async_get_access_token()
            return await self.async_request(
                method, path, json_body=json_body, allow_retry=False
            )

        payload: Any = None
        if text:
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                payload = text

        # REST debug log, off by default: every call with its full response body, to see
        # fields the integration does not read. See `docs/mqtt/capture_runbook.md`, "The
        # REST debug logger". ⚠️ The body must go through `_redact_payload`:
        # `mobile/settings` returns the IoT Hub SAS password.
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "API %s %s -> %s %s",
                method,
                self.safe_path(path),
                status,
                _redact_payload(payload),
            )

        self._raise_for_payload(
            status, path, payload, retry_after=retry_after, tenant_id=self.tenant_id
        )
        return payload

    @staticmethod
    def safe_path(path: str) -> str:
        """An endpoint path with its device or tenant id replaced by `<id>`.

        ⚠️ Use it for every path that reaches a log, exception or service response: a
        Kohler device id is a cloud address (`docs/protocol/platform.md` §2.2). Write
        endpoints carry the id in the body, so their paths pass through unchanged.
        """
        path = _ID_IN_FIRMWARE_PATH.sub(r"\1<id>", _ID_IN_PATH.sub(r"/\1<id>", path))
        path = _HOME_IN_PATH.sub(r"\1<id>", path)
        return _ID_IN_MOBILE_PATH.sub(r"\1<id>", _ID_IN_QUERY.sub(r"\1<id>", path))

    @staticmethod
    def _raise_for_payload(
        status: int,
        path: str,
        payload: Any,
        *,
        retry_after: float | None = None,
        tenant_id: str | None = None,
    ) -> None:
        """Translate Kohler's HTTP status and in-body ``statusCode`` into exceptions.

        Raises `DeviceOffline`, `DeviceRunning` or `KohlerError`. ``tenant_id`` is masked
        in any body quoted in the message: Kohler's error text can echo the account id, and
        these messages reach logs and the UI.
        """
        inner = status_code(payload)
        if inner == STATUS_DEVICE_OFFLINE:
            raise DeviceOffline(
                "The Kohler device is offline. Check that it is powered on and "
                "connected to Wi-Fi.",
                payload,
            )
        if inner in (STATUS_DEVICE_RUNNING, STATUS_DEVICE_RUNNING_ALT):
            raise DeviceRunning(
                "The device is running, so this change was rejected. Stop it first, "
                "then try again.",
                payload,
            )
        if status >= 400:
            # A code from the app's own table says why; Kohler's `message` is usually just
            # "Something went wrong".
            meaning = STATUS_MESSAGES.get(inner or "")
            if meaning is not None:
                raise KohlerError(
                    f"{KohlerClient.safe_path(path)} was refused: {meaning} "
                    f"(statusCode {inner})",
                    payload,
                    status,
                    retry_after=retry_after,
                )
            detail = payload if isinstance(payload, str) else repr(payload)
            if tenant_id:
                detail = detail.replace(tenant_id, "<account>")
            raise KohlerError(
                f"{KohlerClient.safe_path(path)} failed with HTTP {status}: {detail}",
                payload,
                status,
                retry_after=retry_after,
            )

    # ------------------------------------------------------------------ #
    # Reads
    # ------------------------------------------------------------------ #
    async def async_get_customer(self) -> Customer:
        """Read the account: its devices and display units."""
        tenant_id = await self.async_tenant_id()
        payload = await self.async_request(
            "GET", CUSTOMER_DEVICE.format(tenant_id=tenant_id)
        )
        if not isinstance(payload, dict):
            raise KohlerError("Unexpected customer-device response", payload)
        return Customer(payload)

    async def async_update_account_device(
        self, home_id: str, body: dict[str, Any]
    ) -> Any:
        """Update the account's record of one device, in the home it sits in."""
        tenant_id = await self.async_tenant_id()
        return await self.async_request(
            "PATCH",
            CUSTOMER_HOME_DEVICE.format(tenant_id=tenant_id, home_id=home_id),
            json_body=body,
        )

    async def async_register_mobile_device(
        self, mobile_device_id: str | None = None
    ) -> dict[str, Any]:
        """Register a mobile client and return its Azure IoT Hub credentials.

        Returns the settings with ``ioTHub`` (host), ``deviceId`` (the MQTT client id),
        ``username`` and ``password`` (a short-lived SAS token); raises
        `UnexpectedResponse` if any is missing. ⚠️ Never persist or log these; fetch them
        on every connect.

        ``mobile_device_id`` is the identity, not a credential: persist and reuse it, or
        each connect registers another "phone" on the account. See
        `docs/protocol/platform.md` §4.1.
        """
        tenant_id = await self.async_tenant_id()
        device_id = mobile_device_id or uuid.uuid4().hex[:16]
        payload = {
            "tenantId": tenant_id,
            "mobileDeviceId": device_id,
            "username": "HomeAssistant",
            "os": "Android",
            "devicePlatform": "FirebaseCloudMessagingV1",
            "deviceHandle": f"ha_{device_id}",
            "tags": ["FirmwareUpdate"],
        }
        data = await self.async_request("POST", MOBILE_SETTINGS, json_body=payload)
        settings = data.get("ioTHubSettings") if isinstance(data, dict) else None
        if not isinstance(settings, dict) or not settings.get("ioTHub"):
            raise UnexpectedResponse("Kohler returned no IoT Hub settings", data)
        # Every field the stream connects with, so a gap raises a `KohlerError` here rather
        # than a `KeyError` there. Named, never quoted: the password is a live credential.
        missing = [
            key
            for key in ("deviceId", "username", "password")
            if not isinstance(settings.get(key), str) or not settings[key]
        ]
        if missing:
            raise UnexpectedResponse(
                f"Kohler's IoT Hub settings had no {', '.join(missing)}"
            )
        return settings

    async def async_unregister_mobile_device(self, mobile_device_id: str) -> None:
        """Remove a registration made by `async_register_mobile_device` from the account.

        As the Konnect app does on sign-out. Called when the config entry is deleted, so no
        phantom "phone" stays on the account.
        """
        tenant_id = await self.async_tenant_id()
        await self.async_request(
            "DELETE", f"{MOBILE_SETTINGS}/{tenant_id}/{mobile_device_id}"
        )

    async def async_get_gcs_state(self, device_id: str) -> Any:
        """Live valve state: both zone words' fields, warmup, and the active preset.

        Seeds every valve entity at setup and on each MQTT reconnect. Partly cached on
        Kohler's side; the valve's own MQTT push is authoritative.
        """
        return await self.async_request("GET", GCS_STATE.format(device_id=device_id))

    async def async_get_gcs_settings(self, device_id: str) -> dict[str, Any]:
        """The valve's own ``setting`` block from ``gcsadvancestate``, or ``{}``.

        The outlet topology source, with or without a controller; not
        ``gcs-configuration`` (`docs/protocol/gcs_valve.md` §1).
        """
        payload = await self.async_request(
            "GET", GCS_ADVANCE_STATE.format(device_id=device_id)
        )
        if not isinstance(payload, dict):
            return {}
        return payload.get("setting") or {}

    async def async_get_usage(
        self,
        device_id: str,
        *,
        from_date: str,
        to_date: str,
        interval: str = "MONTH",
        product: str = "gcs",
    ) -> dict[str, Any]:
        """Per-period water usage: the series behind the Konnect app's chart.

        ``from_date``/``to_date`` are ``yyyy-MM-dd``; ``interval`` is ``DAY`` or ``MONTH``
        (the query keys are PascalCase, unlike every other endpoint). ``volume`` comes back
        in litres whatever the account unit; convert with `usage.usage_volume_gallons`. See
        `docs/protocol/platform.md` §6.

        ``product`` names the read: ``gcs`` (valves), ``faucet``, ``numi``, ``blade`` or
        ``evo``; `usage.usage_series` reads any of their replies. Valves and faucets take
        these dates and intervals as they are (live). The others are sent what the app's
        screen that shows each one's water sends, with ``Day``/``Month`` intervals: for a
        toilet, dates year first (`numi_purewash.md` §6.1); for an EvoCycle, ``MM-dd-yyyy``
        dates and a ``TimeZone`` of ``UTC``, which every US phone sends (`evocycle.md`
        §2.1).

        Returns ``{}`` rather than raising when the read fails: this feeds a diagnostic
        sensor and must not fail a working setup.
        """
        if product in ("gcs", "faucet"):
            template = FAUCET_USAGE if product == "faucet" else GCS_USAGE
            query = f"FromDate={from_date}&ToDate={to_date}&Interval={interval}"
        elif product == "evo":
            template = EVO_USAGE
            query = (
                f"FromDate={_app_date(from_date)}&ToDate={_app_date(to_date)}"
                f"&Interval={interval.capitalize()}&TimeZone=UTC"
            )
        else:
            template = TOILET_USAGE
            query = (
                f"FromDate={from_date}&ToDate={to_date}"
                f"&Interval={interval.capitalize()}"
            )
        path = f"{template.format(device_id=device_id, segment=product)}?{query}"
        try:
            payload = await self.async_request("GET", path)
        except KohlerError as err:
            _LOGGER.debug("Could not read %s: %s", self.safe_path(path), err)
            return {}
        return payload if isinstance(payload, dict) else {}

    # ------------------------------------------------------------------ #
    # Faucet reads (SKU SEN / SET)
    # ------------------------------------------------------------------ #
    async def async_get_faucet_state(self, device_id: str) -> dict[str, Any]:
        """Live faucet state: `{connectionState, lastConnected, sku, state: {...}}`.

        Raises rather than returning `{}`, so an unreadable answer shows as a failed
        refresh, not as an empty faucet.
        """
        payload = await self.async_request(
            "GET", FAUCET_STATE.format(device_id=device_id)
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("state"), dict):
            raise UnexpectedResponse("Kohler's faucet state has no 'state' object")
        return payload

    async def async_get_faucet_configuration(self, device_id: str) -> dict[str, Any]:
        """The faucet's configuration: `configuration.about` and `leakDetectionHistory`."""
        payload = await self.async_request(
            "GET", FAUCET_CONFIGURATION.format(device_id=device_id)
        )
        if not isinstance(payload, dict):
            raise UnexpectedResponse("Unexpected faucet configuration from Kohler")
        return payload

    async def async_get_faucet_presets(self, device_id: str) -> Any:
        """One faucet's presets, the list the Konnect app's faucet screen reads."""
        query = urllib.parse.urlencode({"DeviceIds": device_id})
        return await self.async_request("GET", f"{FAUCET_EXPERIENCE}?{query}")

    async def async_get_customer_experience(self) -> Any:
        """Every preset on the account, for every device on it."""
        tenant_id = await self.async_tenant_id()
        return await self.async_request(
            "GET", CUSTOMER_EXPERIENCE.format(tenant_id=tenant_id)
        )

    async def async_get_faucet_firmware(self, device_id: str) -> Any:
        """Kohler's answer to "is there newer firmware for this faucet?"."""
        return await self.async_request(
            "GET", FAUCET_FIRMWARE.format(device_id=device_id)
        )

    async def async_get_gcs_configuration(self, device_id: str) -> dict[str, Any]:
        """Read the valve's configuration record, for its firmware versions.

        Not the outlet topology source (that is `async_get_gcs_settings`): its structural
        fields are null on a controller-attached valve, and nothing here depends on them
        (`docs/protocol/gcs_valve.md` §1, §2).

        Raises `KohlerError` on failure; returns ``{}`` for a reply that is not an object.
        """
        payload = await self.async_request(
            "GET", GCS_CONFIGURATION.format(device_id=device_id)
        )
        return payload if isinstance(payload, dict) else {}

    async def async_get_hub_state(self, device_id: str) -> dict[str, Any]:
        """Live HUB status: per-zone shower, steam, music, light."""
        return await self.async_request("GET", HUB_STATE.format(device_id=device_id))

    async def async_get_gcs_presets(self, device_id: str) -> dict[str, Any]:
        """The valve's stored presets, as ``gcsPresetExperienceDetails[]``.

        For seeding and as a backstop; changes arrive as ``GCS_PRESET_STS`` pushes.
        """
        return await self.async_request("GET", GCS_PRESETS.format(device_id=device_id))

    async def async_get_hub_favorites(self, device_id: str) -> dict[str, Any]:
        """The HUB's saved favorites — the unit of control for this device."""
        return _object(
            await self.async_request("GET", HUB_FAVORITES.format(device_id=device_id))
        )

    async def async_get_hub_experiences(self, device_id: str) -> dict[str, Any]:
        """The HUB's firmware experience programs, grouped by category."""
        return await self.async_request(
            "GET", HUB_EXPERIENCES.format(device_id=device_id)
        )

    async def async_get_hub_configuration(self, device_id: str) -> dict[str, Any]:
        """Zones, outlets, installed parts, capability flags and the controller's settings.

        See `hub.HubSettings` and `docs/protocol/hub_controller.md` §2.1.
        """
        return _object(
            await self.async_request(
                "GET", HUB_CONFIGURATION.format(device_id=device_id)
            )
        )

    async def async_get_hub_active_errors(self, device_id: str) -> dict[str, Any]:
        """The controller's currently active faults, as ``errorDetails[]``.

        Returns ``{}`` rather than raising: this feeds a problem sensor's attributes and
        must not fail a working setup.
        """
        try:
            payload = await self.async_request(
                "GET", HUB_DIAGNOSTICS_ACTIVE.format(device_id=device_id)
            )
        except KohlerError as err:
            _LOGGER.debug("Could not read hub-diagnostics/active: %s", err)
            return {}
        return payload if isinstance(payload, dict) else {}

    async def async_get_gcs_about(self, device_id: str) -> dict[str, Any]:
        """Per-part identity: gateway, valves and interfaces, with serials and models.

        Returns ``{}`` rather than raising: device-registry detail, never worth failing
        setup over.
        """
        try:
            payload = await self.async_request(
                "GET", GCS_ABOUT.format(device_id=device_id)
            )
        except KohlerError as err:
            _LOGGER.debug("Could not read gcs-configuration/about: %s", err)
            return {}
        return payload if isinstance(payload, dict) else {}

    async def async_get_gcs_diagnostics(self, device_id: str) -> dict[str, Any]:
        """The valve's fault log, as Kohler sent it (``errorDetails[]``).

        A valve with nothing logged answers 404, not an empty list
        (`docs/protocol/platform.md` §8), so a 404 returns an empty ``errorDetails``.

        Returns ``{}`` when the read fails; having no ``errorDetails``, that never passes
        for an empty log. A sign-in failure (`AuthError`, `AuthUnavailable`) is raised, so
        callers can tell it from "no faults" and from a Kohler error.
        """
        try:
            payload = await self.async_request(
                "GET", GCS_DIAGNOSTICS.format(device_id=device_id)
            )
        except KohlerError as err:
            if err.status == 404:
                _LOGGER.debug("The valve's fault log is empty (HTTP 404)")
                return {"errorDetails": []}
            _LOGGER.debug("Could not read gcs-diagnostics: %s", err)
            return {}
        return payload if isinstance(payload, dict) else {}

    async def async_clear_gcs_diagnostics(self, device_id: str) -> None:
        """Clear the valve's fault log (the app's Diagnostics → clear error log).

        ``DELETE gcs-diagnostics/{id}``. Raises on failure, so a clear that did not happen
        never reads as one that did.
        """
        await self.async_request("DELETE", GCS_DIAGNOSTICS.format(device_id=device_id))

    async def async_clear_hub_diagnostics(self, device_id: str) -> None:
        """Clear an Anthem Plus controller's fault log: ``DELETE hub-diagnostics/{id}``.

        Untried on hardware (`docs/protocol/hub_controller.md` §2). Raises on failure.
        """
        await self.async_request("DELETE", HUB_DIAGNOSTICS.format(device_id=device_id))

    async def async_get_firmware(self, device_id: str, part: str) -> dict[str, Any]:
        """Installed vs latest firmware for one part or product type (``gcs``, ``sfc`` …).

        Read-only. ``firmwareUpdateAvailable`` is the app's whole test for "update
        available". Returns ``{}`` rather than raising: an update entity going unknown is
        the right failure, not a broken setup.
        """
        template = {
            "gcs": GCS_FIRMWARE,
            "gateway": GCS_GATEWAY_FIRMWARE,
            "hub": HUB_FIRMWARE,
            "sfc": SFC_FIRMWARE,
            "numi": NUMI_FIRMWARE,
            "blade": PUREWASH_FIRMWARE,
            "evo": EVO_FIRMWARE,
        }[part]
        try:
            payload = await self.async_request(
                "GET", template.format(device_id=device_id)
            )
        except KohlerError as err:
            _LOGGER.debug("Could not read %s firmware: %s", part, err)
            return {}
        return payload if isinstance(payload, dict) else {}


# A key whose lowercased name contains one of these has its value redacted before logging,
# catching `sasToken`, `SharedAccessKey`, `refresh_token` and other spellings.
_SECRET_KEY_PARTS = (
    "password",
    "token",
    "secret",
    "sas",
    "key",
    "authorization",
    "credential",
)


# An Ice Bath record's health notes: what the person typed, their answers, and how they
# felt and slept afterwards (`docs/protocol/ice_bath.md` §5.3). Matched whole, any case.
_PERSONAL_KEYS = frozenset(
    {"note", "question1", "question2", "followup", "sleepquality", "thoughts"}
)


# A credential inside a value under a neutral key, such as an Azure connection string
# under `connectionString`, which `_SECRET_KEY_PARTS` alone would let through.
_SECRET_IN_VALUE = re.compile(
    r"(?:SharedAccessKey|AccountKey|SharedAccessSignature|sig)=", re.IGNORECASE
)


def _object(payload: Any) -> dict[str, Any]:
    """``payload`` if it is a JSON object, else ``{}``.

    For reads that promise an object: `async_request` can return None or any JSON type.
    """
    return payload if isinstance(payload, dict) else {}


def _redact_payload(value: Any, _depth: int = 0) -> Any:
    """Copy a payload with credentials and health notes replaced, for the REST debug log.

    Every key is kept, so the log still shows which fields exist. Depth-limited, since the
    payload is whatever Kohler returns.
    """
    if _depth > 12:
        return "<too deep>"
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key).lower()
            if name in _PERSONAL_KEYS or any(
                part in name for part in _SECRET_KEY_PARTS
            ):
                redacted[key] = "**REDACTED**"
            else:
                redacted[key] = _redact_payload(item, _depth + 1)
        return redacted
    if isinstance(value, list):
        return [_redact_payload(item, _depth + 1) for item in value]
    # A secret can hide in the value under an innocuous key — see `_SECRET_IN_VALUE`.
    if isinstance(value, str) and _SECRET_IN_VALUE.search(value):
        return "**REDACTED**"
    return value


def _as_list(value: Any) -> list[Any]:
    """Coerce a possibly-missing API list field into a list."""
    return value if isinstance(value, list) else []
