"""Asyncio ITv2 client for the Bentel Absoluta ABS-IP plug-in.

Session life cycle (see "ITv2 Usage Guide for Absoluta", Appendix A)::

    3rd party                               ABS-IP
    Open Session 060A          ------->
                               <-------     Command Response 0502 (success)
                               <-------     Open Session 060A
    Command Response 0502      ------->
    Request Access 060E        ------->
                               <-------     Command Response 0502
                               <-------     Request Access 060E (MAC address)
    Command Response 0502      ------->
    Software Version 060D      ------->
                               <-------     Software Version 060D
    Enter Access Level 0400    ------->     (user PIN)
                               <-------     Command Response 0502
                               <-------     Lead In 0402, System Capabilities 0613,
                                            Partition Assignment 0772,
                                            Zone Assignment 0770, Partition Status 0812
    ... polling / keep alive / commands ...

Every non-empty packet is acknowledged at transport level either by a
"simple ACK" (empty packet) or by any packet carrying the right remote
sequence number. We always send a simple ACK straight away, and we keep a
single outgoing packet in flight until the panel acknowledges it.

Zone open/close is *not* notified spontaneously by the ABS-IP plug-in (the
Life Style 0210 notification is not supported), so zone status is polled
(default every 5 seconds, which also works as the recommended keep alive).
Partition status (0812) is notified by the ABS-IP on alarms, tampers, faults
and bypass changes, so it is read less often: after a notification or a
command, once the zones stop changing (the "ready" flag follows the zones,
and zone reads are not delayed while there is movement) and at least every
PARTITION_POLL_INTERVAL.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import events as ev
from . import messages as msg
from .const import (
    ARMING_TYPES,
    CMDS_WITH_APP_SEQ,
    COMMAND_ERRORS,
    DEFAULT_PORT,
    MAX_OUTPUTS,
    MAX_PARTITIONS,
    MAX_REMOTE_COMMANDS,
    MAX_ZONES,
    MISC_ALARM_TYPES,
    OPT_ARMING_MODE_LABEL,
    OPT_OUTPUT_LABEL,
    OPT_PARTITION_LABEL,
    OPT_ZONE_LABEL,
    REMOTE_COMMAND_OUTPUT_OFFSET,
    RESP_INVALID_ACCESS_CODE,
    RESPONSE_CODES,
    SECTION_ENABLED_OUTPUTS,
    ArmMode,
    Cmd,
    UserActivity,
)
from .framing import FrameError, FrameReader, Packet, encode_packet

_LOGGER = logging.getLogger(__name__)

TRANSPORT_RETRIES = 4
TRANSPORT_TIMEOUT = 1.5
APP_TIMEOUT = 6.0
KEEP_ALIVE_INTERVAL = 5.0
LABEL_CHUNK = 8
MAX_ZONE_RUN = 64
# After a refused "arm all partitions", max time for the panel to arm the ready
# ones (seen up to ~4 s on an Absoluta 16)
ARM_SETTLE_TIME = 6.0
EVENTS_INTERVAL = 30.0
MAX_RECONNECT_DELAY = 60.0
# The panel ended the session (BOSS or the mobile app took over, or ABS-IP
# restart): wait before reconnecting, so as not to knock while the other
# session is still open (issue #13: panel restarts after app sessions).
SESSION_ENDED_DELAY = 60.0
# Open Session refused with "system is locked out" (0x09): another session
# (BOSS or mobile app) is active. Retry slowly until it ends.
SESSION_BUSY_DELAY = 120.0
ARM_MODE_NAMES = {
    ArmMode.STAY: "stay",
    ArmMode.AWAY: "away",
    ArmMode.INSTANT_STAY: "instant_stay",
    ArmMode.CUSTOM_A: "custom_a",
    ArmMode.CUSTOM_B: "custom_b",
    ArmMode.CUSTOM_C: "custom_c",
    ArmMode.CUSTOM_D: "custom_d",
}
# 0232 arming types (they differ from the 0900 arm modes for instant stay)
ARM_NOTIFICATION_MODES = {
    0x01: ArmMode.STAY,
    0x02: ArmMode.AWAY,
    0x0D: ArmMode.CUSTOM_A,
    0x0E: ArmMode.CUSTOM_B,
    0x0F: ArmMode.CUSTOM_C,
    0x10: ArmMode.CUSTOM_D,
    0x11: ArmMode.INSTANT_STAY,
}
BYPASS_READY_TIMEOUT = 60.0  # wait for the session before a zone bypass
# Max delay between a 0232 arming notification and the 0230 exit delay (or the
# 0812 status of a partition armed without exit delay) it applies to
ARM_ANNOUNCE_WINDOW = 8.0
# An accepted arm command shows "arming" until the partition is seen armed / in exit delay,
# or this long: a partition that is not ready never arms (issue #17)
ARMING_REQUEST_TTL = 12.0
# After an accepted disarm, an 0812 still showing the partition armed is stale: ignored for this long
DISARM_GRACE = 5.0
ARMED_FROM_HA = "home_assistant"
ARMED_FROM_PANEL = "panel"
CMD_ERR_LOCKED_OUT = 0x09
# Consecutive unanswered requests (transport ACK received, reply missing) tolerated
# before the session is considered lost: some ABS-IP firmware (02.00.10) drops a
# reply now and then while the link is fine.
MAX_UNANSWERED = 3
EVENTS_READ = 5
EVENTS_MAX_FAILURES = 3
# When every record of a read is new, older ones are read too (up to this many
# records), so that bursts of events between two reads are not skipped.
EVENTS_CATCHUP_MAX = 30
EVENTS_RETRY_INTERVAL = 300.0
RESP_COMMAND_TIMED_OUT = 0x19
# Partition status is notified by the ABS-IP: polled only as a safety net
PARTITION_POLL_INTERVAL = 10.0
# Status requests use a timeout adapted to the panel's reply times (twice the
# slowest of the last STATUS_SAMPLES replies, at least STATUS_TIMEOUT_MIN s):
# a lost reply is retried sooner. After two timeouts in a row the full
# APP_TIMEOUT is used, so that a slower panel gets new reply time samples.
STATUS_SAMPLES = 50
STATUS_TIMEOUT_MIN = 3.0


def _being_cancelled() -> bool:
    """True when the running task itself is being cancelled (e.g. on unload)."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


class ITv2Error(Exception):
    """Base error."""


class ConnectionFailed(ITv2Error):
    """TCP connection or session establishment failed."""


class TcpConnectFailed(ConnectionFailed):
    """The TCP connection itself could not be opened."""


class HandshakeFailed(ConnectionFailed):
    """TCP is up but the ITv2 handshake/login did not complete."""

    busy = False  # another session (BOSS or mobile app) is active

    def __init__(self, message: str, *, stage: str = "") -> None:
        super().__init__(message)
        self.stage = stage


class AuthenticationFailed(ITv2Error):
    """The panel rejected the user PIN."""


class CommandFailed(ITv2Error):
    """The panel answered a command with an error."""

    def __init__(self, command: int, code: int, *, is_command_error: bool = False) -> None:
        self.command = command
        self.code = code
        self.is_command_error = is_command_error
        table = COMMAND_ERRORS if is_command_error else RESPONSE_CODES
        text = table.get(code, f"error 0x{code:02X}")
        kind = "command error" if is_command_error else "response"
        super().__init__(f"command 0x{command:04X} failed: {kind} 0x{code:02X} ({text})")


class PartiallyArmed(ITv2Error):
    """Arming all partitions was refused, but the panel armed the ready ones."""

    def __init__(self, armed: list[int], not_armed: list[int]) -> None:
        super().__init__(f"partitions {armed} armed, {not_armed} not armed")
        self.armed = armed
        self.not_armed = not_armed


def _loggable(app: bytes) -> str:
    """Hex dump for the debug log, with the user code of the login (0400) masked."""
    if app[:2] == Cmd.ENTER_ACCESS_LEVEL.to_bytes(2, "big"):
        return app[:3].hex(" ") + " <code redacted>"
    return app.hex(" ")


def _next(n: int) -> int:
    """Sequence numbers roll over from 255 to 1 (0 is reserved for resync)."""
    return n + 1 if n < 255 else 1


def _runs(items: list[int], max_len: int) -> list[tuple[int, int]]:
    """Split a sorted list of ints into contiguous (first, count) runs."""
    runs: list[tuple[int, int]] = []
    for item in sorted(set(items)):
        if runs and runs[-1][0] + runs[-1][1] == item and runs[-1][1] < max_len:
            runs[-1] = (runs[-1][0], runs[-1][1] + 1)
        else:
            runs.append((item, 1))
    return runs


@dataclass(slots=True)
class _Pending:
    cmd: int
    app_seq: int
    matcher: Callable[[int, bytes], Any] | None
    future: asyncio.Future


class AbsolutaClient:
    """Client for one Absoluta panel."""

    def __init__(
        self,
        host: str,
        pin: str,
        port: int = DEFAULT_PORT,
        *,
        poll_interval: float = 5.0,
        connect_timeout: float = 10.0,
        load_labels: bool = True,
    ) -> None:
        msg.encode_pin(pin)  # validate early
        self.host = host
        self.port = port
        self._pin = pin
        self.poll_interval = max(0.1, poll_interval)
        self._connect_timeout = connect_timeout
        self._load_labels = load_labels

        # Public state
        self.info = msg.PanelInfo()
        self.partitions: dict[int, msg.PartitionStatus] = {}
        self.zones: dict[int, msg.ZoneStatus] = {}
        self.user_partitions: list[int] = []
        self.user_zones: list[int] = []  # zones the panel assigns to the user (0770)
        self.outputs: list[int] = []  # programmable outputs usable by the user
        self.remote_commands: list[int] = []  # remote commands 1..32
        self.outputs_on: set[int] = set()
        self.exit_delay: set[int] = set()
        # Partitions with an accepted arm command not yet confirmed by 0812
        self.arming_requested: set[int] = set()
        self._arming_requested_at: dict[int, float] = {}
        self._disarmed_at: dict[int, float] = {}
        # Arm mode (0900 value) of the last arming requested by this client
        self.arming_modes: dict[int, int] = {}
        # Who started the arming of a partition: ARMED_FROM_HA (command sent by this
        # client) or ARMED_FROM_PANEL (announced by a 0232: keypad, app, cloud).
        # Only meaningful while the partition has an entry in arming_modes.
        self._arming_origin: dict[int, str] = {}
        self._last_ha_arm = -1e9  # monotonic time of the last arm command sent by us
        # Arming modes saved before the last restart, applied at the first event
        # log read if nothing changed meanwhile (see load_arming_snapshot)
        self._restore: dict | None = None
        # Mode announced by the last 0232 (it carries no partition) and when
        self._announced_arm_mode: tuple[int, float] | None = None
        # Zones inhibited / isolated according to the event log (zone -> partitions);
        # the only way to know it for zones above 16 on an Absoluta 16
        self.inhibited_zones: dict[int, tuple[int, ...]] = {}
        self.entry_delay: set[int] = set()
        self.zone_labels: dict[int, str] = {}
        self.partition_labels: dict[int, str] = {}
        self.output_labels: dict[int, str] = {}
        self.remote_command_labels: dict[int, str] = {}
        self.arming_mode_labels: dict[str, str] = {}
        self.system_label: str | None = None
        self.panel_time = None
        self.gsm_signal: int | None = None
        self.connected = False
        self.stage = "idle"
        self.rx_packets = 0
        self.invalid_zones: set[int] = set()
        self.partition_zones: dict[int, list[int]] = {}
        # Event log (0101): most recent first
        self.last_events: list[ev.PanelEvent] = []
        self._events_supported = True
        self._events_failures = 0
        self._pending_own_logins = 0
        self._events_initialized = False
        self._own_login_keys: set[bytes] = set()
        # WHERE/WHO and time of this integration's latest login record: older user
        # entries with the same WHERE/WHO are its logins of previous sessions.
        self._own_login_sig: tuple[int, int] | None = None
        self._own_login_time: dt.datetime | None = None
        self._events_due = True
        self._last_events_check = 0.0
        self.invalid_zone_reasons: dict[int, str] = {}
        # Troubles reported by the panel (0823), (device type, trouble type, device
        # number) -> "trouble" / "memory". Rebuilt at every login: the ABS-IP notifies
        # the present ones then, and a restore (status 0) removes one.
        self.active_troubles: dict[tuple[int, int, int], str] = {}

        # Listeners
        self._listeners: list[Callable[[], None]] = []
        self._event_listeners: list[Callable[[str, dict], None]] = []
        self.on_auth_failed: Callable[[], None] | None = None

        # Connection internals
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task | None = None
        self._supervisor: asyncio.Task | None = None
        self._frames = FrameReader()
        self._seq = 0
        self._sent_first = False
        self._rseq = 0
        self._rx_started = False
        self._last_ack = -1
        self._ack_event = asyncio.Event()
        self._tx_lock = asyncio.Lock()
        self._app_lock = asyncio.Lock()
        self._app_seq = 0
        self._pending: _Pending | None = None
        self._expected: dict[int, list[asyncio.Future]] = {}
        self._closed_event = asyncio.Event()
        self._last_tx = 0.0
        self._single_zone_mode = False
        self._ended_by_panel = False
        self._unanswered = 0
        self._partitions_due = True
        self._partitions_stale = False  # zones changed: read partitions once they settle
        self._last_partition_read = 0.0
        self._reply_times: dict[int, deque[float]] = {}
        self._status_timeouts: dict[int, int] = {}  # consecutive timeouts per command
        # A multi-zone request was answered: later timeouts are lost replies,
        # not a panel unable to answer multi-zone requests.
        self._multi_zone_answered = False
        self._refresh_requested = asyncio.Event()
        self._stopping = False
        self._background: set[asyncio.Task] = set()
        self._reply_tasks: dict[int, asyncio.Task] = {}
        self._reconnect_now = False
        # Set while a session is fully up (login, discovery and first poll done)
        self._session_ready = asyncio.Event()
        # One zone bypass at a time: each one costs a log-out and a reconnection
        self._bypass_lock = asyncio.Lock()
        self._labels_loaded = False

    # ------------------------------------------------------------------
    # Listener API
    # ------------------------------------------------------------------

    def add_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback) if callback in self._listeners else None

    def add_event_listener(self, callback: Callable[[str, dict], None]) -> Callable[[], None]:
        self._event_listeners.append(callback)
        return lambda: (
            self._event_listeners.remove(callback) if callback in self._event_listeners else None
        )

    def _notify(self) -> None:
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Error in state listener")

    def _event(self, event_type: str, data: dict) -> None:
        _LOGGER.debug("Event %s: %s", event_type, data)
        for cb in list(self._event_listeners):
            try:
                cb(event_type, data)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Error in event listener")

    # ------------------------------------------------------------------
    # Life cycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Connect, log in, discover the panel and start background polling.

        Raises ConnectionFailed / AuthenticationFailed if the first
        connection fails; afterwards reconnection is automatic.
        """
        self._stopping = False
        await self.connect()
        self._supervisor = asyncio.create_task(self._supervise(), name="absoluta-supervisor")

    async def stop(self) -> None:
        self._stopping = True
        if self._supervisor:
            self._supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._supervisor
            self._supervisor = None
        await self.disconnect()

    async def connect(self, *, discover: bool = True) -> None:
        """Open the TCP connection and run handshake, login and discovery.

        With ``discover=False`` only handshake and login are performed
        (used by the config flow to validate host and PIN).
        """
        self._reset_session()
        self.stage = "tcp_connect"
        self.rx_packets = 0
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), self._connect_timeout
            )
        except (TimeoutError, OSError) as err:
            raise TcpConnectFailed(
                f"TCP connection to {self.host}:{self.port} failed: {str(err) or 'timeout'}"
            ) from err
        _LOGGER.debug("TCP connected to %s:%s", self.host, self.port)
        self._closed_event.clear()
        self._read_task = asyncio.create_task(self._read_loop(), name="absoluta-reader")
        try:
            await self._handshake()
            self.stage = "login"
            await self._login()
        except AuthenticationFailed:
            await self._close_transport()
            raise
        except (TimeoutError, ITv2Error, OSError) as err:
            await self._close_transport()
            detail = str(err) or type(err).__name__
            failure = HandshakeFailed(
                f"ITv2 session failed at stage '{self.stage}' "
                f"({self.rx_packets} packets received from panel): {detail}",
                stage=self.stage,
            )
            failure.busy = (
                isinstance(err, CommandFailed)
                and err.is_command_error
                and err.code == CMD_ERR_LOCKED_OUT
            )
            raise failure from err
        if discover:
            # Discovery / first poll failures must not prevent the session.
            self.stage = "discover"
            try:
                await self._discover()
                self.stage = "first_poll"
                await self.refresh()
                await self._probe_missing_zones()
                if self.invalid_zones:
                    self.user_zones = [z for z in self.user_zones if z not in self.invalid_zones]
            except (TimeoutError, ITv2Error) as err:
                _LOGGER.warning(
                    "Absoluta %s: %s failed (%s), continuing",
                    self.host,
                    self.stage,
                    str(err) or type(err).__name__,
                )
                if self._closed_event.is_set():
                    await self._close_transport()
                    raise ConnectionFailed("connection closed during discovery") from err
        self.stage = "connected"
        self._session_ready.set()
        self._set_connected(True)

    async def disconnect(self) -> None:
        """Log out and end the session politely, then close the socket."""
        if self._writer is not None and not self._closed_event.is_set():
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._request(Cmd.EXIT_ACCESS_LEVEL, b"\x00"), 3)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._send_app(Cmd.END_SESSION.to_bytes(2, "big")), 3)
        await self._close_transport()
        self._set_connected(False)

    def _reset_session(self) -> None:
        self._frames = FrameReader()
        self._seq = 0
        self._sent_first = False
        self._rseq = 0
        self._rx_started = False
        self._last_ack = -1
        self._app_seq = 0
        self._pending = None
        self._expected.clear()
        self._reply_tasks.clear()
        self._single_zone_mode = False
        self._unanswered = 0
        self._partitions_due = True
        self._status_timeouts.clear()
        self.exit_delay.clear()
        self.entry_delay.clear()
        self.active_troubles.clear()

    async def _close_transport(self) -> None:
        if self._read_task and self._read_task is not asyncio.current_task():
            self._read_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._read_task
        self._read_task = None
        if self._writer is not None:
            self._writer.close()
            with contextlib.suppress(Exception):
                # Bounded: an unresponsive peer must not stall the reconnection
                await asyncio.wait_for(self._writer.wait_closed(), 5)
        self._writer = None
        self._reader = None
        self._session_ready.clear()
        self._closed_event.set()
        self._fail_waiters(ConnectionFailed("connection closed"))

    def _fail_waiters(self, err: Exception) -> None:
        if self._pending and not self._pending.future.done():
            self._pending.future.set_exception(err)
        for futures in self._expected.values():
            for fut in futures:
                # Not cancel(): a cancelled future raises CancelledError in the
                # awaiting code, which would silently end the supervisor task.
                if not fut.done():
                    fut.set_exception(err)
                    fut.exception()  # mark as retrieved: some are never awaited
        self._expected.clear()
        self._ack_event.set()

    def _set_connected(self, value: bool) -> None:
        if self.connected != value:
            self.connected = value
            self._notify()

    async def _supervise(self) -> None:
        """Poll while connected, reconnect with back-off when the link drops."""
        backoff = 10.0
        failures = 0
        while not self._stopping:
            planned = False
            if self.connected:
                try:
                    await self._poll_loop()
                except asyncio.CancelledError:
                    if self._stopping or _being_cancelled():
                        raise
                    _LOGGER.warning("Connection to Absoluta %s lost (interrupted)", self.host)
                except Exception as err:  # noqa: BLE001
                    planned = self._reconnect_now
                    if planned:
                        _LOGGER.debug("Planned reconnection to %s (%s)", self.host, err)
                    else:
                        _LOGGER.warning("Connection to Absoluta %s lost: %s", self.host, err)
                await self._close_transport()
                if not planned:
                    self._set_connected(False)
                backoff = SESSION_ENDED_DELAY if self._ended_by_panel else 10.0
                self._ended_by_panel = False
                failures = 0
            if self._stopping:
                break
            delay = 0.5 if planned else backoff
            self._reconnect_now = False
            _LOGGER.debug("Reconnecting to %s in %.1f s", self.host, delay)
            await asyncio.sleep(delay)
            try:
                await self.connect()
                if failures:
                    _LOGGER.warning(
                        "Reconnected to Absoluta %s after %d failed attempts", self.host, failures
                    )
                else:
                    _LOGGER.info("Reconnected to Absoluta %s", self.host)
                failures = 0
            except AuthenticationFailed:
                self._set_connected(False)
                _LOGGER.error("Absoluta %s rejected the user PIN, giving up", self.host)
                if self.on_auth_failed:
                    self.on_auth_failed()
                return
            except HandshakeFailed as err:
                self._set_connected(False)
                failures += 1
                if err.busy:
                    # BOSS or the mobile app is connected: don't keep knocking
                    _LOGGER.info(
                        "Absoluta %s is busy with another session (BOSS or mobile app), "
                        "retrying in %d s",
                        self.host,
                        int(SESSION_BUSY_DELAY),
                    )
                    backoff = SESSION_BUSY_DELAY
                else:
                    self._log_reconnect_failure(failures, err)
                    backoff = min(backoff * 2, MAX_RECONNECT_DELAY)
            except ITv2Error as err:
                self._set_connected(False)
                failures += 1
                self._log_reconnect_failure(failures, err)
                backoff = min(backoff * 2, MAX_RECONNECT_DELAY)
            except asyncio.CancelledError:
                if self._stopping or _being_cancelled():
                    raise
                # A stray cancellation must never end the supervisor
                await self._close_transport()
                self._set_connected(False)
                failures += 1
                self._log_reconnect_failure(failures, "interrupted")
                backoff = min(backoff * 2, MAX_RECONNECT_DELAY)
            except Exception:  # noqa: BLE001
                await self._close_transport()
                self._set_connected(False)
                failures += 1
                _LOGGER.exception("Unexpected error reconnecting to Absoluta %s", self.host)
                backoff = min(backoff * 2, MAX_RECONNECT_DELAY)

    def _log_reconnect_failure(self, failures: int, err: object) -> None:
        # Visible without debug logging: the first failure and then about every 30 min
        if failures == 1 or failures % 30 == 0:
            _LOGGER.warning(
                "Cannot reconnect to Absoluta %s (attempt %d): %s; retrying every %d s at most",
                self.host,
                failures,
                str(err) or type(err).__name__,
                int(MAX_RECONNECT_DELAY),
            )
        else:
            _LOGGER.debug("Reconnect attempt %d failed: %s", failures, err)

    async def _poll_loop(self) -> None:
        last_poll = time.monotonic()
        while not self._closed_event.is_set():
            wait = max(0.0, min(self.poll_interval - (time.monotonic() - last_poll), 1.0))
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._refresh_requested.wait(), wait)
            if self._closed_event.is_set():
                break
            now = time.monotonic()
            try:
                if self._refresh_requested.is_set() or now - last_poll >= self.poll_interval:
                    self._refresh_requested.clear()
                    last_poll = now
                    await self.refresh()
                elif now - self._last_tx >= KEEP_ALIVE_INTERVAL:
                    await self._request(
                        Cmd.USER_ACTIVITY, msg.build_user_activity(UserActivity.KEEP_ALIVE)
                    )
                else:
                    continue
            except TimeoutError as err:
                # The packet was acknowledged but its reply never came: retry on the
                # next cycle and drop the session only if it keeps happening, i.e.
                # nothing answered in between or the same request keeps failing.
                self._unanswered += 1
                failures = max(self._unanswered, *self._status_timeouts.values(), 0)
                if failures >= MAX_UNANSWERED or self._closed_event.is_set():
                    raise
                _LOGGER.debug(
                    "Request unanswered (%s), keeping the session (%d/%d)",
                    str(err) or "timeout",
                    failures,
                    MAX_UNANSWERED,
                )
                continue
            self._unanswered = 0
        raise ConnectionFailed("connection closed")

    def request_refresh(self) -> None:
        """Ask the background loop for an immediate status poll."""
        self._partitions_due = True
        self._refresh_requested.set()

    # ------------------------------------------------------------------
    # Transport layer
    # ------------------------------------------------------------------

    def _write(self, packet: Packet) -> None:
        if self._writer is None or self._closed_event.is_set():
            raise ConnectionFailed("not connected")
        data = encode_packet(packet)
        _LOGGER.debug("TX seq=%d rseq=%d %s", packet.seq, packet.rseq, _loggable(packet.app))
        self._writer.write(data)

    def _send_simple_ack(self) -> None:
        with contextlib.suppress(ConnectionFailed):
            self._write(Packet(self._seq, self._rseq))

    async def _send_app(self, app: bytes) -> None:
        """Send one application packet and wait for its transport ACK."""
        async with self._tx_lock:
            if self._sent_first:
                self._seq = _next(self._seq)
            self._sent_first = True
            seq = self._seq
            for attempt in range(TRANSPORT_RETRIES):
                self._ack_event.clear()
                self._write(Packet(seq, self._rseq, app))
                self._last_tx = time.monotonic()
                assert self._writer is not None
                await self._writer.drain()
                deadline = time.monotonic() + TRANSPORT_TIMEOUT
                while self._last_ack != seq:
                    if self._closed_event.is_set():
                        raise ConnectionFailed("connection closed")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._ack_event.clear()
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(self._ack_event.wait(), remaining)
                if self._last_ack == seq:
                    return
                _LOGGER.debug("No ACK for seq %d (attempt %d)", seq, attempt + 1)
            raise ConnectionFailed(f"no transport ACK for packet seq {seq}")

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                data = await self._reader.read(1024)
                if not data:
                    raise ConnectionFailed("connection closed by panel")
                for item in self._frames.feed(data):
                    if isinstance(item, FrameError):
                        _LOGGER.debug("Discarding bad frame: %s", item)
                        continue
                    self._on_packet(item)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Reader stopped: %s", err)
            self._closed_event.set()
            self._fail_waiters(ConnectionFailed(str(err)))
            self._refresh_requested.set()

    def _on_packet(self, pkt: Packet) -> None:
        _LOGGER.debug("RX seq=%d rseq=%d %s", pkt.seq, pkt.rseq, pkt.app.hex(" "))
        self.rx_packets += 1
        self._last_ack = pkt.rseq
        self._ack_event.set()
        if pkt.is_ack:
            return
        if self._rx_started and pkt.seq == self._rseq:
            _LOGGER.debug("Duplicate packet seq %d ignored", pkt.seq)
            self._send_simple_ack()
            return
        if self._rx_started and pkt.seq == 0:
            _LOGGER.warning("Panel requested a sequence reset, reconnecting")
            self._send_simple_ack()
            self._closed_event.set()
            self._fail_waiters(ConnectionFailed("sequence reset by panel"))
            return
        self._rseq = pkt.seq
        self._rx_started = True
        self._send_simple_ack()
        cmd = pkt.command
        if cmd is None:
            return
        payload = pkt.payload
        app_seq = None
        if cmd in CMDS_WITH_APP_SEQ and payload:
            app_seq, payload = payload[0], payload[1:]
        try:
            self._dispatch(cmd, app_seq, payload)
        except (ValueError, IndexError) as err:
            _LOGGER.debug("Cannot parse command 0x%04X (%s): %s", cmd, payload.hex(" "), err)

    # ------------------------------------------------------------------
    # Application layer
    # ------------------------------------------------------------------

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def _await_reply_sent(self, cmd: int) -> None:
        task = self._reply_tasks.pop(cmd, None)
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), APP_TIMEOUT)

    async def _safe_send(self, app: bytes) -> None:
        try:
            await self._send_app(app)
        except ITv2Error as err:
            _LOGGER.debug("Send failed: %s", err)

    def _expect(self, cmd: int) -> asyncio.Future:
        fut = asyncio.get_running_loop().create_future()
        self._expected.setdefault(cmd, []).append(fut)
        return fut

    async def _request(
        self,
        cmd: int,
        payload: bytes = b"",
        matcher: Callable[[int, bytes], Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Send a command with app sequence number and wait for its answer.

        Without ``matcher`` the answer is a Command Response (0502) and
        ``None`` is returned on success. With ``matcher`` the first incoming
        command for which ``matcher(cmd, payload)`` is not None resolves the
        request (used for Command Request 0800 and Section Read 0721).
        """
        async with self._app_lock:
            self._app_seq = _next(self._app_seq)
            fut = asyncio.get_running_loop().create_future()
            self._pending = _Pending(int(cmd), self._app_seq, matcher, fut)
            try:
                await self._send_app(int(cmd).to_bytes(2, "big") + bytes([self._app_seq]) + payload)
                try:
                    result = await asyncio.wait_for(fut, timeout or APP_TIMEOUT)
                except CommandFailed:
                    self._unanswered = 0  # refused, but answered
                    raise
                self._unanswered = 0
                return result
            finally:
                self._pending = None

    def _check_pending(self, cmd: int, payload: bytes) -> None:
        pending = self._pending
        if pending is None or pending.future.done():
            return
        if cmd == Cmd.COMMAND_RESPONSE and len(payload) >= 2 and payload[0] == pending.app_seq:
            code = payload[1]
            if code:
                pending.future.set_exception(CommandFailed(pending.cmd, code))
            elif pending.matcher is None:
                pending.future.set_result(None)
            return
        if cmd == Cmd.COMMAND_ERROR and len(payload) >= 3:
            if ((payload[0] << 8) | payload[1]) == pending.cmd:
                pending.future.set_exception(
                    CommandFailed(pending.cmd, payload[2], is_command_error=True)
                )
            return
        if pending.matcher is not None:
            result = pending.matcher(cmd, payload)
            if result is not None:
                pending.future.set_result(result)

    def _dispatch(self, cmd: int, app_seq: int | None, p: bytes) -> None:
        # Commands from the panel carrying an app sequence want a 0502 back.
        if app_seq is not None and cmd in (Cmd.OPEN_SESSION, Cmd.REQUEST_ACCESS):
            # The handshake awaits this task so that our 0502 always reaches
            # the panel before we send the next handshake command.
            self._reply_tasks[cmd] = self._spawn(
                self._safe_send(Cmd.COMMAND_RESPONSE.to_bytes(2, "big") + bytes([app_seq, 0x00]))
            )

        for fut in self._expected.pop(cmd, []):
            if not fut.done():
                fut.set_result(p)

        self._check_pending(cmd, p)

        changed = False
        if cmd == Cmd.PARTITION_STATUS:
            status = msg.parse_partition_status(p)
            now = time.monotonic()
            for part in list(status):
                # Right after our disarm an 0812 can still show the partition armed:
                # ignoring it avoids armed -> disarmed -> armed -> disarmed bouncing
                since = self._disarmed_at.get(part)
                if since is not None:
                    if not status[part].armed or now - since > DISARM_GRACE:
                        del self._disarmed_at[part]
                    else:
                        del status[part]
            newly_armed = [
                part
                for part, st in status.items()
                if st.armed and not (part in self.partitions and self.partitions[part].armed)
            ]
            for part, st in status.items():
                # A new alarm: read the event log now, so the alarm record is seen (and
                # fired) even if the partition is disarmed within the 30 s poll
                old_st = self.partitions.get(part)
                if (st.alarm or st.siren or st.fire_alarm) and not (
                    old_st is not None and (old_st.alarm or old_st.siren or old_st.fire_alarm)
                ):
                    self._events_due = True
            self.partitions.update(status)
            for part, st in status.items():
                # An early 0812 (before the exit delay starts) must not make the
                # partition look disarmed in between: arming -> disarmed -> arming
                if part in self.arming_requested and (
                    st.armed
                    or st.exit_delay
                    or part in self.exit_delay
                    or now - self._arming_requested_at.get(part, 0.0) > ARMING_REQUEST_TTL
                ):
                    self.arming_requested.discard(part)
            for part, st in status.items():
                # The mode is kept while the partition is armed (or arming)
                if part not in self.arming_requested and not (
                    st.armed or st.exit_delay or part in self.exit_delay
                ):
                    self.arming_modes.pop(part, None)
            for part in newly_armed:
                self._apply_announced_arm_mode(part)
            self._last_partition_read = time.monotonic()
            changed = True
        elif cmd == Cmd.ZONE_STATUS:
            zones = msg.parse_zone_status(p)
            if any(
                z.alarm and not (n in self.zones and self.zones[n].alarm) for n, z in zones.items()
            ):
                self._events_due = True
            self.zones.update(zones)
            changed = True
        elif cmd == Cmd.COMMAND_OUTPUT_ACTIVATION:
            self.outputs_on = msg.parse_output_activation(p)
            changed = True
        elif cmd == Cmd.EXIT_DELAY:
            part, status = msg.parse_delay(p)
            if part:
                (self.exit_delay.add if status & 0x80 else self.exit_delay.discard)(part)
                if status & 0x80:
                    self._apply_announced_arm_mode(part)
                changed = True
                self.request_refresh()
        elif cmd == Cmd.ENTRY_DELAY:
            part, status = msg.parse_delay(p)
            if part:
                (self.entry_delay.add if status else self.entry_delay.discard)(part)
                changed = True
                self.request_refresh()
        elif cmd == Cmd.ARMING_DISARMING:
            self._events_due = True
            if len(p) >= 2:
                _, off = msg.read_var(p, 0)
                arm_type = p[off]
                # not "type": the HA event already has a "type" (= "arming")
                self._event("arming", {"mode": ARMING_TYPES.get(arm_type, arm_type)})
                # No partition in the 0232: the 0230 exit delay that follows
                # (about 0.3 s later) tells which partition(s) it applies to.
                mode = ARM_NOTIFICATION_MODES.get(arm_type)
                self._announced_arm_mode = (
                    (int(mode), time.monotonic()) if mode is not None else None
                )
            self.request_refresh()
        elif cmd == Cmd.MISC_ALARM:
            self._events_due = True
            _, off = msg.read_var(p, 0)
            alarm = p[off]
            self._event("blocking_condition", {"condition": MISC_ALARM_TYPES.get(alarm, alarm)})
        elif cmd == Cmd.TROUBLE_DETAIL_NOTIFICATION:
            self._events_due = True
            self._handle_troubles(p)
            self._notify()
            self.request_refresh()
        elif cmd == Cmd.ARMING_PRE_ALERT:
            part, off = msg.read_var(p, 0)
            self._event("arming_pre_alert", {"partition": part, "active": bool(p[off + 1])})
        elif cmd == Cmd.PARTITION_ASSIGNMENT:
            self.user_partitions = msg.parse_partition_assignment(p)
        elif cmd == Cmd.ZONE_ASSIGNMENT:
            part, zones = msg.parse_zone_assignment(p)
            if not part:
                self.user_zones = sorted(zones)
            else:
                self.partition_zones[part] = zones
        elif cmd == Cmd.SYSTEM_CAPABILITIES:
            caps = msg.parse_system_capabilities(p)
            self.info.max_zones = caps.get("zones")
            self.info.max_partitions = caps.get("partitions")
            self.info.max_outputs = caps.get("outputs")
            self.info.max_users = caps.get("users")
        elif cmd == Cmd.SOFTWARE_VERSION:
            msg.parse_software_version(p, self.info)
        elif cmd == Cmd.OPEN_SESSION:
            # device type(1) device id(2) software version(2) protocol(2) ...
            if len(p) >= 5:
                self.info.abs_ip_version = f"{p[3]:02X} {p[4]:02X}"
        elif cmd == Cmd.REQUEST_ACCESS:
            ident, off = p[0], 1
            self.info.identifier = ":".join(f"{b:02X}" for b in p[off : off + ident])
        elif cmd == Cmd.TIME_DATE:
            self.panel_time = msg.decode_datetime(p)
        elif cmd == Cmd.SIGNAL_STRENGTH:
            if len(p) >= 5:
                self.gsm_signal = p[4]
                changed = True
        elif cmd == Cmd.END_SESSION:
            _LOGGER.warning(
                "Absoluta ended the ITv2 session (BOSS or mobile app connected, or ABS-IP restarting)"
            )
            self._ended_by_panel = True
            self._closed_event.set()
            self._fail_waiters(ConnectionFailed("session ended by panel"))
            self._refresh_requested.set()
        if changed:
            self._notify()

    def _handle_troubles(self, p: bytes) -> None:
        off = 0
        while off < len(p):
            dev_type, off = msg.read_var(p, off)
            trouble, off = msg.read_var(p, off)
            number, off = msg.read_var(p, off)
            status = p[off]
            off += 1
            key = (dev_type or 0, trouble or 0, number or 0)
            if status == 0:
                self.active_troubles.pop(key, None)
            elif status in (1, 2):
                self.active_troubles[key] = "trouble" if status == 1 else "memory"
            self._event(
                "trouble",
                {
                    "device_type": dev_type,
                    "trouble_type": trouble,
                    "device_number": number,
                    "status": {0: "restore", 1: "trouble", 2: "memory"}.get(status, status),
                },
            )

    # ------------------------------------------------------------------
    # Session establishment
    # ------------------------------------------------------------------

    async def _handshake(self) -> None:
        self.stage = "open_session"
        panel_open = self._expect(Cmd.OPEN_SESSION)
        panel_access = self._expect(Cmd.REQUEST_ACCESS)
        await self._request(Cmd.OPEN_SESSION, msg.build_open_session())
        self.stage = "wait_panel_open_session"
        await asyncio.wait_for(panel_open, APP_TIMEOUT)
        await self._await_reply_sent(Cmd.OPEN_SESSION)
        self.stage = "request_access"
        await self._request(Cmd.REQUEST_ACCESS, msg.build_request_access())
        self.stage = "wait_panel_request_access"
        await asyncio.wait_for(panel_access, APP_TIMEOUT)
        await self._await_reply_sent(Cmd.REQUEST_ACCESS)
        self.stage = "software_version"
        version = self._expect(Cmd.SOFTWARE_VERSION)
        await self._send_app(Cmd.SOFTWARE_VERSION.to_bytes(2, "big") + msg.OWN_SOFTWARE_VERSION)
        try:
            await asyncio.wait_for(version, APP_TIMEOUT)
        except TimeoutError:
            _LOGGER.warning("Panel did not send its software version")

    async def _login(self) -> None:
        self._pending_own_logins = min(self._pending_own_logins + 1, 3)
        self._events_due = True
        lead_in = self._expect(Cmd.ACCESS_LEVEL_LEAD_IN_OUT)
        part_assign = self._expect(Cmd.PARTITION_ASSIGNMENT)
        zone_assign = self._expect(Cmd.ZONE_ASSIGNMENT)
        try:
            await self._request(Cmd.ENTER_ACCESS_LEVEL, msg.build_enter_access_level(self._pin))
        except CommandFailed as err:
            self._pending_own_logins = max(0, self._pending_own_logins - 1)
            if err.code == RESP_INVALID_ACCESS_CODE and not err.is_command_error:
                raise AuthenticationFailed("invalid user PIN") from err
            raise
        # Login notifications: order is not guaranteed, wait a little for them.
        done, _ = await asyncio.wait({lead_in, part_assign, zone_assign}, timeout=5)
        if lead_in not in done:
            _LOGGER.debug("No Access Level Lead-In received")

    async def _discover(self) -> None:
        # Partitions assigned to the user
        if not self.user_partitions:
            try:
                status = await self._request_status(
                    Cmd.PARTITION_STATUS,
                    msg.build_partition_status_request(list(range(1, MAX_PARTITIONS + 1))),
                )
                self.user_partitions = sorted(status)
            except (TimeoutError, ITv2Error) as err:
                _LOGGER.debug("Partition discovery failed: %s", err)
        # Zones assigned to the user
        if not self.user_zones:
            try:
                data = await self._request(
                    Cmd.COMMAND_REQUEST,
                    msg.build_command_request(Cmd.ZONE_ASSIGNMENT, msg.var_bytes(0)),
                    lambda c, p: p if c == Cmd.ZONE_ASSIGNMENT else None,
                )
                self.user_zones = sorted(msg.parse_zone_assignment(data)[1])
            except (TimeoutError, ITv2Error, ValueError) as err:
                _LOGGER.debug("Zone assignment request failed: %s", err)
        if not self.user_zones:
            count = self.info.max_zones or MAX_ZONES
            _LOGGER.info("Zone assignment unavailable, using zones 1..%d", count)
            self.user_zones = list(range(1, min(count, MAX_ZONES) + 1))
        # NB: do not filter by 0613 "max zones": an Absoluta 16 (fw 3.60.37) reports
        # 16 but has radio zones 17, 18, 20 configured. Missing zones are
        # detected by probing them after the first poll instead.

        # Outputs / remote commands enabled for the user
        try:
            data = await self._request(
                Cmd.SECTION_READ,
                msg.build_section_read(SECTION_ENABLED_OUTPUTS),
                self._section_matcher(SECTION_ENABLED_OUTPUTS),
            )
            enabled = msg.bitmask_to_list(data)
            self.outputs = [n for n in enabled if n <= MAX_OUTPUTS]
            self.remote_commands = [
                n - REMOTE_COMMAND_OUTPUT_OFFSET
                for n in enabled
                if REMOTE_COMMAND_OUTPUT_OFFSET
                < n
                <= REMOTE_COMMAND_OUTPUT_OFFSET + MAX_REMOTE_COMMANDS
            ]
        except (TimeoutError, ITv2Error, ValueError) as err:
            _LOGGER.debug("Enabled outputs read failed: %s", err)
        for part in self.user_partitions:
            if part in self.partition_zones:
                continue
            try:
                await self._request(
                    Cmd.COMMAND_REQUEST,
                    msg.build_command_request(Cmd.ZONE_ASSIGNMENT, msg.var_bytes(part)),
                    lambda c, pl, part=part: (
                        True
                        if c == Cmd.ZONE_ASSIGNMENT and msg.parse_zone_assignment(pl)[0] == part
                        else None
                    ),
                    timeout=4,
                )
            except (TimeoutError, ITv2Error, ValueError) as err:
                _LOGGER.debug("Zones of partition %d not available: %s", part, err)
                break  # not supported by this firmware: don't insist

        if self.outputs:
            with contextlib.suppress(ITv2Error, asyncio.TimeoutError):
                await self._request(
                    Cmd.COMMAND_REQUEST,
                    msg.build_command_request(Cmd.COMMAND_OUTPUT_ACTIVATION, b"\x00"),
                    lambda c, p: True if c == Cmd.COMMAND_OUTPUT_ACTIVATION else None,
                )

        if self._load_labels and not self._labels_loaded:
            await self._read_labels()
            self._labels_loaded = True

    @staticmethod
    def _section_matcher(section: int) -> Callable[[int, bytes], bytes | None]:
        def match(cmd: int, payload: bytes) -> bytes | None:
            if cmd != Cmd.SECTION_READ_RESPONSE:
                return None
            sec, data = msg.parse_section_read_response(payload)
            return data if sec == section else None

        return match

    async def _read_label_range(self, option: int, first: int, last: int) -> list[str]:
        def match(cmd: int, payload: bytes):
            if cmd != Cmd.CONFIGURATION_BROADCAST:
                return None
            cfg = msg.parse_configuration(payload)
            return cfg if cfg.option == option and cfg.first == first else None

        cfg = await self._request(
            Cmd.COMMAND_REQUEST,
            msg.build_command_request(
                Cmd.CONFIGURATION_BROADCAST, msg.build_label_request(option, first, last)
            ),
            match,
            timeout=4,
        )
        return cfg.labels

    async def _read_labels_into(
        self, option: int, items: list[int], offset: int, target: dict[int, str]
    ) -> None:
        """Read labels in blocks; a refused block is retried item by item and a
        refused item is skipped, so one bad block never loses the other labels."""
        for first, count in _runs(items, LABEL_CHUNK):
            try:
                labels = await self._read_label_range(
                    option, first + offset, first + offset + count - 1
                )
            except (TimeoutError, ITv2Error, ValueError) as err:
                _LOGGER.debug("Labels %d/%d+%d refused (%s)", option, first, count, err)
                if count == 1:
                    continue
                for item in range(first, first + count):
                    with contextlib.suppress(TimeoutError, ITv2Error, ValueError):
                        single = await self._read_label_range(option, item + offset, item + offset)
                        if single and single[0]:
                            target[item] = single[0]
                continue
            for i, label in enumerate(labels):
                if label:
                    target[first + i] = label

    async def _read_labels(self) -> None:
        try:
            system = await self._read_label_range(OPT_PARTITION_LABEL, 1, 1)
            self.system_label = system[0] if system and system[0] else None
        except (TimeoutError, ITv2Error, ValueError) as err:
            _LOGGER.debug("System label not available: %s", err)
        await self._read_labels_into(
            OPT_PARTITION_LABEL, self.user_partitions, 1, self.partition_labels
        )
        await self._read_labels_into(OPT_ZONE_LABEL, self.user_zones, 0, self.zone_labels)
        await self._read_labels_into(OPT_OUTPUT_LABEL, self.outputs, 0, self.output_labels)
        await self._read_labels_into(
            OPT_OUTPUT_LABEL, self.remote_commands, MAX_OUTPUTS, self.remote_command_labels
        )
        modes: dict[int, str] = {}
        await self._read_labels_into(OPT_ARMING_MODE_LABEL, [1, 2, 3, 4], 0, modes)
        self.arming_mode_labels = {"ABCD"[k - 1]: v for k, v in modes.items()}

    # ------------------------------------------------------------------
    # Status polling
    # ------------------------------------------------------------------

    async def _request_status(self, cmd: int, data: bytes) -> dict:
        def match(c: int, payload: bytes):
            if c != cmd:
                return None
            if cmd == Cmd.PARTITION_STATUS:
                return msg.parse_partition_status(payload)
            return msg.parse_zone_status(payload)

        timeout = self._status_timeout(cmd)
        start = time.monotonic()
        try:
            result = await self._request(
                Cmd.COMMAND_REQUEST, msg.build_command_request(cmd, data), match, timeout
            )
        except TimeoutError:
            self._status_timeouts[cmd] = self._status_timeouts.get(cmd, 0) + 1
            raise
        self._status_timeouts.pop(cmd, None)
        self._reply_times.setdefault(cmd, deque(maxlen=STATUS_SAMPLES)).append(
            time.monotonic() - start
        )
        return result

    def _status_timeout(self, cmd: int) -> float:
        """Twice the slowest recent reply; the full APP_TIMEOUT until enough
        replies are known and after two timeouts in a row."""
        samples = self._reply_times.get(cmd)
        if (
            self._status_timeouts.get(cmd, 0) >= 2
            or not samples
            or len(samples) < STATUS_SAMPLES // 2
        ):
            return APP_TIMEOUT
        return min(APP_TIMEOUT, max(STATUS_TIMEOUT_MIN, 2 * max(samples)))

    async def refresh(self) -> None:
        """Poll partition and zone status once (and the event log when due)."""
        await self._refresh_status()
        if self._events_supported and (
            self._events_due or time.monotonic() - self._last_events_check > EVENTS_INTERVAL
        ):
            await self.check_events()

    async def read_events(self, first: int = 0, count: int = 5) -> list[ev.PanelEvent]:
        """Read ``count`` log records starting from ``first`` (0 = most recent)."""

        def match(cmd: int, payload: bytes):
            if cmd != Cmd.EVENT_BUFFER_READ_RESPONSE:
                return None
            start, events = ev.parse_event_buffer_response(payload)
            return events if start == first else None

        return await self._request(
            Cmd.EVENT_BUFFER_READ,
            bytes([0x03]) + first.to_bytes(2, "big") + count.to_bytes(2, "big"),
            match,
            timeout=4,
        )

    async def sms_preview(self, count: int = 5) -> bytes:
        """Ask the panel for the preview of its stored SMS (ITv2 0103, mode 0 =
        current group) and return the raw 4103 payload. Read-only diagnostic:
        whether Absoluta / ABS-IP supports it is unknown (not in the Usage Guide);
        a refusal raises CommandFailed with the panel's code."""

        def match(cmd: int, payload: bytes):
            return bytes(payload) if cmd == Cmd.SMS_PREVIEW_READ_RESPONSE else None

        return await self._request(
            Cmd.SMS_PREVIEW_READ, bytes([0x00, count & 0xFF]), match, timeout=6
        )

    async def check_events(self) -> None:
        """Fetch the latest log records and emit the new ones as events."""
        self._events_due = False
        self._last_events_check = time.monotonic()
        try:
            latest = await self.read_events(0, EVENTS_READ)
        except (CommandFailed, TimeoutError, ValueError) as err:
            # A refusal before any successful read means "not supported"; once the
            # log has been read, errors are transient (e.g. 0x19 "command timed
            # out" seen now and then on an Absoluta Plus 48, issue #11).
            if (
                isinstance(err, CommandFailed)
                and err.code != RESP_COMMAND_TIMED_OUT
                and not self._events_initialized
            ):
                _LOGGER.info("Event log not available on this panel (%s)", err)
                self._events_supported = False
                self._restore_arming(None)
                self._notify()
                return
            self._events_failures += 1
            _LOGGER.debug("Event log read failed (%d): %s", self._events_failures, err)
            if self._events_failures >= EVENTS_MAX_FAILURES:
                if not self._events_initialized:
                    _LOGGER.info("Event log does not answer, not reading it anymore")
                    self._events_supported = False
                    self._restore_arming(None)
                    self._notify()
                elif self._events_failures == EVENTS_MAX_FAILURES:
                    _LOGGER.info(
                        "Event log read failed %d times in a row, retrying every %d s",
                        self._events_failures,
                        int(EVENTS_RETRY_INTERVAL),
                    )
                if self._events_initialized:
                    # Back off: next read after EVENTS_RETRY_INTERVAL
                    self._last_events_check += EVENTS_RETRY_INTERVAL - EVENTS_INTERVAL
            return
        self._events_failures = 0
        if not latest:
            self._restore_arming([])
            return
        previous = {e.key for e in self.last_events} | self._own_login_keys
        new = [e for e in latest if e.key not in previous]
        if self._events_initialized and len(new) == len(latest) == EVENTS_READ:
            new += await self._read_older_events(previous)
        if self._pending_own_logins:
            # Each login of this integration is logged by the panel as a "user
            # entry" (Riconosciuto Cod): hide it, one per login.
            for event in new:  # newest first: our login is the latest user entry
                if self._pending_own_logins and ev.is_user_entry(event):
                    self._own_login_keys.add(event.key)
                    self._pending_own_logins -= 1
                    if self._own_login_time is None or (
                        event.timestamp and event.timestamp > self._own_login_time
                    ):
                        self._own_login_sig = (event.where, event.who)
                        self._own_login_time = event.timestamp
            new = [e for e in new if e.key not in self._own_login_keys]
        first_read = not self._events_initialized
        self._events_initialized = True
        self.last_events = []
        for event in latest:
            if self._is_own_login(event):
                # Remember the hidden logins of previous sessions too: they are
                # not in last_events, so without their key the next read would
                # see them as new and fire them as events again (issue #20).
                self._own_login_keys.add(event.key)
            else:
                self.last_events.append(event)
        if len(self._own_login_keys) > 50:
            self._own_login_keys &= {e.key for e in latest}
        if first_read:
            new = []  # do not replay history at start-up
            self._restore_arming(latest)
        for event in reversed(new):  # chronological order
            self._track_inhibited_zone(event)
            self._event(
                "log",
                {
                    "text": event.text(True),
                    "text_en": event.text(False),
                    "event_id": f"0x{event.event_id:04X}",
                    "class": event.cls,
                    "restore": event.restore,
                    "zone": event.zone,
                    "zone_label": self.zone_labels.get(event.zone) if event.zone else None,
                    "partitions": list(event.partitions),
                    "timestamp": event.timestamp.isoformat() if event.timestamp else None,
                },
            )
        if new or first_read:
            self._notify()

    def _is_own_login(self, event: ev.PanelEvent) -> bool:
        """This integration's login, of this session or of a previous one (same
        WHERE/WHO, not newer than the current login): e.g. after an HA restart."""
        if event.key in self._own_login_keys:
            return True
        return (
            ev.is_user_entry(event)
            and self._own_login_sig == (event.where, event.who)
            and event.timestamp is not None
            and self._own_login_time is not None
            and event.timestamp <= self._own_login_time
        )

    async def _read_older_events(self, known: set[bytes]) -> list[ev.PanelEvent]:
        """All of the last read was new: read older records until a known one."""
        older: list[ev.PanelEvent] = []
        first = EVENTS_READ
        while first < EVENTS_CATCHUP_MAX:
            try:
                batch = await self.read_events(first, EVENTS_READ)
            except (CommandFailed, TimeoutError, ValueError) as err:
                _LOGGER.debug("Reading older event log records failed: %s", err)
                break
            for event in batch:
                if event.key in known:
                    return older
                older.append(event)
            if len(batch) < EVENTS_READ:
                break
            first += EVENTS_READ
        return older

    async def sync_time(self, now: dt.datetime) -> None:
        """Set the panel clock (Time and Date Write 0741). ``now`` is local time."""
        await self._request(Cmd.TIME_DATE_WRITE, msg.encode_datetime(now))
        self.panel_time = now.replace(tzinfo=None, microsecond=0)
        self._notify()

    def open_zones(self, partition: int = 0) -> list[int]:
        """Open, not bypassed zones (of one partition, when known)."""
        zones = self.partition_zones.get(partition) if partition else None
        return [
            z
            for z, st in sorted(self.zones.items())
            if st.open and not st.bypassed and (zones is None or z in zones)
        ]

    async def _refresh_status(self) -> None:
        """Poll zone status, then partition status when due."""
        before = {z: st.raw for z, st in self.zones.items()}
        changed = True
        try:
            await self._refresh_zones()
            changed = {z: st.raw for z, st in self.zones.items()} != before
        finally:
            if changed:
                self._partitions_stale = True
        if self.user_partitions and (
            self._partitions_due
            or (self._partitions_stale and not changed)
            or time.monotonic() - self._last_partition_read
            >= max(self.poll_interval, PARTITION_POLL_INTERVAL)
        ):
            await self._request_status(
                Cmd.PARTITION_STATUS, msg.build_partition_status_request(self.user_partitions)
            )
            self._partitions_due = False
            self._partitions_stale = False

    async def _refresh_zones(self) -> None:
        run_len = 1 if self._single_zone_mode else MAX_ZONE_RUN
        zones = [z for z in self.user_zones if z not in self.invalid_zones]
        # Some panels answer any zone request with the status of all their zones
        # (e.g. Absoluta Plus: zones 1..48): skip runs already covered by a reply.
        covered: set[int] = set()
        for first, count in _runs(zones, run_len):
            if all(z in covered for z in range(first, first + count) if z in zones):
                continue
            try:
                request = msg.build_zone_status_request(first, count)
                try:
                    got = await self._request_status(Cmd.ZONE_STATUS, request)
                except TimeoutError:
                    if count == 1:
                        raise
                    # One lost reply is not enough to give up multi-zone reads
                    _LOGGER.debug(
                        "Zone status %d..%d unanswered, retrying", first, first + count - 1
                    )
                    got = await self._request_status(Cmd.ZONE_STATUS, request)
                if count > 1:
                    self._multi_zone_answered = True
                covered.update(got)
                # Some panels truncate multi-zone answers (e.g. to 16 zones):
                # read the zones left out one by one.
                for zone in range(first, first + count):
                    if zone not in got and zone in zones:
                        covered.update(await self._read_single_zone(zone))
                continue
            except CommandFailed as err:
                if count == 1:
                    self._zone_unavailable(first, err)
                    continue
                _LOGGER.debug(
                    "Zone status %d..%d refused (%s), probing singly", first, first + count - 1, err
                )
            except TimeoutError:
                if count == 1:
                    self._zone_timeout(first)
                    continue
                if self._multi_zone_answered:
                    # Two lost replies in a row on a panel that does answer
                    # multi-zone requests: keep them, count it as unanswered.
                    raise
                _LOGGER.warning(
                    "Panel did not answer a multi-zone status request, "
                    "switching to single-zone polling"
                )
                self._single_zone_mode = True
            for zone in range(first, first + count):
                if zone in zones and zone not in covered:
                    covered.update(await self._read_single_zone(zone))

    async def _read_single_zone(self, zone: int) -> dict:
        try:
            got = await self._request_status(
                Cmd.ZONE_STATUS, msg.build_zone_status_request(zone, 1)
            )
            if zone not in got:
                self._zone_unavailable(zone, f"answer did not include it: zones {sorted(got)}")
            return got
        except CommandFailed as err:
            self._zone_unavailable(zone, err)
        except TimeoutError:
            self._zone_timeout(zone)
        return {}

    async def _probe_missing_zones(self) -> None:
        """Zones still without status after the first poll are checked one by one."""
        for zone in [z for z in self.user_zones if z not in self.zones]:
            if zone not in self.invalid_zones:
                await self._read_single_zone(zone)

    def _zone_unavailable(self, zone: int, reason: object) -> None:
        """The panel refuses to report this zone: it does not exist on this model."""
        if zone not in self.invalid_zones:
            _LOGGER.warning(
                "Zone %d is assigned to the user but the panel does not report its status "
                "(%s); ignoring it. The ABS-IP reports status only up to the model's zone "
                "limit (%s)",
                zone,
                reason,
                self.info.max_zones or "unknown",
            )
            self.invalid_zones.add(zone)
            self.invalid_zone_reasons[zone] = str(reason)

    def _zone_timeout(self, zone: int) -> None:
        # A zone that never answered is treated as missing; one that used to
        # answer means the link is in trouble.
        if zone in self.zones:
            raise TimeoutError(f"no status for zone {zone}")
        self._zone_unavailable(zone, "no answer")

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    def _targets(self, partition: int) -> list[int]:
        return list(self.user_partitions) if not partition else [partition]

    async def arm(self, partition: int, mode: int = ArmMode.AWAY) -> None:
        """Arm a partition (0 = all partitions of the logged user).

        Arming all partitions with some of them not ready (e.g. a zone open) is
        answered with 0502 0x01, but the panel still arms the ready ones (seen on
        an Absoluta 16 fw 3.60.37): in that case PartiallyArmed is raised.
        """
        armed_before = set(self._armed_partitions())
        try:
            await self._request(Cmd.PARTITION_ARM, msg.build_arm(partition, int(mode)))
        except CommandFailed as err:
            if partition or err.is_command_error or err.code not in (0x01, 0x04):
                raise
            armed = await self._armed_after_refusal(armed_before)
            if not set(armed) - armed_before:
                raise
            self._notify()
            raise PartiallyArmed(
                armed, [p for p in self.user_partitions if p not in armed]
            ) from err
        # The panel accepted the command: show the exit delay right away,
        # the real status follows with the 0812 notification / next poll.
        self._last_ha_arm = time.monotonic()
        for part in self._targets(partition):
            self.arming_requested.add(part)
            self._arming_requested_at[part] = self._last_ha_arm
            self.arming_modes[part] = int(mode)
            self._arming_origin[part] = ARMED_FROM_HA
        self._notify()
        self.request_refresh()

    def _armed_partitions(self) -> list[int]:
        return [
            p
            for p in self.user_partitions
            if p in self.exit_delay or (p in self.partitions and self.partitions[p].armed)
        ]

    def _apply_announced_arm_mode(self, partition: int) -> None:
        """Exit delay started, or partition just seen armed: take the mode of the
        0232 just received, if any (arming from a keypad / app: not sent by this
        client). A custom mode can arm several partitions (issue #17), some of
        them without an exit delay, and the 0232 does not name them."""
        announced = self._announced_arm_mode
        if (
            announced is not None
            and partition not in self.arming_modes
            and time.monotonic() - announced[1] <= ARM_ANNOUNCE_WINDOW
        ):
            self.arming_modes[partition] = announced[0]
            # The panel also announces (0232) the armings we sent: a partition
            # whose mode was cleared by an early 0812 (partial modes, issue #17)
            # is ours when the 0232 came right after our command.
            ours = 0 <= announced[1] - self._last_ha_arm <= ARM_ANNOUNCE_WINDOW
            self._arming_origin[partition] = ARMED_FROM_HA if ours else ARMED_FROM_PANEL

    def arming_snapshot(self) -> dict:
        """Arm modes / origins and the event log seen, to survive a restart of
        Home Assistant (after which the panel only says "armed", not how)."""
        return {
            "modes": {str(p): m for p, m in self.arming_modes.items()},
            "origins": {str(p): o for p, o in self._arming_origin.items()},
            "keys": [e.key.hex() for e in self.last_events],
        }

    def load_arming_snapshot(self, data: dict | None) -> None:
        """Remember the snapshot saved before the restart (applied by check_events)."""
        if not isinstance(data, dict):
            return
        try:
            modes = {int(p): int(m) for p, m in (data.get("modes") or {}).items()}
            origins = {int(p): str(o) for p, o in (data.get("origins") or {}).items()}
            keys = {str(k) for k in (data.get("keys") or [])}
        except (TypeError, ValueError):
            return
        if modes:
            self._restore = {"modes": modes, "origins": origins, "keys": keys}

    def _restore_arming(self, latest: list[ev.PanelEvent] | None) -> None:
        """Give back the mode of partitions armed before the restart.

        Skipped when the event log shows an arming / disarming newer than the
        saved snapshot (someone changed it while Home Assistant was down). With
        no event log (``latest`` None) the snapshot is trusted, and the
        stay / away flags of the partition must still match.
        """
        restore, self._restore = self._restore, None
        if restore is None:
            return
        if latest is not None and any(
            e.key.hex() not in restore["keys"] and (e.cls, e.code) in ev.ARMING_RECORDS
            for e in latest
        ):
            _LOGGER.debug("Arming changed while Home Assistant was down: mode not restored")
            return
        for part, mode in restore["modes"].items():
            st = self.partitions.get(part)
            if part in self.arming_modes or st is None or not st.armed:
                continue
            base = mode & 0x7F
            if (base == 0x01 and not st.stay) or (base == 0x02 and not st.away):
                continue
            self.arming_modes[part] = mode
            self._arming_origin[part] = restore["origins"].get(part, ARMED_FROM_PANEL)
            _LOGGER.debug("Arming mode of partition %d restored: 0x%02X", part, mode)

    def arming_mode(self, partition: int) -> tuple[str, bool] | None:
        """Arm mode in progress for a partition and whether it is a forced one.

        From the command sent by this client or the 0232 notification that
        precedes the exit delay (keypad, app); otherwise only away / stay /
        night, from the 0812 flags while the partition is armed.
        """
        mode = self.arming_modes.get(partition)
        if mode is not None:
            name = ARM_MODE_NAMES.get(mode & 0x7F)
            return (name, bool(mode & 0x80)) if name else None
        st = self.partitions.get(partition)
        if st is not None and st.armed:
            for name in ("away", "stay", "night"):
                if getattr(st, name):
                    return name, False
        return None

    def armed_from(self, partition: int) -> str | None:
        """Where the arming of a partition came from, while it is armed or arming:
        ARMED_FROM_HA (command sent by this client) or ARMED_FROM_PANEL (announced
        by the panel: keypad, Bentel app or cloud, which cannot be told apart);
        None when unknown (e.g. already armed when Home Assistant started, or a
        type of arming the 0232 notification does not map)."""
        if partition not in self.arming_modes:
            return None
        return self._arming_origin.get(partition)

    def bypassed_zones(self, partition: int = 0) -> list[int]:
        """Bypassed zones (of one partition, when known): zones with the 0811
        bypass bit plus zones inhibited / isolated according to the event log.
        Zones above 16 on an Absoluta 16 have no status over ITv2, so they are
        only known from the event log (not after an HA restart)."""
        zones = self.partition_zones.get(partition) if partition else None
        found = {z for z, st in self.zones.items() if st.bypassed and (zones is None or z in zones)}
        for z, parts in self.inhibited_zones.items():
            if not partition or partition in parts or (zones is not None and z in zones):
                found.add(z)
        return sorted(found)

    def _track_inhibited_zone(self, event: ev.PanelEvent) -> None:
        """Follow "Zone Inhibit" (4/0x02) and "Zone Isolated" (4/0x03) events."""
        if event.cls != 4 or event.code not in (0x02, 0x03) or not event.zone:
            return
        if event.restore:
            self.inhibited_zones.pop(event.zone, None)
        else:
            self.inhibited_zones[event.zone] = tuple(event.partitions)

    async def _armed_after_refusal(self, armed_before: set[int]) -> list[int]:
        """Partitions armed (or in exit delay) after a refused arm-all.

        The panel arms the ready partitions some time after the 0502: 0.5 s
        to 4 s on an Absoluta 16 (fw 3.60.37). Wait for the exit-delay (0230) /
        status (0812) notifications, then read the final status once.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + ARM_SETTLE_TIME
        while not set(self._armed_partitions()) - armed_before:
            if loop.time() >= deadline:
                break
            await asyncio.sleep(0.25)
        else:
            await asyncio.sleep(1.0)  # the 0230 of the other partitions follow
        with contextlib.suppress(ITv2Error, TimeoutError):
            await self._request_status(
                Cmd.PARTITION_STATUS, msg.build_partition_status_request(self.user_partitions)
            )
        return self._armed_partitions()

    async def disarm(self, partition: int) -> None:
        await self._request(Cmd.PARTITION_DISARM, msg.build_disarm(partition))
        # Accepted: reflect it immediately (bytes 1-2 reset, keep byte 3)
        for part in self._targets(partition):
            old = self.partitions.get(part)
            if old is not None and old.armed:
                raw = bytearray(old.raw)
                raw[0] = 0x02  # disarmed, ready
                if len(raw) > 1:
                    raw[1] &= ~0x41 & 0xFF  # clear alarm / siren
                self.partitions[part] = msg.PartitionStatus(bytes(raw))
                self._disarmed_at[part] = time.monotonic()
            self.exit_delay.discard(part)
            self.entry_delay.discard(part)
            self.arming_requested.discard(part)
            self.arming_modes.pop(part, None)
            self._arming_origin.pop(part, None)
        self._notify()
        self.request_refresh()

    async def set_zone_bypass(self, zone: int, bypass: bool) -> None:
        """Bypass / un-bypass a zone (Single Zone Bypass Write 074A).

        Absoluta applies programming writes only when the user logs out, and
        the ABS-IP closes the TCP session after the log-out (seen on fw
        3.60.37). So: write, Exit Access Level (0401), then an immediate,
        planned reconnection handled by the supervisor (no error, no
        "unavailable" flicker).

        Bypasses are serialised and wait for the session to be fully up: a
        second bypass sent right after the reconnection (toggling a switch on
        and off) would log out in the middle of the discovery, the ABS-IP
        would drop the session, the entities would turn unavailable and the
        change could be lost (issue #17).
        """
        async with self._bypass_lock:
            if self._supervisor is not None and not self._session_ready.is_set():
                try:
                    await asyncio.wait_for(self._session_ready.wait(), BYPASS_READY_TIMEOUT)
                except TimeoutError as err:
                    raise ConnectionFailed("panel not connected") from err
            await self._set_zone_bypass(zone, bypass)

    async def _set_zone_bypass(self, zone: int, bypass: bool) -> None:
        await self._request(
            Cmd.SINGLE_ZONE_BYPASS_WRITE,
            b"\x00" + msg.var_bytes(zone) + bytes([0x01 if bypass else 0x00]),
        )
        status = self.zones.get(zone)
        if status is not None:
            raw = (status.raw | 0x80) if bypass else (status.raw & 0x7F)
            self.zones[zone] = msg.ZoneStatus(raw)
        self._notify()
        self._reconnect_now = True
        with contextlib.suppress(ITv2Error, TimeoutError):
            await self._request(Cmd.EXIT_ACCESS_LEVEL, b"\x00", timeout=3)
        self._session_ready.clear()
        if self._supervisor is None:
            # Not running under the supervisor (e.g. scripts): reconnect inline
            await self._close_transport()
            self._reconnect_now = False
            await self.connect()
            return
        # Wake the poll loop so the supervisor reconnects right away
        self._closed_event.set()
        self._refresh_requested.set()

    async def set_output(self, output: int, on: bool) -> None:
        await self._request(Cmd.COMMAND_OUTPUT, msg.build_command_output(output, on))
        if on:
            self.outputs_on.add(output)
        else:
            self.outputs_on.discard(output)
        self._notify()

    async def trigger_remote_command(self, number: int, on: bool = True) -> None:
        """Activate (or deactivate) a remote command. ITv2 gives no state for
        remote commands: deactivating matters only for latched actions."""
        await self._request(
            Cmd.COMMAND_OUTPUT,
            msg.build_command_output(REMOTE_COMMAND_OUTPUT_OFFSET + number, on),
        )

    async def user_activity(self, activity: int) -> None:
        await self._request(Cmd.USER_ACTIVITY, msg.build_user_activity(int(activity)))
        self.request_refresh()
