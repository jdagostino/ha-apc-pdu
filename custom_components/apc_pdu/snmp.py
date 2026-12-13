"""SNMPv3 client for APC PDU outlet control."""
from __future__ import annotations

import asyncio
import logging

_LOGGER = logging.getLogger(__name__)

from pysnmp.hlapi.v3arch.asyncio import (
    SnmpEngine,
    UsmUserData,
    UdpTransportTarget,
    ContextData,
    ObjectType,
    ObjectIdentity,
    get_cmd,
    set_cmd,
)
# Integer32 lives in the protocol layer, not the hlapi convenience re-exports
from pysnmp.proto.rfc1902 import Integer32

# SNMP exception values returned inside varBinds (not as errorIndication/errorStatus)
from pysnmp.proto.rfc1905 import NoSuchInstance, NoSuchObject, EndOfMibView

from pysnmp.smi import view as _mib_view

# All auth/priv protocol constants are guaranteed present in pysnmp >= 7.0
from pysnmp.hlapi.v3arch import (
    usmNoAuthProtocol,
    usmHMACMD5AuthProtocol,
    usmHMACSHAAuthProtocol,
    usmHMAC128SHA224AuthProtocol,
    usmHMAC192SHA256AuthProtocol,
    usmHMAC256SHA384AuthProtocol,
    usmHMAC384SHA512AuthProtocol,
    usmNoPrivProtocol,
    usmDESPrivProtocol,
    usmAesCfb128Protocol,
    usmAesCfb192Protocol,
    usmAesCfb256Protocol,
)

from .const import (
    OID_OUTLET_NAME,
    OID_OUTLET_CONTROL,
    OID_LOAD_AMPS,
    OID_LOAD_STATE,
    OID_POWER_WATTS,
    OID_IDENT_NAME,
    OID_IDENT_MODEL,
    OID_IDENT_SERIAL,
    OID_IDENT_FIRMWARE,
    OID_IDENT_DATE_OF_MANUFACTURE,
    OID_IDENT_NUM_OUTLETS,
    CMD_IMMEDIATE_ON,
    CMD_IMMEDIATE_OFF,
    CMD_IMMEDIATE_REBOOT,
)

AUTH_PROTOCOL_MAP = {
    "none":    usmNoAuthProtocol,
    "MD5":     usmHMACMD5AuthProtocol,
    "SHA":     usmHMACSHAAuthProtocol,
    "SHA-224": usmHMAC128SHA224AuthProtocol,
    "SHA-256": usmHMAC192SHA256AuthProtocol,
    "SHA-384": usmHMAC256SHA384AuthProtocol,
    "SHA-512": usmHMAC384SHA512AuthProtocol,
}

PRIV_PROTOCOL_MAP = {
    "none":    usmNoPrivProtocol,
    "DES":     usmDESPrivProtocol,
    "AES-128": usmAesCfb128Protocol,
    "AES-192": usmAesCfb192Protocol,
    "AES-256": usmAesCfb256Protocol,
}

# (OID, result-key, is_integer) for the single bulk GET in get_device_ident()
_IDENT_FIELDS: list[tuple[str, str, bool]] = [
    (OID_IDENT_NAME,             "name",             False),
    (OID_IDENT_MODEL,            "model",            False),
    (OID_IDENT_SERIAL,           "serial",           False),
    (OID_IDENT_FIRMWARE,         "firmware",         False),
    (OID_IDENT_DATE_OF_MANUFACTURE, "manufacture_date", False),
    (OID_IDENT_NUM_OUTLETS,      "num_outlets",      True),
]


def _decode_octet_string(val) -> str:
    """Decode a pysnmp OctetString / DisplayString value to a plain string."""
    raw: bytes = val.asOctets() if hasattr(val, "asOctets") else bytes(val)
    return raw.rstrip(b"\x00").decode("ascii", errors="replace").strip()


def _nonnegative_int(value) -> int | None:
    if isinstance(value, (NoSuchObject, NoSuchInstance, EndOfMibView)):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


class APCPDUClient:
    """Thin async wrapper around SNMPv3 GET/SET for APC PDU outlets."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        auth_protocol: str,
        auth_key: str,
        priv_protocol: str,
        priv_key: str,
    ) -> None:
        self._host = host
        self._port = port
        self._engine = self._make_fresh_engine()

        self._auth = UsmUserData(
            username,
            authKey=auth_key or None,
            privKey=priv_key or None,
            authProtocol=AUTH_PROTOCOL_MAP.get(auth_protocol, usmNoAuthProtocol),
            privProtocol=PRIV_PROTOCOL_MAP.get(priv_protocol, usmNoPrivProtocol),
        )
        self._context = ContextData()
        # Serialise all SNMP operations — the shared SnmpEngine is not safe for
        # concurrent use.  Without this lock a coordinator poll racing with a
        # SET corrupts the engine's request-id tracking.
        self._lock = asyncio.Lock()
        # Cached transport — created once on first use and reused thereafter.
        self._transport_cache: UdpTransportTarget | None = None

    def _make_fresh_engine(self) -> SnmpEngine:
        """Construct a new ``SnmpEngine`` with all MIBs pre-loaded.

        Does blocking file I/O (engine construction + ``load_modules``) and
        therefore MUST be called from an executor thread, never from the event
        loop. ``__init__`` runs inside ``async_add_executor_job`` so the call
        site there is safe; for later calls use ``run_in_executor``.

        MIB pre-load mirrors the fix from HA core PR #118521:
        - Build a ``MibViewController`` around the engine's MIB builder and
          cache it on the engine (pysnmp looks for it there during OID resolution).
        - Call ``load_modules()`` with *no arguments*, which is pysnmp's
          "load everything" form — it discovers and loads every module it ships,
          including the double-underscore instance modules (``__SNMPv2-MIB`` etc.)
          that ``receive_message`` looks up on every received packet.
        """
        engine = SnmpEngine()
        try:
            mvc = _mib_view.MibViewController(engine.get_mib_builder())
            engine.cache["mibViewController"] = mvc
            mvc.mibBuilder.load_modules()
            _LOGGER.debug("pysnmp MIBs pre-loaded — event-loop I/O eliminated")
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("MIB pre-load failed (SNMP will still work): %s", err)
        return engine

    async def _transport(self) -> UdpTransportTarget:
        """Return a cached transport target, creating it on first call."""
        if self._transport_cache is None:
            self._transport_cache = await UdpTransportTarget.create(
                (self._host, self._port), timeout=5, retries=2
            )
        return self._transport_cache

    def close(self) -> None:
        """Release the SNMP dispatcher and its transport."""
        self._engine.close_dispatcher()
        self._transport_cache = None

    # ------------------------------------------------------------------
    # Single-OID helpers (used for config-flow validation and startup)
    # ------------------------------------------------------------------

    async def get_outlet_state(self, outlet: int) -> bool:
        """Return True if the outlet is on, False if off."""
        oid = f"{OID_OUTLET_CONTROL}.{outlet}"
        _LOGGER.debug("GET %s (outlet %s)", oid, outlet)
        async with self._lock:
            errorIndication, errorStatus, errorIndex, varBinds = await get_cmd(
                self._engine, self._auth, await self._transport(), self._context,
                ObjectType(ObjectIdentity(oid)),
            )
        if errorIndication:
            raise RuntimeError(f"SNMP error: {errorIndication}")
        if errorStatus:
            raise RuntimeError(
                f"SNMP error: {errorStatus.prettyPrint()} at index {errorIndex}"
            )
        if not varBinds:
            raise RuntimeError(f"GET outlet {outlet} — empty response")
        _, val = varBinds[0]
        _LOGGER.debug("GET outlet %s — value: %s  type: %s", outlet, val.prettyPrint(), type(val).__name__)
        if isinstance(val, (NoSuchObject, NoSuchInstance, EndOfMibView)):
            raise RuntimeError(
                f"OID {oid} returned {type(val).__name__} — "
                "check the OID is correct for this PDU model and that the "
                "SNMPv3 user has read access"
            )
        return int(val) == 1  # 1=on, 2=off

    async def _get_integer_oid(self, oid: str) -> int | None:
        """GET a single integer-valued OID; return None on any error."""
        _LOGGER.debug("GET %s", oid)
        async with self._lock:
            errorIndication, errorStatus, errorIndex, varBinds = await get_cmd(
                self._engine, self._auth, await self._transport(), self._context,
                ObjectType(ObjectIdentity(oid)),
            )
        if errorIndication or errorStatus:
            return None
        for _, val in varBinds:
            if isinstance(val, (NoSuchObject, NoSuchInstance, EndOfMibView)):
                return None
            try:
                return int(val)
            except (TypeError, ValueError):
                return None  # pysnmp type does not support int() conversion
        return None

    async def _get_string_oid(self, oid: str) -> str:
        """GET a single string-valued OID; return empty string on any error."""
        _LOGGER.debug("GET %s", oid)
        async with self._lock:
            errorIndication, errorStatus, errorIndex, varBinds = await get_cmd(
                self._engine, self._auth, await self._transport(), self._context,
                ObjectType(ObjectIdentity(oid)),
            )
        if errorIndication or errorStatus:
            return ""
        for _, val in varBinds:
            if isinstance(val, (NoSuchObject, NoSuchInstance, EndOfMibView)):
                return ""
            return _decode_octet_string(val)
        return ""

    async def get_pdu_name(self) -> str:
        """Return the PDU's configured name (rPDUIdentName), or empty string."""
        return await self._get_string_oid(OID_IDENT_NAME)

    async def get_num_outlets(self) -> int | None:
        """Return the outlet count reported by the PDU, or None if unavailable."""
        val = await self._get_integer_oid(OID_IDENT_NUM_OUTLETS)
        return val if val and val > 0 else None

    # ------------------------------------------------------------------
    # Bulk GET methods — fetch multiple OIDs in a single SNMP request
    # ------------------------------------------------------------------

    async def get_all_outlet_states(self, count: int) -> dict[int, bool]:
        """Return outlet states for all outlets in a single SNMP GET request."""
        outlets = list(range(1, count + 1))
        _LOGGER.debug("GET outlet states (bulk, count=%s)", count)
        async with self._lock:
            errorIndication, errorStatus, errorIndex, varBinds = await get_cmd(
                self._engine, self._auth, await self._transport(), self._context,
                *(ObjectType(ObjectIdentity(f"{OID_OUTLET_CONTROL}.{o}")) for o in outlets),
            )
        if errorIndication:
            raise RuntimeError(f"SNMP error: {errorIndication}")
        if errorStatus:
            raise RuntimeError(
                f"SNMP error: {errorStatus.prettyPrint()} at index {errorIndex}"
            )
        result: dict[int, bool] = {}
        for outlet, (_, val) in zip(outlets, varBinds):
            if isinstance(val, (NoSuchObject, NoSuchInstance, EndOfMibView)):
                raise RuntimeError(
                    f"OID {OID_OUTLET_CONTROL}.{outlet} returned {type(val).__name__} — "
                    "check the OID is correct for this PDU model and that the "
                    "SNMPv3 user has read access"
                )
            result[outlet] = int(val) == 1
        return result

    async def get_outlet_names(self, count: int) -> dict[int, str]:
        """Return outlet names for all outlets in a single SNMP GET request."""
        outlets = list(range(1, count + 1))
        _LOGGER.debug("GET outlet names (bulk, count=%s)", count)
        async with self._lock:
            errorIndication, errorStatus, errorIndex, varBinds = await get_cmd(
                self._engine, self._auth, await self._transport(), self._context,
                *(ObjectType(ObjectIdentity(f"{OID_OUTLET_NAME}.{o}")) for o in outlets),
            )
        if errorIndication or errorStatus:
            _LOGGER.debug("Could not read outlet names — falling back to defaults")
            return {}
        result: dict[int, str] = {}
        for outlet, (_, val) in zip(outlets, varBinds):
            if isinstance(val, (NoSuchObject, NoSuchInstance, EndOfMibView)):
                result[outlet] = ""
                continue
            # Only accept string types — an Integer here means the name OID
            # is not supported on this model.
            if type(val).__name__ not in ("OctetString", "DisplayString"):
                result[outlet] = ""
                continue
            result[outlet] = _decode_octet_string(val)
        return result

    async def get_device_ident(self) -> dict[str, str]:
        """Return PDU identity fields in a single SNMP GET request.

        Keys: name, model, serial, firmware, manufacture_date, num_outlets.
        Any value that cannot be read is returned as an empty string.
        """
        _LOGGER.debug("GET device identity (bulk)")
        async with self._lock:
            errorIndication, errorStatus, errorIndex, varBinds = await get_cmd(
                self._engine, self._auth, await self._transport(), self._context,
                *(ObjectType(ObjectIdentity(oid)) for oid, _, _ in _IDENT_FIELDS),
            )
        result = {key: "" for _, key, _ in _IDENT_FIELDS}
        if errorIndication or errorStatus:
            return result
        for (_, key, is_int), (_, val) in zip(_IDENT_FIELDS, varBinds):
            if isinstance(val, (NoSuchObject, NoSuchInstance, EndOfMibView)):
                continue
            if is_int:
                try:
                    n = int(val)
                    result[key] = str(n) if n > 0 else ""
                except (TypeError, ValueError):
                    pass  # unexpected non-integer type from PDU — leave key as ""
            else:
                try:
                    result[key] = _decode_octet_string(val)
                except Exception:  # noqa: BLE001
                    pass
        return result

    async def get_load_metrics(self) -> tuple[float | None, int | None, int | None]:
        """Read amps, load state and watts in the same SNMP request."""
        _LOGGER.debug("GET load metrics (bulk)")
        async with self._lock:
            errorIndication, errorStatus, _, varBinds = await get_cmd(
                self._engine, self._auth, await self._transport(), self._context,
                ObjectType(ObjectIdentity(OID_LOAD_AMPS)),
                ObjectType(ObjectIdentity(OID_LOAD_STATE)),
                ObjectType(ObjectIdentity(OID_POWER_WATTS)),
            )
        if errorIndication or errorStatus:
            return None, None, None
        readings: list[int | None] = [None, None, None]
        for index, (_, value) in enumerate(varBinds[:3]):
            readings[index] = _nonnegative_int(value)
        tenths, state, watts = readings
        return (tenths / 10 if tenths is not None else None), state, watts

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    async def set_outlet(self, outlet: int, state: bool) -> None:
        """Send an immediate on or off command to the outlet."""
        command = CMD_IMMEDIATE_ON if state else CMD_IMMEDIATE_OFF
        await self._set_outlet_command(outlet, command, retries=2)

    async def reboot_outlet(self, outlet: int) -> None:
        """Let the PDU cut and restore power with a single SET."""
        # The PDU may already execute the command if the reply is lost.
        await self._set_outlet_command(outlet, CMD_IMMEDIATE_REBOOT, retries=0)

    async def _set_outlet_command(self, outlet: int, expected: int, *, retries: int) -> None:
        if outlet < 1:
            raise ValueError(f"Outlet number must be >= 1, got {outlet}")
        oid = f"{OID_OUTLET_CONTROL}.{outlet}"
        _LOGGER.debug("SET %s = %s (outlet %s)", oid, expected, outlet)

        # Use a fresh engine for each write. Reusing it can produce a reply
        # without sending a second SET on some pysnmp versions.
        write_engine = await asyncio.to_thread(self._make_fresh_engine)
        try:
            target = await UdpTransportTarget.create(
                (self._host, self._port), timeout=5, retries=retries
            )
            async with self._lock:
                errorIndication, errorStatus, errorIndex, varBinds = await set_cmd(
                    write_engine, self._auth, target, self._context,
                    ObjectType(ObjectIdentity(oid), Integer32(expected)),
                )
        finally:
            write_engine.close_dispatcher()
        if errorIndication:
            raise RuntimeError(f"SNMP error: {errorIndication}")
        if errorStatus:
            raise RuntimeError(
                f"SNMP error: {errorStatus.prettyPrint()} at index {errorIndex}"
            )
        if not varBinds:
            raise RuntimeError(f"SET outlet {outlet} — empty response")
        _, val = varBinds[0]
        if isinstance(val, (NoSuchObject, NoSuchInstance, EndOfMibView)):
            raise RuntimeError(
                f"SET outlet {outlet} — OID {oid} returned {type(val).__name__}"
            )
        try:
            echoed = int(val)
        except (TypeError, ValueError):
            raise RuntimeError(
                f"SET outlet {outlet} — PDU returned non-integer response: {val!r}"
            )
        if echoed != expected:
            raise RuntimeError(
                f"SET outlet {outlet} — PDU did not echo expected value "
                f"(sent {expected}, got {echoed})"
            )
        _LOGGER.debug("SET outlet %s acknowledged command %s", outlet, expected)
