"""Local RS04 firmware updates over an exclusively acquired USB-CAN channel."""

from __future__ import annotations

from collections.abc import Callable
import struct
import time
from typing import Protocol
import zlib

from easymotor.services.firmware_image import BootloaderImage, FirmwareImage, inspect_bootloader, inspect_firmware

__all__ = ["BootloaderImage", "FirmwareImage", "format_version", "inspect_bootloader", "inspect_firmware",
           "probe", "install", "factory_install"]

APP, BOOT, RAM = 1, 2, 3
HOST_ID = 0xFD
DEFAULT_NODE = 0x7f
HELLO, UID, ENTER, BEGIN, DATA, COMMIT = range(1, 7)
CAPS, BOOT_BEGIN, BOOT_DATA, FACTORY_PREPARE, FACTORY_GO, RAM_STATUS, RAM_DATA, RAM_FINISH, RAM_META = range(7, 16)
Progress = Callable[[str, int, int], None]
Identity = tuple[int, int, bytes]


def format_version(value: int) -> str:
    """Decode an RS04 version for display, preserving untagged build numbers."""
    if value >> 24 == 0x80:
        return f"V{(value >> 16) & 0xff}.{(value >> 8) & 0xff}.{value & 0xff}"
    return str(value)


class FirmwareChannel(Protocol):
    def send(self, can_id: int, payload: bytes) -> None: ...
    def receive(self, can_ids: set[int], timeout: float) -> tuple[int, bytes]: ...


class _Session:
    def __init__(self, channel: FirmwareChannel, node: int):
        if not 0 <= node <= 127:
            raise ValueError("Firmware updates require a unicast node ID (0..127).")
        self.channel = channel
        self.node = node

    def send(self, opcode: int, data: bytes) -> None:
        self.channel.send(30 << 24 | opcode << 16 | HOST_ID << 8 | self.node, data)

    def reply(self, opcode: int, timeout: float) -> bytes:
        reply_id = 31 << 24 | opcode << 16 | self.node << 8 | HOST_ID
        can_id, data = self.channel.receive({reply_id}, timeout)
        if can_id != reply_id or len(data) != 8:
            raise ValueError("Invalid RS04 boot protocol reply.")
        return data

    def identify(self) -> Identity:
        self.send(HELLO, bytes(8))
        mode, proto, profile, _, version = struct.unpack("<BBBBI", self.reply(HELLO, 0.4))
        if mode not in (APP, BOOT, RAM) or (proto, profile) != (1, 1):
            raise ValueError(f"Incompatible boot protocol or hardware profile: {mode}/{proto}/{profile}.")
        self.send(UID, bytes(8))
        return mode, version, self.reply(UID, 0.4)

    def wait_for(self, uid: bytes, mode: int | None, timeout: float) -> Identity:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                device = self.identify()
                if device[2] != uid:
                    raise ValueError("Device UID changed. Read the device again.")
                if mode is None or device[0] == mode:
                    return device
            except TimeoutError:
                pass
            time.sleep(0.03)
        raise TimeoutError(f"Node {self.node} did not respond in the expected mode.")

    def control(self, opcode: int, data: bytes, timeout: float) -> int:
        self.send(opcode, data)
        status, value = struct.unpack("<B3xI", self.reply(opcode, timeout))
        if status:
            raise ValueError(f"Device rejected command {opcode} (status {status}, offset {value}).")
        return value

    def upload(self, image: bytes, offset: int, report: Progress, *, opcode=DATA, stage="transferring") -> None:
        length = len(image)
        if offset > length or offset % 4:
            raise ValueError(f"Invalid staging offset {offset}.")
        confirmed = sent = high_water = offset
        max_window = 24 if opcode == DATA else 3
        window = max_window
        recover_at = 0
        last_report = confirmed
        last_progress = time.monotonic()
        report(stage, confirmed, length)
        while confirmed < length:
            # Refill in bursts to amortize USB scheduling across several CAN frames.
            limit = min(length, confirmed + 4 * window) if sent - confirmed <= 2 * window else sent
            while sent < limit:
                self.send(opcode, struct.pack("<I", sent) + image[sent:sent + 4])
                sent += 4
            high_water = max(sent, high_water)
            try:
                status, offset = struct.unpack("<B3xI", self.reply(opcode, 0.4))
            except TimeoutError:
                status, offset = 2, confirmed
            if offset > high_water or offset % 4 or status not in (0, 2):
                raise ValueError(f"Device rejected firmware data (status {status}, offset {offset}).")
            if offset > confirmed:
                confirmed = offset
                sent = max(sent, confirmed)
                if recover_at and confirmed >= recover_at:
                    window = min(max_window, window * 2)
                    recover_at = confirmed + 256 if window < max_window else 0
                last_progress = time.monotonic()
                if confirmed - last_report >= 256 or confirmed == length:
                    report(stage, confirmed, length)
                    last_report = confirmed
            elif time.monotonic() - last_progress >= 6:
                raise TimeoutError(f"Transfer stalled at byte {confirmed}. Reconnect and retry.")
            if status == 2 and offset >= confirmed:
                # An offset NAK or lost ACK reduces the window to one word.
                sent = confirmed
                window = max(1, window // 2)
                recover_at = confirmed + 256

    def enter_boot(self, uid: bytes, mode: int) -> None:
        if mode == APP:
            try:
                self.control(ENTER, uid, 4)
            except TimeoutError:
                pass  # Reset may follow the App's reply immediately.
            self.wait_for(uid, BOOT, 15)
        elif mode != BOOT:
            raise ValueError("RAM recovery is in progress. Select full erase to resume the original App BIN.")
        self.control(ENTER, uid, 1)

    def stage(self, image: bytes, descriptor: bytes, begin: int, data: int, progress: Progress, stage: str):
        for attempt in range(3):
            try:
                offset = self.control(begin, descriptor, 5)
                break
            except TimeoutError:
                if attempt == 2:
                    raise
        self.upload(image, offset, progress, opcode=data, stage=stage)


def probe(channel: FirmwareChannel, node: int) -> Identity:
    """Read current mode, version, and eight-byte wire UID without opening a write session."""
    return _Session(channel, node).identify()


def details(channel, node):
    session = _Session(channel, node)
    session.send(16, bytes(8))
    try:
        return struct.unpack("<II", session.reply(16, 0.6))
    except TimeoutError:
        return None, 0


def install(channel: FirmwareChannel, node: int, uid: bytes, verified: FirmwareImage,
            progress: Progress, *, clear_config=False) -> Identity:
    if not isinstance(verified, FirmwareImage) or len(uid) != 8:
        raise ValueError("A verified firmware image and an eight-byte target UID are required.")
    session = _Session(channel, node)
    image = verified.data
    length = len(image)
    progress("matching", 0, length)
    start_mode, _, _ = session.wait_for(uid, None, 8)
    progress("entering", 0, length)
    session.enter_boot(uid, start_mode)
    descriptor = struct.pack("<II", length, zlib.crc32(image))
    if clear_config:
        _check_factory_address(channel, node, uid)
        if details(channel, node)[0] is None:
            raise ValueError("Installed Bootloader does not support clearing configuration.")
    session.stage(image, descriptor, BEGIN, DATA, progress, "transferring")
    progress("installing", length, length)
    try:
        session.control(17 if clear_config else COMMIT, descriptor, 10)
    except TimeoutError:
        pass  # A successful reboot can precede delivery of the final ACK.
    identity = (_Session(channel, DEFAULT_NODE) if clear_config else session).wait_for(uid, APP, 25)
    if identity[1] != verified.version:
        raise ValueError(f"Expected App version {format_version(verified.version)}, "
                         f"received {format_version(identity[1])}.")
    progress("verified", length, length)
    return identity


def _check_factory_address(channel, node: int, uid: bytes) -> None:
    # Type 0 is also supported by older firmware that has no upgrade protocol.
    for address in dict.fromkeys((node, DEFAULT_NODE)):
        ids = {address << 8 | reply_to for reply_to in (HOST_ID, 0xfe)}
        seen = set()
        for _ in range(2):
            channel.send(HOST_ID << 8 | address, bytes(8))
            deadline = time.monotonic() + 0.25
            while (left := deadline - time.monotonic()) > 0:
                try:
                    _, responder = channel.receive(ids, left)
                except TimeoutError:
                    break
                seen.add(responder)
        if address == node and seen != {uid}:
            raise ValueError(f"Cannot uniquely identify the selected UID at CAN node {node}.")
        if address != node and seen:
            raise ValueError("Default CAN node 127 is already occupied. Isolate the target and retry.")


def _resume_factory(session, uid, app, descriptor, progress, mark_finish):
    """Resume on the old node until FINISH; the new App subsequently reports on 127."""
    session.wait_for(uid, RAM, 40)
    session.send(RAM_META, bytes(8))
    if session.reply(RAM_META, 2) != descriptor:
        raise ValueError("RAM recovery requires the same signed App BIN used before erasing.")
    offset = session.control(RAM_STATUS, bytes(8), 3)
    session.upload(app.data, offset, progress, opcode=RAM_DATA, stage="restoring")
    progress("installing", len(app.data), len(app.data))
    mark_finish()
    try:
        session.control(RAM_FINISH, descriptor, 20)
    except TimeoutError:
        pass  # A successful reset can precede delivery of the last reply.
    identity = _Session(session.channel, DEFAULT_NODE).wait_for(uid, APP, 25)
    if identity[1] != app.version:
        raise ValueError(f"Expected App version {format_version(app.version)}, "
                         f"received {format_version(identity[1])}.")
    _check_factory_address(session.channel, DEFAULT_NODE, uid)
    progress("verified", len(app.data), len(app.data))
    return identity


def factory_install(channel, node: int, uid: bytes, app: FirmwareImage, boot: BootloaderImage | None,
                    progress: Progress, *, resume_only=False, finish_sent=False,
                    mark_go=lambda: None, mark_finish=lambda: None) -> Identity:
    """Explicit full-chip replacement; never repeat GO after a lost acknowledgment."""
    if not isinstance(app, FirmwareImage) or len(uid) != 8:
        raise ValueError("A verified App BIN and an eight-byte target UID are required.")
    session = _Session(channel, node)
    descriptor = struct.pack("<II", len(app.data), zlib.crc32(app.data))
    progress("matching", 0, len(app.data))
    if resume_only and finish_sent:
        try:
            mode, version, actual = probe(channel, DEFAULT_NODE)
        except TimeoutError:
            pass
        else:
            if actual != uid:
                raise ValueError("A different UID responded on node 127.")
            if mode == APP and version == app.version:
                _check_factory_address(channel, DEFAULT_NODE, uid)
                progress("verified", len(app.data), len(app.data))
                return mode, version, actual
    if resume_only:
        return _resume_factory(session, uid, app, descriptor, progress, mark_finish)

    mode, _, _ = session.wait_for(uid, None, 8)
    if mode == RAM:
        mark_go()
        return _resume_factory(session, uid, app, descriptor, progress, mark_finish)
    if not isinstance(boot, BootloaderImage):
        raise ValueError("Full erase requires a signed RS04 Bootloader BIN.")
    _check_factory_address(channel, node, uid)
    progress("entering", 0, len(app.data))
    session.enter_boot(uid, mode)
    try:
        capabilities = session.control(CAPS, bytes(8), 2)
    except TimeoutError as exc:
        raise ValueError("The installed Bootloader does not advertise full-chip CAN erase support.") from exc
    if not capabilities & 1:
        raise ValueError("The installed Bootloader does not support full-chip CAN erase.")
    session.stage(app.data, descriptor, BEGIN, DATA, progress, "staging_app")
    boot_descriptor = struct.pack("<II", len(boot.data), zlib.crc32(boot.data))
    session.stage(boot.data, boot_descriptor, BOOT_BEGIN, BOOT_DATA, progress, "staging_boot")
    progress("preparing", len(boot.data), len(boot.data))
    session.control(FACTORY_PREPARE, descriptor, 25)
    session.wait_for(uid, BOOT, 5)
    _check_factory_address(channel, node, uid)
    mark_go()
    progress("erasing", 0, len(app.data))
    try:
        session.control(FACTORY_GO, uid, 2)
    except TimeoutError:
        pass  # The RAM worker may already own CAN. GO must only be sent once.
    return _resume_factory(session, uid, app, descriptor, progress, mark_finish)
