import os
from collections import deque
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

from easymotor.services import firmware_image, firmware_update as fw


# Self-contained synthetic image and the public half of its disposable signing key.
TEST_POINT = bytes.fromhex(
    "12af680532fe47db37550e856e6b3f6135454657218266e7cf46afe065ce474c2"
    "7e50b3722bfa869a08b275c11aa83b5d0bdfcadc47f2290f14be99f328a9b50"
)
TEST_BIN = bytes.fromhex(
    "0010002009000108666978747572652e52533034434230310100000001000000"
    "010000000000010810000000650000004075c50fd9b5360dec766fc793b53ba6"
    "50b1038937c0d7bcd9ad4cbc40cb4c70b50c0db27bd5da6e584abc3c644e8d6b4"
    "501a78d08b6a5867d769de6522dfd8cb841edd06a991f7988f1f28ca9af784ed"
    "3e890216ec7317cc30e806de5ee62a2"
)
BOOT_POINT = bytes.fromhex(
    "78dbd29e1d2891d48ea049a94d6a050a4a806af485ba81a03de95ac17b719cca"
    "3f6a3c42ffcab39a7cae8eaad376b3223ab7403fdba798bc8e9aa32fa7401798"
)
BOOT_BIN = bytes.fromhex(
    "0010002009000008626f6f747374756252533034424c30310100000001000000"
    "01000000000000081000000000000180a73784ee99a74e51b7d2e989c4cd7164"
    "8112fd1b607c8f3fb17d573cbb27d274644a223b696f320356314c5b9e73479"
    "c8d3eb7f6ae179f642f890a4379bf837f35e49bd3f489b65439a20e52c72a94"
    "1483b1b961e59d20bce88809386943668d"
)


class FirmwareImageTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "RS04 signature verification uses Windows CNG")
    def test_bootloader_signature_vectors_and_type_are_checked(self):
        with patch.object(firmware_image, "RS04_PUBLIC_XY", BOOT_POINT):
            self.assertEqual(fw.BootloaderImage(BOOT_BIN).version, 0x80010000)
            for pos, error in ((-1, "signature"), (4, "vectors"), (12, "digest"), (-128, "descriptor")):
                bad = bytearray(BOOT_BIN)
                bad[pos] ^= 1
                with self.subTest(pos=pos), self.assertRaisesRegex(ValueError, error):
                    fw.BootloaderImage(bad)
        with self.assertRaisesRegex(ValueError, "descriptor"):
            fw.FirmwareImage(BOOT_BIN)
        with self.assertRaisesRegex(ValueError, "descriptor"):
            fw.BootloaderImage(TEST_BIN)
    def test_formats_release_versions_and_preserves_legacy_build_numbers(self):
        for value, display in ((0x80010000, "V1.0.0"), (0x80020000, "V2.0.0"),
                               (0x80010A15, "V1.10.21"), (0x80FFFFFF, "V255.255.255"),
                               (4, "4"), (0x81000002, "2164260866")):
            with self.subTest(value=value):
                self.assertEqual(fw.format_version(value), display)

    @unittest.skipUnless(os.name == "nt", "RS04 signature verification uses Windows CNG")
    def test_windows_cng_authenticates_signer_and_every_signed_field(self):
        with self.assertRaisesRegex(ValueError, "signature"):
            fw.FirmwareImage(TEST_BIN)  # This fixture is not signed by the device key.
        with patch.object(firmware_image, "RS04_PUBLIC_XY", TEST_POINT):
            with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as temp:
                temp.write(TEST_BIN)
                path = Path(temp.name)
            try:
                image = fw.inspect_firmware(path)
            finally:
                path.unlink()
            self.assertEqual((image.version, image.data), (101, TEST_BIN))
            for offset, error in ((12, "digest"), (-100, "signature"), (-1, "signature")):
                corrupt = bytearray(TEST_BIN)
                corrupt[offset] ^= 1
                with self.subTest(offset=offset), self.assertRaisesRegex(ValueError, error):
                    fw.FirmwareImage(corrupt)

    def test_frame_boundaries(self):
        for data in (b"", TEST_BIN[:-1], bytes(192 * 1024 + 16)):
            with self.assertRaisesRegex(ValueError, "size"):
                fw.FirmwareImage(data)
        corrupt = bytearray(TEST_BIN)
        struct.pack_into("<I", corrupt, 4, 0x08000005)
        with self.assertRaisesRegex(ValueError, "vectors"):
            fw.FirmwareImage(corrupt)


class FakeDevice:
    def __init__(self):
        self.uid = bytes.fromhex("1020304050607080")
        self.node = 0x21
        self.mode = fw.APP
        self.version = 100
        self.next_version = 101
        self.commands = []
        self.sent_offsets = []
        self.confirmed = bytearray()
        self.queue = deque()
        self.drop_data_at = None
        self.drop_ack_at = None
        self.drop_begin_ack = False
        self.armed = False

    def send(self, can_id, data):
        op = (can_id >> 16) & 255
        assert can_id == (30 << 24 | op << 16 | fw.HOST_ID << 8 | self.node)
        self.commands.append(op)
        status = 0
        if op == fw.HELLO:
            reply = struct.pack("<BBBBI", self.mode, 1, 1, 0, self.version)
        elif op == 16:
            reply = struct.pack("<II", 0x12345678, 0x80010000)
        elif op == fw.UID:
            reply = self.uid
        elif op == fw.ENTER:
            assert data == self.uid
            if self.mode == fw.APP:
                self.mode = fw.BOOT
            else:
                self.armed = True
            reply = bytes(8)
        elif op == fw.BEGIN:
            assert self.armed and data == struct.pack("<II", len(TEST_BIN), zlib.crc32(TEST_BIN))
            if self.drop_begin_ack:
                self.drop_begin_ack = False
                return
            reply = struct.pack("<B3xI", status, len(self.confirmed))
        elif op == fw.DATA:
            assert self.armed
            offset, word = struct.unpack("<I4s", data)
            self.sent_offsets.append(offset)
            if self.drop_data_at == offset:
                self.drop_data_at = None
                return
            if offset == len(self.confirmed):
                self.confirmed.extend(word)
            elif offset < len(self.confirmed):
                assert self.confirmed[offset:offset + 4] == word
            else:
                status = 2
            if self.drop_ack_at == offset:
                self.drop_ack_at = None
                return
            reply = struct.pack("<B3xI", status, len(self.confirmed))
        else:
            assert op == fw.COMMIT and self.armed and self.confirmed == TEST_BIN
            self.mode, self.version = fw.APP, self.next_version
            return  # Reboot before the host receives the COMMIT ACK.
        self.queue.append((31 << 24 | op << 16 | self.node << 8 | fw.HOST_ID, reply))

    def receive(self, ids, timeout):
        while self.queue:
            item = self.queue.popleft()
            if item[0] in ids:
                return item
        raise TimeoutError


class FactoryDevice(FakeDevice):
    """A factory-capable Bootloader followed by a RAM worker on the old node."""

    def __init__(self):
        super().__init__()
        self.boot = bytearray()
        self.restored = bytearray()
        self.foreign_node = None
        self.supported = True
        self.reject_prepare = False
        self.reject_meta = False
        self.interrupt_at = None
        self.lose_go_ack = False
        self.bad_final_uid = False

    def send(self, can_id, data):
        target = can_id & 255
        if can_id >> 24 == 0:
            if target == self.node:
                self.queue.append((target << 8 | 0xfe, self.uid))
            if target == self.foreign_node:
                self.queue.append((target << 8 | 0xfe, b"foreign!"))
            return
        if target != self.node:
            return
        op = (can_id >> 16) & 255
        if op in (fw.HELLO, fw.UID, fw.ENTER, fw.BEGIN, fw.DATA):
            return super().send(can_id, data)
        self.commands.append(op)
        code = value = 0
        ack_id = 31 << 24 | op << 16 | self.node << 8 | fw.HOST_ID
        if op == fw.CAPS:
            value = int(self.supported)
        elif op == fw.BOOT_BEGIN:
            assert self.armed and data == struct.pack("<II", len(BOOT_BIN), zlib.crc32(BOOT_BIN))
            value = len(self.boot)
        elif op in (fw.BOOT_DATA, fw.RAM_DATA):
            offset, word = struct.unpack("<I4s", data)
            store = self.boot if op == fw.BOOT_DATA else self.restored
            if op == fw.RAM_DATA:
                assert self.mode == fw.RAM
                if self.interrupt_at == offset:
                    raise OSError("USB disconnected")
            assert offset == len(store)
            store.extend(word)
            value = len(store)
        elif op == fw.FACTORY_PREPARE:
            assert self.confirmed == TEST_BIN and self.boot == BOOT_BIN
            code = 3 if self.reject_prepare else 0
        elif op == fw.FACTORY_GO:
            assert self.mode == fw.BOOT and self.armed and data == self.uid
            self.mode = fw.RAM
            if self.lose_go_ack:
                return
        elif op == fw.RAM_META:
            assert self.mode == fw.RAM and data == bytes(8)
            self.queue.append((ack_id, struct.pack("<II", len(TEST_BIN), zlib.crc32(TEST_BIN) ^ self.reject_meta)))
            return
        elif op == fw.RAM_STATUS:
            value = len(self.restored)
        elif op == fw.RAM_FINISH:
            assert data == struct.pack("<II", len(TEST_BIN), zlib.crc32(TEST_BIN))
            assert self.restored == TEST_BIN
            self.node, self.mode, self.version = fw.DEFAULT_NODE, fw.APP, self.next_version
            if self.bad_final_uid:
                self.uid = b"foreign!"
        else:
            raise AssertionError(op)
        self.queue.append((ack_id, struct.pack("<B3xI", code, value)))


class FirmwareUpdateTest(unittest.TestCase):
    def setUp(self):
        self.device = FakeDevice()
        self.events = []
        with patch.object(firmware_image, "_verify_signature"):
            self.image = fw.FirmwareImage(TEST_BIN)

    def install(self, uid=None):
        return fw.install(self.device, self.device.node, uid or self.device.uid,
                          self.image, lambda *event: self.events.append(event))

    def test_probe_is_read_only_and_foreign_uid_cannot_start_update(self):
        self.assertEqual(fw.probe(self.device, self.device.node), (fw.APP, 100, self.device.uid))
        with self.assertRaisesRegex(ValueError, "UID"):
            self.install(bytes(8))
        self.assertEqual(self.device.commands, [fw.HELLO, fw.UID] * 2)
        with self.assertRaisesRegex(ValueError, "unicast"):
            fw.probe(self.device, 0xfe)

    def test_retry_data_and_verify_after_lost_commit_ack(self):
        self.device.drop_begin_ack = True
        self.device.drop_data_at = 12
        self.device.drop_ack_at = 44
        self.assertEqual(self.install(), (fw.APP, 101, self.device.uid))
        self.assertEqual(self.device.commands.count(fw.ENTER), 2)
        self.assertEqual(self.device.commands.count(fw.BEGIN), 2)
        self.assertEqual(self.events[-1], ("verified", len(TEST_BIN), len(TEST_BIN)))

    def test_resumes_at_confirmed_offset_and_rejects_wrong_final_version(self):
        self.device.mode = fw.BOOT
        self.device.confirmed.extend(TEST_BIN[:32])
        self.device.next_version = 7
        with self.assertRaisesRegex(ValueError, "received 7"):
            self.install()
        self.assertEqual(self.device.sent_offsets[0], 32)
        self.assertIn(("transferring", 32, len(TEST_BIN)), self.events)
        self.assertNotIn("verified", [e[0] for e in self.events])

    def factory(self, motor, *, boot=True, **options):
        with patch.object(firmware_image, "_verify_signature"):
            image = fw.BootloaderImage(BOOT_BIN) if boot else None
        return fw.factory_install(motor, motor.node, motor.uid, self.image, image,
                                  lambda *event: self.events.append(event), **options)

    def test_factory_honors_single_go_and_checks_restored_node(self):
        motor = FactoryDevice()
        motor.lose_go_ack = True
        self.assertEqual(self.factory(motor), (fw.APP, 101, motor.uid))
        self.assertEqual(motor.node, 127)
        self.assertEqual(motor.commands.count(fw.FACTORY_GO), 1)
        self.assertNotIn(fw.COMMIT, motor.commands)
        self.assertEqual((motor.boot, motor.restored), (BOOT_BIN, TEST_BIN))
        motor = FactoryDevice()
        motor.bad_final_uid = True
        with self.assertRaisesRegex(ValueError, "UID"):
            self.factory(motor)

    def test_collision_unsupported_and_prepare_rejection_stop_before_go(self):
        for failure, expected in (("occupied", "occupied"), ("duplicate", "uniquely"), ("caps", "support"),
                                  ("prepare", "rejected"), ("no boot", "Bootloader BIN")):
            motor = FactoryDevice()
            motor.foreign_node = {"occupied": 127, "duplicate": motor.node}.get(failure)
            motor.supported = failure != "caps"
            motor.reject_prepare = failure == "prepare"
            with self.subTest(failure=failure), self.assertRaisesRegex(ValueError, expected):
                self.factory(motor, boot=failure != "no boot")
            self.assertNotIn(fw.FACTORY_GO, motor.commands)
            if failure != "prepare":
                self.assertNotIn(fw.BEGIN, motor.commands)

    def test_resume_checks_original_bin_and_never_restarts_full_erase(self):
        motor = FactoryDevice()
        motor.interrupt_at = 44
        with self.assertRaises(OSError):
            self.factory(motor)
        self.assertEqual((len(motor.restored), motor.mode), (44, fw.RAM))
        motor.commands.clear()
        motor.interrupt_at = None
        motor.queue.clear()
        motor.reject_meta = True
        with self.assertRaisesRegex(ValueError, "same signed App"):
            self.factory(motor, boot=False, resume_only=True)
        self.assertNotIn(fw.RAM_DATA, motor.commands)
        motor.reject_meta = False
        self.assertEqual(self.factory(motor, boot=False), (fw.APP, 101, motor.uid))
        self.assertNotIn(fw.FACTORY_GO, motor.commands)
        self.assertNotIn(fw.BEGIN, motor.commands)


if __name__ == "__main__":
    unittest.main()
