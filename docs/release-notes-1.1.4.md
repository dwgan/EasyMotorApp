# EasyMotor v1.1.4

## Highlights

EasyMotor v1.1.4 completes the **MIT torque feed-forward** path. The MIT bench can now send a non-zero Type-1 feed-forward torque before a measured torque calibration exists, and the drive executes it with its datasheet nominal conversion instead of rejecting the whole MIT frame. The panel states which conversion is in use, so the operator can tell a nominal run from a calibrated one.

A new **Query status (Type 2)** control sends the same read-only status poll used by stock RS04 installations, which makes the drive's Type-2 reply verifiable from the application without a CAN capture tool.

This release supersedes v1.1.0. The FAW dynamometer page and its documented behaviour are unchanged.

## New Features

- **MIT torque feed-forward** — The Torque FF field is no longer refused when the drive reports no measured calibration. The value is encoded in the Type-1 arbitration ID and the drive adds it to the impedance sum. Because the drive has no measured Nm/Iq slope yet, it applies the datasheet nominal constant, `2.1 Nm/Arms ÷ √2 = 1.485 Nm/Apk`.
- **Conversion status in the bench panel** — A colour-coded line reports the conversion the drive is using: *measured conversion active* (green), *uncalibrated: nominal conversion 1.485 Nm/Apk* (amber), or *calibration unknown* (amber). The line follows the `0x7032` readback.
- **Query status (Type 2)** — Sends `(0x02 << 24) | (host << 8) | node` with payload `01 00 00 00 00 00 00 00` and logs the operation. The drive answers with one ordinary Type-2 frame and changes no enable state, run mode or reporting configuration, so the poll is safe while IDLE and while waiting for `MODE=MOTOR`.
- **Nominal torque constant readback** — Parameter `0x3042` (`Kt_Nm_per_Apk`) is available in the CAN parameter list as a read-only float. The 1 mΩ engineering firmware reports `1.485`, so the constant assumed by the drive can be checked from the UI.

## Improvements

- The MIT bench writes `0x7005 = 0` (MIT run mode) before enabling or sending a command. A speed-mode selection left behind by an earlier session can no longer swallow Type-1 frames silently.
- A calibration readback no longer clears the Torque FF entry. Previously every `0x7032` poll reset the field to `0.0`, which made a slow feed-forward test impractical.
- The status line continues to show mode, faults, position, velocity, torque and the measured Iq next to the conversion note.

## Compatibility

- **Windows 10/11 x64**, distributed as a single executable.
- **USB-CAN at 921600 baud**, CAN **1 Mbps**, 29-bit extended frames, DLC 8, host ID `0xFD`, node IDs `1..127`.
- Torque feed-forward is executed by drive firmware from the same release (`Joint1kW_Engineering_Debug_1mR` or later). With older firmware the application still sends the frame, but the drive rejects every MIT command that carries non-zero feed-forward, so the joint will not move.
- `0x701A` returns the **measured** phase current with matching firmware; older images report the commanded Iq instead.
- The FAW dynamometer page continues to require `Joint1kW_FAW_Dyno_20kHz_1mR` and its documented 1 mΩ / 18:1 setup.

## Safety Notes

- Feed-forward executes with the **nominal** conversion until `0x7032 = 1`. Treat the commanded torque as a nameplate estimate, not a measured value, and raise it in small steps while watching the measured Iq (`0x701A`, in A peak). Verify the direction of torque on a restrained, unloaded fixture before connecting a load.
- The drive's own current ceiling still applies; the Engineering image limits MIT current to 30 A peak (about 45 N·m at the nominal constant). This application does not raise drive limits.
- Type-2 torque feedback remains the `0x8000` zero code until a measured calibration is saved. Do not use it as a torque measurement on an uncalibrated drive.
- **Query status** is read-only. It never enables the motor, changes the run mode or starts reporting.
- Torque feed-forward is applied to the MIT impedance loop. It cannot substitute for correct gains, joint limits or a working emergency stop.

## Upgrade Instructions

Once v1.1.4 is published, select **Check for updates**, or close the previous application and run `EasyMotor_v1.1.4_win-x64.exe`.

Flash the matching drive firmware before using torque feed-forward. A bench that only uses the existing FAW dynamometer page or plain MIT impedance control can keep its current firmware; the new controls simply report the conversion and send read-only status queries.

If your release numbering should continue from v1.1.0, the source version is the single value in `easymotor/version.py`; changing it and rebuilding produces the corresponding file name.

## Known Issues

- The nominal torque constant is a datasheet value. Per-unit variance, gearbox friction and magnetic saturation are not compensated: the peak point, 120 N·m at 90 Apk, corresponds to about 1.33 Nm/Apk, so a linear nominal conversion over-estimates torque near the peak current.
- Measured bidirectional calibration (`0x7030`, `0x7031`, `0x7032`) still has no guided workflow in this build; the values must be entered through the CAN parameter page.
- `0x7018` remains read-only in the Engineering firmware, so the MIT current ceiling cannot be lowered from the application. Lower it in the build configuration if a smaller first-run limit is required.
- Feed-forward execution has been verified in the ARM simulator and with protocol tests, not yet on a loaded joint.
- The v1.1.0 dynamometer caveats remain: output torque is estimated from calibrated current, output position is inferred from the rotor encoder, and CSV rows contain the latest values from separately polled signals.

## Validation

- **204 automated application tests passed** (v1.1.0 reported 196).
- Single-file Windows x64 build verified at version **1.1.4**: `EasyMotor_v1.1.4_win-x64.exe`, 12,055,498 bytes, SHA-256 `ae3ad760b39ccd322021cfc74159252538cbb0b50eaa3b5a0eb9ea92ac17bc31`.
- Torque feed-forward covered by an encoding test (the 16-bit field in the Type-1 ID round-trips within 0.004 N·m) and by ARM-simulator tests that accept it without calibration, produce the expected Iq, and still honour the strict fail-closed policy when that option is enabled.
- The Type-2 status query is checked byte-for-byte against the frame captured from a healthy stock RS04 node (`0x0200FD02`).
- MIT run-mode selection, torque-entry preservation and the three conversion notes are covered by application tests.
- Hardware verification of torque feed-forward on a loaded joint is still pending; the release is based on simulator, protocol and build validation.
