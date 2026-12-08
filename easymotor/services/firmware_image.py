"""Authenticate signed DisGaN RS04 images with Windows CNG."""

from __future__ import annotations

import ctypes
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
import struct


APP_BASE = 0x08010000
SLOT_SIZE = 192 * 1024
FOOTER_SIZE = 128
# Uncompressed X and Y of the public P-256 point provisioned in the RS04 Bootloader.
RS04_PUBLIC_XY = bytes.fromhex(
    "05264ee494973277076f88e6b0215fdf33e556e92b64119d53bc1b99a8335f4e"
    "10b1b3e90e6344c64c1b2ad165bdb1a81b7f3a6e37fca6239563a3ad5f060085"
)


def _verify_signature(descriptor: bytes, signature: bytes) -> None:
    if os.name != "nt":
        raise OSError("Firmware signature verification requires Windows CNG.")
    # BCRYPT_ECCPUBLIC_BLOB carries the ECDSA P-256 magic and 32-byte coordinates.
    public_blob = struct.pack("<4sI", b"ECS1", 32) + RS04_PUBLIC_XY
    digest = hashlib.sha256(descriptor).digest()
    cng = ctypes.WinDLL("bcrypt.dll", winmode=0x00000800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    pointer = ctypes.c_void_p
    output = ctypes.POINTER(pointer)
    size = ctypes.c_uint32
    text = ctypes.c_wchar_p
    cng.BCryptOpenAlgorithmProvider.argtypes = [output, text, text, size]
    cng.BCryptImportKeyPair.argtypes = [pointer, pointer, text, output, pointer, size, size]
    cng.BCryptVerifySignature.argtypes = [pointer, pointer, pointer, size, pointer, size, size]
    cng.BCryptDestroyKey.argtypes = [pointer]
    cng.BCryptCloseAlgorithmProvider.argtypes = [pointer, size]
    provider = pointer()
    key = pointer()

    def check(status: int) -> None:
        if status < 0:
            raise OSError(f"Windows CNG returned 0x{status & 0xffffffff:08X}.")

    check(cng.BCryptOpenAlgorithmProvider(ctypes.byref(provider), "ECDSA_P256", None, 0))
    try:
        check(cng.BCryptImportKeyPair(provider, None, "ECCPUBLICBLOB", ctypes.byref(key),
                                      public_blob, len(public_blob), 0))
        status = cng.BCryptVerifySignature(key, None, digest, len(digest),
                                           signature, len(signature), 0)
        if status & 0xffffffff == 0xC000A000:  # STATUS_INVALID_SIGNATURE
            raise ValueError("Firmware signature does not match the trusted RS04 key.")
        check(status)
    finally:
        if key:
            cng.BCryptDestroyKey(key)
        cng.BCryptCloseAlgorithmProvider(provider, 0)


@dataclass(frozen=True, init=False)
class _SignedImage:
    data: bytes
    version: int

    def __init__(self, data: bytes):
        data = bytes(data)
        if not 144 <= len(data) <= self.slot_size or len(data) % 16:
            raise ValueError("Invalid RS04 firmware size.")
        footer = data[-FOOTER_SIZE:]
        magic, fmt, profile, min_boot, base, size, version = struct.unpack_from("<8s6I", footer)
        if (magic, fmt, profile, min_boot, base, size) != (
                self.magic, 1, 1, 1, self.base, len(data) - FOOTER_SIZE) or not version:
            raise ValueError("Incompatible RS04 hardware profile or image descriptor.")
        if self.magic == b"RS04BL01" and version >> 24 != 0x80:
            raise ValueError("Invalid RS04 Bootloader release version.")
        sp, reset = struct.unpack_from("<II", data)
        if not (0x20000000 < sp <= 0x2001BFF0 and sp % 8 == 0 and reset & 1
                and self.base <= (reset & ~1) < self.base + size):
            raise ValueError("Firmware vectors are outside the selected RS04 slot.")
        if hashlib.sha256(data[:size]).digest() != footer[32:64]:
            raise ValueError("RS04 firmware digest mismatch.")
        _verify_signature(footer[:64], footer[64:])
        object.__setattr__(self, "data", data)
        object.__setattr__(self, "version", version)


class FirmwareImage(_SignedImage):
    magic = b"RS04CB01"
    base = APP_BASE
    slot_size = SLOT_SIZE


class BootloaderImage(_SignedImage):
    magic = b"RS04BL01"
    base = 0x08000000
    slot_size = 64 * 1024


def inspect_firmware(path: Path) -> FirmwareImage:
    with Path(path).open("rb") as stream:
        return FirmwareImage(stream.read(SLOT_SIZE + 1))


def inspect_bootloader(path: Path) -> BootloaderImage:
    with Path(path).open("rb") as stream:
        return BootloaderImage(stream.read(BootloaderImage.slot_size + 1))
