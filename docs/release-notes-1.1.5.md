# EasyMotor v1.1.5

## Highlights

EasyMotor v1.1.5 fixes the blank **Check for updates** window that made every release after v1.0.4 impossible to discover from inside the application. The update dialog now opens with the release notes and the version comparison, and it reports a failed update check in its status line instead of failing silently.

## Fixed

- **Blank update window.** The packaged application created its HTTPS client before any dialog content was built. On Windows the release image was frozen with an interpreter whose `ssl` module loads an extra CA blocklist file at every `SSLContext` creation. That file was not inside the executable, so client construction raised `FileNotFoundError`, the dialog constructor aborted, and only an empty window remained — no heading, status, notes or buttons.
  Two independent changes close the gap:
  - the release build now bundles the interpreter's CA blocklist file into the executable, so HTTPS works in the frozen image;
  - the dialog creates the client inside the background worker and reports construction failures in the status line, so no future environment problem can leave an empty window.
- **Silent update-check failures.** A failure to create the client is now shown as an update error with a **Check again** action instead of leaving the window without content.

## Compatibility

- **Windows 10/11 x64**, single executable.
- Works with all earlier EasyMotor releases and their data: no configuration migration is required.
- The FAW dynamometer workflow, MIT bench controls, torque feed-forward and status query from v1.1.4 are unchanged.

## Upgrade Instructions

**Install v1.1.5 manually once.** Every build from v1.0.5 through v1.1.4 carries the broken update dialog, so those installations cannot discover v1.1.5 by themselves:

1. Download `EasyMotor_v1.1.5_win-x64.exe`.
2. Close the running EasyMotor application.
3. Run the downloaded file; it replaces the previous executable in place.

After v1.1.5 is installed, **Check for updates** works normally for all later releases. The current v1.1.4 installation can otherwise continue to be used; only the in-application update check is affected.

## Known Issues

- The update manifest published next to the executable must describe v1.1.5 (`version`, `asset_name`, `asset_size`, `sha256`, `published_at`) or the updater will reject it as an untrusted manifest.
- The remaining v1.1.4 caveats are unchanged: torque feed-forward runs with the datasheet nominal conversion until `0x7032 = 1`, and `0x7018` remains read-only in the engineering firmware.

## Validation

- **206 automated application tests passed** (two new tests cover the deferred client creation and the error-reporting path).
- Single-file Windows x64 build verified at version **1.1.5**: `EasyMotor_v1.1.5_win-x64.exe`, 12,057,648 bytes, SHA-256 `c23566ebc73fed36f06597282d5618c7d2de6ce3f1d7066222f4ff1788ff0fdb`.
- The blank dialog was reproduced on the shipped v1.0.5, v1.1.0 and v1.1.4 builds and traced to `ssl.create_default_context()` raising `FileNotFoundError` during `GitHubReleaseClient()` construction.
- The v1.1.5 executable was launched and its update dialog verified: it shows the current-version status and the rendered release notes, and the HTTPS check against the GitHub release API succeeds.
