# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.1.4] - 2026-12-28

### Changed

- **ISO 15118 charging-needs negotiation logged.** Each time the wallbox reports the car's
  charging needs, the log shows the session, the charging state and a short summary (energy
  transfer mode, EV min/max current, whether a departure time was set, not the time itself).
  The log line written after the first refused limit (2.1.2) now also says how long before
  it the last negotiation came. This is to find out what triggers the refused limits (#14),
  which are still not solved.

## [2.1.3] - 2026-12-26

### Changed

- **A second start seconds after a resume is not sent to the wallbox again.** When the
  start button is pressed again within a minute, with the same limit and nothing else sent
  in between, the resume that was already accepted stands. Automations that press start
  twice in a row no longer send the wallbox the same profile while the car is waking up.

### Fixed

- **A start refused by the wallbox is reported as refused.** When the wallbox refused the
  resume of a running session, the integration sent a new start into that same session and
  reported success while the limit had not been applied. It now reports the refusal.

The refused limits after a pause (#14) are still not solved.

## [2.1.2] - 2026-12-23

### Added

- **More information in the log when the wallbox refuses a limit.** On the first refusal in
  a charging session, the integration asks the wallbox which charging profiles it has
  installed and writes them to the log. This is to find the cause of the refused limits
  after a pause and a resume (#14), which is still not fixed.

## [2.1.1] - 2026-12-22

### Fixed

- **A reconnect during a charge no longer sends the maximum current into it.** The
  integration waited a fixed 5 seconds for the wallbox to report its running session. When
  it answered later, the configured maximum was sent into the session. It now waits for the
  wallbox's answer. This does not fix the refused limits after a pause and a resume (#14).
- **No more requests to a wallbox that is offline.** The meter poll kept sending, and filled
  the log with errors until the wallbox came back.
- **A limit set while the wallbox is offline is sent when it is back,** instead of being
  reported as rejected by the wallbox.

## [2.1.0] - 2026-12-20

### Added

- **"Allowed address" option.** Give the IP address or network of your wallbox and
  connections from anywhere else are refused. Empty means any address, as before.

### Changed

- **Stricter connection check.** Once your wallbox has connected, only that Charge Point ID
  is accepted, and another device cannot take over while the wallbox is connected. If your
  wallbox uses a different id than the one configured, it keeps working and the log tells
  you which id it uses.

### Fixed

- The wallbox no longer shows as offline when an old connection closes after a reconnect.

## [2.0.7] - 2026-12-20

### Fixed

- **The wallbox maximum current is read again if the first try fails.** Before, one
  failed read left `sensor.max_charging_current` unknown and the "Maximum Current (A)"
  option going up to 63 A until the wallbox reconnected. Not tested on a real wallbox.

## [2.0.6] - 2026-12-18

### Security

- **The RFID token is no longer written to the Home Assistant log.**

  - *Impact:* Starting a session wrote the configured RFID token in full, and the
    server start wrote part of it, at `info` level. Anyone who shared a log could
    share the token with it.
  - *Fix:* The log now only says whether a token is configured.
  - *Still true:* with `ocpp: debug` enabled, the OCPP library logs the raw messages,
    which include the token. Remove `idToken` values before you post a debug log.
    If you already posted a log with your token in it, delete the file.

## [2.0.5] - 2026-12-17

Not tested on real hardware: the change below is covered by the automated tests and
the Delta Gen 4 simulator only.

### Changed

- **Pause and resume no longer clear every charging profile first.**

  - *Why:* the "every limit is rejected until the wallbox reboots" lockout (#14) came
    back on 2.0.2 right after a 0 A pause and a resume. Pause and resume were the
    only paths that sent `ClearChargingProfile` (clear all) in the middle of a
    session before installing a new profile. Normal limit changes replace the same
    `TxDefaultProfile` (id 998) in place and were accepted hundreds of times per
    session without a lockout.
  - *Change:* pause (0 A) and resume now send a single `SetChargingProfile` that
    replaces id 998 in place, the same as a limit change. Nothing else changes.
  - *Not verified:* the lockout is intermittent and the trigger is not proven. It has
    not been tried with pause/resume cycles on a real Delta Gen 4. If it comes back,
    the reboot workaround in TROUBLESHOOTING.md still applies.

## [2.0.4] - 2026-12-14

### Fixed

- **A session that ended while paused no longer leaves the next plug-in capped at 0 A.**

  - *Impact:* Pausing installs a 0 A `TxDefaultProfile`, which also applies to every
    later transaction. If a session ended while paused, the next plug-in started at
    0 A and never charged until a limit was set by hand (reported on #36 with an
    ISO 15118 BMW X5).
  - *Fix:* When a transaction ends with the pause profile still installed, the
    configured current limit is restored as the `TxDefaultProfile` so the next session
    starts at the limit, not at 0 A.

## [2.0.3] - 2026-12-14

### Fixed

- **A current limit set while the integration reconnects is no longer lost.**

  - *Impact:* After an integration reload or OCPP reconnect during a charging session
    (e.g. a scheduled TLS certificate reload), a limit set in the seconds before the
    running session was recovered was stored but never sent, and since 2.0.2 nothing
    re-sends a profile into a running session. The slider then showed a limit the car
    was not on: measured live, 6 A shown for 31 minutes while the car drew 23.7 A.
  - *Fix:* A limit requested while no session is known is marked pending and sent once
    as soon as the session is recovered. If no limit was requested, the slider adopts
    the limit the wallbox is actually enforcing (`GetCompositeSchedule`) instead of
    the configured maximum. A rejected pending limit is not retried on every poll; the
    slider then shows the enforced limit.

## [2.0.2] - 2026-11-25

### Changed

- **No `SetChargingProfile` is sent any more when charging resumes from a suspended
  state.**

  - *Why:* In both live captures of the "wallbox rejects every limit change until it is
    rebooted" lockout (#14), the first rejected profile was this re-send, issued within
    2-6 ms of the `SuspendedEV`/`SuspendedEVSE` → `Charging` transition. The re-send
    existed for transaction-bound `TxProfile`s the firmware discarded while suspended
    (#19); since 2.0.0 only a `TxDefaultProfile` is used, and it survives the
    suspension, so the re-send was redundant.
  - A reporter's v2.0.1 log (#14) confirmed it: the only rejected profile of the session
    was exactly this re-send, fired the moment the car resumed on its own timer. Removing
    it removes that rejection.

- **Start, pause and stop never reboot the wallbox automatically.**

  - *Why:* The previous "NUKE" fallback rebooted the wallbox (`Reset(Immediate)`) when a
    start or pause command failed. An automatic reboot is a sledgehammer, not a fix: it
    hides the real failure and fights the user's own recovery automations. Recovery via
    reboot is now a manual action only — the Reboot button (`async_reset_wallbox`).

### Fixed

- **The wallbox is no longer re-sent a charging profile the instant it reconnects during
  an active session.**

  - *Impact:* After an OCPP reconnect (e.g. a Home Assistant restart) with a session
    running, the on-connect profile push was rejected by the Delta Gen 4 firmware — one
    `Rejected` per reconnect. The wallbox already keeps the profile it accepted before the
    reconnect, so the push was redundant. It is now skipped whenever a transaction is
    already active; the cold-start push (no session yet, #15) is unchanged.

- **The current-limit slider no longer keeps a value the wallbox rejected.** It reverts
  to the limit the car is actually on, so a load-management automation reading the number
  sees the truth and retries, instead of trusting a limit that never applied.

- **A rejected `TxDefaultProfile` is logged as a rejection with the wallbox's own reason**
  instead of the false "the per-session profile still applies" message (there is no
  per-session profile since 2.0.0). The rejection also surfaces `statusInfo`.

## [2.0.1] - 2026-11-19

### Fixed

- **Every current-limit change no longer overshoots to the wallbox maximum for about a
  minute.**

  - *Impact:* Lowering, raising or pausing the limit took ~55-60 s to apply, and during
    that window the wallbox charged at its installation maximum (e.g. 25 A). Asking for
    6 A gave 23.8 A for a minute; a pause kept charging at full power for a minute. With
    a load-management automation this pushes the house over its contracted power on every
    adjustment (measured live: 6.0-7.0 kW on a 6.9 kVA supply).
  - *Root cause:* The wallbox clock runs ~54 s behind Home Assistant and cannot be
    corrected over OCPP (`ClockCtrlr` exposes no time-source/NTP variables). Every
    `SetChargingProfile` carried `startSchedule` = Home Assistant's "now", which is in the
    wallbox's future, so the new profile only started once its clock caught up. Until
    then the station fell back to its installation maximum — `GetCompositeSchedule`
    showed `[{0 s: 25 A}, {41 s: 6 A}]`.
  - *Fix:* Charging profiles are anchored 10 minutes in the past, so they are active the
    moment the wallbox accepts them. Measured live: a change now applies in ~15 s with no
    overshoot.
  - Heartbeat and BootNotification `currentTime` are now OCPP dateTimes (UTC, `Z`
    suffix, whole seconds) instead of a naive timestamp with microseconds.

### Known issue

- The intermittent "wallbox rejects every limit change until it is rebooted" lockout
  (#14, #32) is **not** fixed by this release. It was reproduced live once (after a 0 A
  pause, on resume) but not on demand; investigation continues.

## [2.0.0] - 2026-08-29

This is a major release. It replaces the charging-control strategy end to end to fix a
long-standing bug where the wallbox stopped responding to current-limit changes until it
was rebooted, and adds diagnostic and configuration entities that expose what the wallbox
is actually doing. See **Migration** below for the one breaking change.

### Fixed

- **Current-limit changes no longer stop applying mid-session (the recurring "I raise the
  limit and the power doesn't change until I reboot" bug).**

  - *Impact:* After a mid-session interruption, every current-limit change was silently
    rejected by the wallbox. The `number.charging_current_limit` entity reported the new
    value while the car kept drawing the old one, blinding any load-management automation
    that trusted it. Only a reboot restored control.
  - *Root cause:* The integration controlled charging with a transaction-bound
    `TxProfile`. On the Delta Gen 4 (firmware `01.20.06.71`), once a `SuspendedEVSE` or
    connector `Faulted` event occurs mid-session, that profile becomes locked to the now
    "orphaned" transaction: `ClearChargingProfile` returns `Unknown` (by id and by
    criteria) and any replacing `SetChargingProfile` returns `Rejected`. Diagnosed live
    from raw OCPP frames — at 53% SoC a stuck 27 A `TxProfile` remained installed while
    the car drew 23.8 A and every 8/10/27 A change was rejected.
  - *Fix:* Charging is now controlled exclusively with a `TxDefaultProfile`, which is not
    bound to any transaction and so cannot be orphaned. It is applied uniformly across
    limit changes, session start, pause (0 A) and resume, and the firmware replaces it in
    place (verified live: 32→10→6 A, all `Accepted`). This is the same approach used by
    EVCC. Resolves [#14](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/issues/14),
    [#18](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/issues/18) and
    [#24](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/issues/24).
- **LED brightness control now takes effect.** It previously targeted the wrong device-model
  variable (`ChargingStation.StatusLedBrightness`), which the wallbox answered with
  `UnknownVariable`. It now uses the correct path, `StatusLED.brightness`.

### Added

- **`sensor.enforced_current_limit`** — the limit the wallbox is *actually* enforcing, read
  from `GetCompositeSchedule` on every poll. Unlike `number.charging_current_limit` (the
  requested value), this reflects reality, so a rejected or ignored limit is now visible.
- **`binary_sensor.fault`** — surfaces connector `Faulted` states and `NotifyEvent` alerts
  as a first-class Home Assistant entity, with the reason and time in the `last_fault` /
  `last_fault_time` attributes and a `stuck_tx_profile` flag if a leftover transaction-bound
  profile is ever detected. Diagnostics only — no push notifications; wire your own
  automation on top if you want alerts.
- **`sensor.max_charging_current`** — the hardware maximum current reported by the wallbox
  (`GetVariables`), i.e. the true ceiling for load management.
- **`number.led_brightness`** — read and write the wallbox LED brightness (0–100%) over the
  OCPP device model.
- **Wallbox-bounded "Maximum Current (A)" option** — the configuration field is now capped
  at, and defaults to, the maximum the wallbox reports, so the configured limit can never
  exceed the hardware. A previously saved value is preserved. The
  `number.charging_current_limit` slider follows this ceiling.
- **`ReportChargingProfiles` handler** — replies to `GetChargingProfiles` are now parsed
  and stored for diagnostics (previously they raised `NotImplementedError`), including a
  warning when a stuck `TxProfile` is present.

### Removed

- **Transaction-bound `TxProfile` charging profiles.** No code path sends them any more;
  charging control is `TxDefaultProfile`-only. This removes the previous
  `TxProfile` + transaction-id-refresh + clear-before-set strategy in its entirety.
- **`coordinator.async_refresh_transaction_id()`** and its `GetTransactionStatus` call,
  which only existed to validate a transaction id before building a `TxProfile`. The active
  transaction is still tracked and exposed as `sensor.transaction_id`.

### Migration

No configuration changes are required. The removal of the public
`coordinator.async_refresh_transaction_id()` method is the only breaking change; it affects
custom scripts or forks that called it directly. All standard entities and services are
unchanged.

## [1.7.6] - 2026-08-15

### Fixed

- **Current-limit changes were reported as applied while the car kept charging at the old limit** - a `TxDefaultProfile` only takes effect from the START of the next transaction, so it cannot limit a session already in progress; only the `TxProfile` can. The success check was `ok_default or ok_tx`, written for the opposite case (Delta Gen 4 rejecting the persistent `TxDefaultProfile` while honouring the per-session `TxProfile`, [#14](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/issues/14)). When the combination reversed, `number.charging_current_limit` reported the new value while the wallbox was still on the old one. Measured live on 2026-08-15: a 6 A limit was "applied" at 13:00:53 and the car drew 21.4 A for 14 minutes, putting the grid at 34.6 A on a 30 A supply. Because Home Assistant trusted the entity, every downstream load-management guard was blinded. With an active transaction the sequence now fails, and logs, when the `TxProfile` is rejected.
- **The current-limit path did not refresh the transaction id before building the `TxProfile`** - a `TxProfile` is bound to a specific transaction, so a stale id makes the wallbox reject the only profile that can limit the running session. The id goes stale easily: pause/resume keep the transaction alive by design and the wallbox does not always announce a new one with `TransactionEvent(Started)`. The pause and resume paths already refreshed before acting; the limit path was the one that did not, and the one that failed.

## [1.7.5] - 2026-07-12

### Fixed

- **Current-limit changes could be lost or leave the wallbox unrestricted when driven by a `mode: restart` automation** - Home Assistant cancels the in-flight service call when such an automation re-triggers mid-adjustment. A cancellation between `ClearChargingProfile` and `SetChargingProfile` left the wallbox with no profile at all, and the wallbox's late reply was orphaned in the OCPP response queue (`Ignoring response with unknown unique id`), desyncing subsequent calls. The clear/set sequence now runs shielded from cancellation and whole sequences are serialised, so a cancelled caller can neither abort the sequence mid-flight nor interleave it with the next one ([#21](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/pull/21))

## [1.7.4] - 2026-07-11

### Added

- Local brand images (`brand/icon.png`, `brand/icon@2x.png`) served directly by
  Home Assistant 2026.3+ from the integration folder. The images are the same BMW
  roundel already published via the `home-assistant/brands` repo; the local copies
  keep the icon working without the CDN. `logo.png` is intentionally omitted — the
  HA `brands` component falls back to `icon.png` for logo requests.

## [1.7.3] - 2026-07-11

### Fixed

- **Start Charging on a suspended session resumed at full unrestricted power** - The resume path cleared ALL charging profiles (including the persistent `TxDefaultProfile` safety net) and only re-sent a `TxProfile`, which the Delta Gen 4 firmware answers `Accepted` but silently discards while the transaction is suspended. The wallbox then charged at its hardware maximum (e.g. 16A × 3 phases ≈ 11kW) instead of the configured limit until the next `number.set_value` call. The resume now reinstalls the `TxDefaultProfile` after the clear, and the `SuspendedEV/SuspendedEVSE → Charging` transition re-pushes both profiles in a state where the firmware actually honours them ([#19](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/issues/19))

### Added

- **Delta Gen 4 firmware simulation tests** - End-to-end tests running the integration's real OCPP server against a simulated wallbox that reproduces the firmware quirks from issues [#14](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/issues/14) and [#19](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/issues/19) (accepted-but-discarded profiles while suspended, duplicate-id rejection latch, `ChargingProfileMaxStackLevel=0`, `NotifyEVChargingNeeds`), so these regressions are caught without hardware

## [1.7.2] - 2026-07-10

### Fixed

- **Mid-session current limit changes rejected by the wallbox ("stuck" charging current)** - Changing the charging current during an active session sent a `TxProfile` with `stack_level=1` and without clearing the previously installed profile. Delta Gen 4 firmware rejects profiles above stack level 0 and does not replace an existing profile with the same id - it rejects the duplicate, and once a transaction has seen such a rejection it keeps rejecting every subsequent profile (including the 0A pause, which then triggered the last-resort wallbox reboot) until a new transaction starts. The current-limit path now mirrors the proven pause/resume pattern: `ClearChargingProfile` first, then `TxProfile` (id 999, stack level 0) for immediate effect, then `TxDefaultProfile` (id 998) for the next session. Validated live: consecutive mid-charge changes (6→20→12→16A, plus a burst of 8 rapid automation-style changes) all applied within ~20s with zero rejections ([#14](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/issues/14))
- **Rejection reasons now logged** - When the wallbox rejects a charging profile, the `statusInfo` reason code (when provided) is now included in the warning instead of a bare `Rejected`

## [1.7.1] - 2026-07-02

### Fixed

- **Wallbox stuck at its previous current limit after an automated `SetChargingProfile`** - Every OCPP command wrapped `call()` in a 15s timeout shorter than the `ocpp` library's own 30s response timeout. When the Delta firmware was slow to answer (e.g. mid ISO 15118 negotiation), the outer timeout cancelled the in-flight request; the wallbox's late reply was then orphaned in the library's response queue and every following response was read one slot too early (`Ignoring response with unknown unique id`), so `SetChargingProfile` was silently ignored and the current stuck at its last value. A house-load automation firing repeatedly (concurrently with the background meter poll) made the desync permanent, while isolated manual changes did not. Commands are now serialised through a single helper that relies on the library's own response timeout instead of a shorter external one ([#14](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/issues/14))
- **`NotifyChargingLimit` / `ClearedChargingLimit` log spam** - The BMW/Delta Gen 4 firmware sends these messages (even with no car charging, e.g. `chargingLimitSource: 'SO'`). Without handlers the OCPP library logged `KeyError` / `NotImplementedError` repeatedly. They are now acknowledged cleanly, same approach as `NotifyEVChargingNeeds` ([#14](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/issues/14))

### Changed

- Startup messages about the firmware rejecting `StopTxOnEVSideDisconnect` and `TxDefaultProfile` are now logged at INFO with an explanation instead of as warnings - they are expected on BMW/Delta Gen 4 firmware and pause/resume and per-session limits still work correctly ([#14](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/issues/14))

## [1.7.0] - 2026-06-20

### Added

- **`NotifyEVChargingNeeds` handler (OCPP 2.0.1 / ISO 15118)** - Wallboxes that perform high-level EV charging-needs negotiation (e.g. BMW Wallbox Plus Gen 4 / Delta) send `NotifyEVChargingNeeds`. Without a handler the OCPP library replied with a `CallError` and flooded the log. The message is now acknowledged cleanly, keeping the OCPP session healthy ([#14](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/issues/14))
- **`TxDefaultProfile` for the charging current limit** - A default charging profile is now installed when the wallbox connects and on every limit change, and the limit is pushed immediately when a transaction starts. This stops the wallbox from charging at full power for up to ~2 minutes at the start of a session before the configured limit is applied ([#15](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/issues/15))

### Fixed

- **`Current` sensor stuck at the last value** - The live current was only recomputed when missing, so it stayed frozen while power changed and after a session ended. It is now recomputed on every meter update (priority: per-phase → power/voltage → reported total) and reset when the session ends. The Delta firmware freezes its non-phased total register while the per-phase readings track reality, so per-phase now takes precedence ([#15](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/issues/15))

### Changed

- The charging current limit can now be set without an active charging session (a `TxDefaultProfile` is applied so it takes effect on the next session)

## [1.6.3] - 2026-04-26

### Changed

- **Maximum charging current cap raised from 32A to 63A** - The artificial cap of 32A in the config flow validation has been raised to 63A (Type 2 connector practical maximum for single-phase). The default remains 32A, but users with hardware/installations that support higher currents (single-phase up to ~14kW, 3-phase up to ~43kW) can now configure values above 32A via Options. The wallbox will reject via OCPP `SetChargingProfile` if the value exceeds its hardware capability.

### Fixed

- **Charging Current Limit slider not respecting Options changes** - The slider's maximum value and current value were read only from `entry.data`, ignoring `entry.options`. After updating the maximum current in Settings → Configure, the slider now correctly reflects the new ceiling on reload.

## [1.6.2] - 2026-03-09

### Added

- **RFID token and max current in Options flow** - Users can now verify and edit the RFID token and maximum current after initial setup via Settings → Devices & Services → Configure, without needing to remove and re-add the integration ([#10](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/issues/10))
- **Transaction state recovery on connect** - After HA restart, the integration now triggers a `TransactionEvent` from the wallbox to recover the active transaction ID and ID token, fixing Start/Stop buttons failing until a new charging event arrived
- **RFID token logging at startup** - Configured RFID token is now logged (masked) at server startup for easier debugging

### Removed

- **Energy Session sensor** - Removed redundant sensor that always matched Energy Total

## [1.6.1] - 2026-03-04

### Fixed

- **Migration error on upgrade** - Added missing `async_migrate_entry` handler for existing installations upgrading from v1.5.x
- **Options flow crash** - Fixed `OptionsFlow` constructor conflicting with HA's built-in `config_entry` property

## [1.6.0] - 2026-03-04

### Added

- **Active meter polling during charging** - Integration now proactively requests fresh meter values from the wallbox during active charging sessions via OCPP `TriggerMessage`, instead of relying solely on push-based `TransactionEvent` messages. This fixes sensors not updating on wallboxes that don't include `meter_value` in TransactionEvent ([#7](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/issues/7))
- **Configurable polling interval** - New "Meter Polling Interval" option (5–60 seconds, default 10s) available during setup and in integration options for post-setup adjustment
- **Options flow** - Users can now change the polling interval after initial setup via the integration's "Configure" button

### Fixed

- **Sensors not updating during active charging** - Some wallboxes send `TransactionEvent` without meter data, causing power, energy, current, and voltage sensors to remain stale until integration restart
- **Stop/Pause command failing on stale data** - The pause command would skip sending `SetChargingProfile(0A)` when power showed 0W due to stale data. Now refreshes meter values before checking, and also verifies charging state

## [1.5.1] - 2026-01-26

### Added

- **NotifyEvent Handler** - Added handler for OCPP 2.0.1 NotifyEvent messages
  - Prevents `NotImplementedError` spam in Home Assistant logs
  - Some wallboxes send this message frequently; now handled gracefully
  - Thanks to [@eaglerbits](https://github.com/eaglerbits) for the contribution! ([#4](https://github.com/JoaoPedroBelo/bmw-wallbox-ha/pull/4))

### Fixed

- **Release Notes** - Fixed "What's New" header not showing version number in GitHub releases

## [1.5.0] - 2026-01-06

### Added

- **Home Assistant Brands integration** - Icons now served from official Home Assistant Brands repository
  - Added `brand` field to `manifest.json` to reference Brands CDN
  - Icons available at `https://brands.home-assistant.io/_/bmw_wallbox/`
  - Removed local icon files (icon.png, icon@2x.png, logo.png)
  - Integration now displays official BMW Wallbox branding across all Home Assistant interfaces

### Changed

- Integration icons now load from Home Assistant Brands CDN instead of local files
- Improved consistency with other Home Assistant integrations

## [1.4.1] - 2024-12-31

### 🚨 CRITICAL FIX: Stop/Pause Failsafe (NUKE)

**Problem:** When the wallbox rejected a pause/stop command, charging continued indefinitely with no fallback. This caused massive electricity costs when tariff changed from off-peak to peak.

**Solution:** Added automatic wallbox reboot as failsafe when pause/stop commands fail.

### Fixed

- **CRITICAL: Stop charging now has failsafe reboot** - If `SetChargingProfile(0A)` is rejected, times out, or throws an exception, the wallbox is automatically rebooted to force stop charging
  - Matches the existing failsafe behavior in `async_start_charging()`
  - Logs with 💣 emoji for visibility: `💣 NUKE OPTION: Pause rejected, rebooting wallbox to force stop!`

### Changed

- `async_pause_charging()` now accepts `allow_nuke: bool = True` parameter
- `async_stop_charging()` now accepts `allow_nuke: bool = True` parameter
- Both methods now return an `action` field in the result dict (`paused`, `nuked`, `nuke_failed`, etc.)

### Tests

- Added 4 new tests for pause/stop NUKE failsafe behavior:
  - `test_async_pause_charging_nuke_on_rejection`
  - `test_async_pause_charging_no_nuke_when_disabled`
  - `test_async_pause_charging_nuke_on_timeout`
- All 96 tests pass

---

## [1.4.0] - 2024-12-14

### 🎚️ New Feature: Charging Current Limit Slider

Added a slider control to adjust the charging current limit (6A to max_current).

### Added

- **Current Limit Slider** - New number entity to set charging current (6A - 32A)
  - Works as a slider in the Home Assistant UI
  - When changed during active charging: immediately updates the wallbox
  - When changed while not charging: saves for next start/resume
  - Defaults to `max_current` from your integration config

### Fixed

- **Bug: Forced 32A on Start** - Previously, starting or resuming charging always forced 32A regardless of user preference
  - Now uses the value from the Current Limit slider
  - Respects your configured `max_current` setting

### Changed

- `async_start_charging()` now uses tracked `current_limit` instead of hardcoded 32A
- `async_resume_charging()` now uses tracked `current_limit` as default (instead of 32.0)
- `async_set_current_limit()` now stores the accepted value for future start/resume operations

### Technical

- Added `current_limit` field to `coordinator.data` (initialized from config's `max_current`)
- Added `NUMBER_CURRENT_LIMIT` constant
- Added `Platform.NUMBER` to registered platforms
- New file: `number.py` with `BMWWallboxCurrentLimitNumber` entity

### Tests

- Added 8 new tests for the current limit number entity
- All 93 tests pass

### Documentation

- Updated COORDINATOR.md with new method signatures and behavior
- Updated ENTITIES.md with number entity details

---

## [1.3.0] - 2024-12-14

### 🚨 Major Fix: Reliable Pause/Resume Charging

This release completely rewrites how the integration controls charging, fixing critical issues that made pause/resume unreliable or impossible.

---

### The Problem We Solved

#### Issue 1: "Pause Charging" Button Always Rejected ❌

**Symptoms:**
- Pressing "Stop/Pause Charging" resulted in `Rejected` response
- Logs showed: `SetChargingProfile response: Rejected`
- Charging continued despite pressing stop

**Root Cause:**
The previous implementation used incorrect `SetChargingProfile` parameters. The wallbox requires specific profile settings including proper `stack_level`, `transaction_id`, and clearing existing profiles first.

---

#### Issue 2: Cannot Restart After Stopping 🔒

**Symptoms:**
- `RequestStopTransaction` worked and stopped charging
- But `RequestStartTransaction` was always `Rejected` afterwards
- Only unplugging the cable or rebooting the wallbox would fix it

**Root Cause:**
This is actually **defined by the OCPP specification**! After `RequestStopTransaction`, the charger enters "Finishing" state. From this state, **it is NOT allowed to start a new transaction with an IdTag**. This affects ALL OCPP-compliant chargers.

Source: [Teltonika Community Discussion](https://community.teltonika.lt/t/re-starting-charging-via-ocpp-fails/13750/2)

---

#### Issue 3: Charging Starts but No Power Delivered ⚡️

**Symptoms:**
- `RequestStartTransaction` returned `Accepted`
- But power stayed at 0W
- Car showed "Preparing" but never charged

**Root Cause:**
The wallbox accepted the transaction but wasn't told to allow current flow. We now send `SetChargingProfile(32A)` immediately after starting a transaction to enable power delivery.

---

#### Issue 4: Car Ends Session When Paused 🔌

**Symptoms:**
- Using `SetChargingProfile(0A)` to pause worked
- But then the car detected 0A available and stopped the session
- Transaction ended automatically

**Root Cause:**
The wallbox had `StopTxOnEVSideDisconnect` enabled (default). When the car stops drawing power (because we set 0A), the wallbox ends the transaction. We now attempt to configure this setting to `false` on connect.

---

### The Solution: EVCC-Style Charging Control 🔌

Named after the popular [EVCC](https://evcc.io/) project, this approach controls charging by adjusting current limits instead of starting/stopping transactions:

| User Action | Old (Broken) Method | New (Working) Method |
|-------------|---------------------|----------------------|
| **Pause** | `RequestStopTransaction` → Stuck in "Finishing" | `SetChargingProfile(0A)` → Transaction stays alive |
| **Resume** | `RequestStartTransaction` → Rejected | `SetChargingProfile(32A)` → Instant resume |
| **Start (new)** | `RequestStartTransaction` → No power | `RequestStartTransaction` + `SetChargingProfile(32A)` |

**Benefits:**
- ✅ No stuck transactions
- ✅ Instant pause/resume
- ✅ No wallbox reset needed
- ✅ Perfect for solar charging (adjust current dynamically)
- ✅ Works with BMW wallbox quirks

---

### 💣 NUKE Option: Last Resort Recovery

If all else fails, the integration can now automatically reboot the wallbox:

```
START pressed
    ↓
Try SetChargingProfile(32A) to resume existing transaction
    ↓ (if fails)
Try RequestStartTransaction + SetChargingProfile(32A)
    ↓ (if fails)
💣 NUKE: Reset(Immediate) → Wallbox reboots (~60 seconds)
    ↓
Charging auto-starts after reboot (if cable plugged in)
```

The NUKE is:
- Enabled by default (can disable with `allow_nuke=False`)
- Only triggers after ALL other methods fail
- Takes ~60 seconds for wallbox to reboot
- Charging usually auto-starts after reboot

---

### New Features

- **Smart RFID handling** - Uses your configured RFID token, or `no_authorization` if RFID is disabled
- **Transaction ID refresh** - Queries wallbox via `GetTransactionStatus` before operations
- **Wallbox auto-configuration** - Sets `StopTxOnEVSideDisconnect=false` on connect
- **Better logging** - Detailed logs for debugging charging issues

---

### Documentation Updates 📊

All documentation now includes **Mermaid flowcharts** for visual understanding:

- **COORDINATOR.md** - Start charging decision tree, NUKE flow, data architecture
- **PATTERNS.md** - Decision trees for all charging operations
- **TROUBLESHOOTING.md** - Diagnostic flowcharts for:
  - SSL/connection errors
  - Command rejections
  - Stuck transactions
  - Quick diagnostic checklist

---

### Test Suite Fixed ✅

All **85 tests** now pass:

- Button tests - Fixed entity ID mocking for Home Assistant
- Config flow tests - Fixed integration loading in test environment
- Coordinator tests - Fixed async task cleanup and timeout assertions
- Sensor tests - Updated for new icon and attribute values

---

### Technical Changes

**New coordinator methods:**
- `async_refresh_transaction_id()` - Verify transaction is still active
- `async_configure_wallbox_for_pause_resume()` - Set wallbox config on connect

**Modified methods:**
- `async_start_charging(allow_nuke=True)` - Smart start with NUKE fallback
- `async_pause_charging()` - EVCC-style pause via `SetChargingProfile(0A)`
- `async_resume_charging()` - EVCC-style resume via `SetChargingProfile(32A)`
- `async_stop_charging()` - Now calls `async_pause_charging()` internally

**pytest configuration:**
- Added `asyncio_mode = "auto"` for proper async test support

## [1.2.1] - 2024-12-13

### Fixed
- **Energy sensors showing 0** - Fixed issue where Energy Total and Energy Session showed 0.00 after Home Assistant restart
- Now automatically requests meter values when wallbox connects
- Simplified energy tracking to use wallbox values directly

### Changed
- Removed unnecessary energy accumulation logic
- Energy sensors now display values directly from wallbox

## [1.2.0] - 2024-12-13

### Changed
- **BREAKING: Removed period energy sensors** - Daily, weekly, monthly, and yearly energy sensors have been removed
- Use Home Assistant's built-in **Utility Meter** helper instead for period-based tracking
- This provides better persistence, customizable reset times, and tariff support

### Added
- **Documentation** - Added comprehensive guide in README for setting up Utility Meter helpers
- Step-by-step instructions for UI and YAML configuration
- Examples for cost tracking with peak/off-peak tariffs

### Why This Change?
The custom period sensors had persistence issues (values reset on HA restart). Home Assistant's Utility Meter is the recommended, battle-tested solution that:
- ✅ Survives Home Assistant restarts
- ✅ Allows custom reset times
- ✅ Supports tariff tracking (peak/off-peak)
- ✅ Requires no integration code maintenance

### Migration Guide
After updating, set up Utility Meter helpers:
1. Go to **Settings** → **Devices & Services** → **Helpers**
2. Click **+ Create Helper** → **Utility Meter**
3. Select `sensor.energy_total` as input
4. Choose cycle: Daily/Weekly/Monthly/Yearly

Or via YAML:
```yaml
utility_meter:
  wallbox_energy_daily:
    source: sensor.energy_total
    cycle: daily
```

## [1.1.2] - 2024-12-09

### Fixed
- **Lint Configuration** - Fixed TOML parse error by moving `exclude` field to correct section in pyproject.toml
- Code formatting issues (whitespace on blank lines, import sorting)
- Added appropriate lint rule exceptions for common patterns (unused test fixtures, OCPP-specific naming conventions)
- Unused variable warnings in test files

## [1.1.1] - 2024-12-08

### Fixed
- **Energy Period Sensors Bug** - Fixed critical issue where daily, weekly, monthly, and yearly energy sensors were all showing the same value (total energy) instead of their respective period consumption
- Period sensors now correctly track energy consumed in their specific time periods
- Removed incorrect addition of current session energy to period counters

### Added
- **Comprehensive Linting Setup** - Added Ruff, MyPy, and pre-commit hooks following Home Assistant best practices
- **Development Tools** - Added Makefile with quick commands (`make lint`, `make format`, `make test`)
- **Code Quality Enforcement** - CI now fails on formatting issues
- **Contributing Guide** - Added CONTRIBUTING.md with development guidelines
- **Pre-commit Hooks** - Automatic code formatting and validation on commit
- Automated trailing whitespace and blank line cleanup

### Changed
- Improved GitHub Actions workflows with separate lint workflow
- Enhanced release workflow to continue on HACS validation errors
- Cleaned up all trailing whitespace and blank lines across codebase
- Updated pyproject.toml with comprehensive tool configurations

### Documentation
- Added .ruff-format-on-save.md guide for editor integration
- Added .github/DEVELOPMENT.md quick reference
- Updated all development documentation

### Technical
- All Python files now have exactly 1 trailing newline (PEP 8 compliant)
- Ruff configured with Home Assistant-compatible rules
- MyPy strict type checking enabled
- Pre-commit hooks for automated quality checks

## [1.1.0] - 2024-12-08

### Added
- **Energy Daily Sensor** - Automatically resets at midnight for daily consumption tracking
- **Energy Weekly Sensor** - Automatically resets every Monday for weekly consumption tracking
- **Energy Monthly Sensor** - Automatically resets on 1st of month for monthly billing cycles
- **Energy Yearly Sensor** - Automatically resets on January 1st for annual consumption tracking
- Period-based energy sensors with automatic time-based resets
- `last_reset` attribute on all period sensors showing when counter was last reset
- Comprehensive energy sensor documentation (ENERGY_SENSORS.md)

### Fixed
- **Energy Total Sensor** - Now properly accumulates energy across ALL charging sessions
- Session end detection to prevent energy loss between charging sessions
- Energy Dashboard integration - sensor no longer resets with each session
- Cumulative energy tracking across wallbox restarts

### Changed
- Energy Total sensor now uses true cumulative tracking (never resets)
- Period sensors include current session energy for real-time updates
- Improved energy measurement accuracy with 0.1 kWh session detection threshold

### Technical
- Added `_check_and_reset_period_counters()` method for automatic period resets
- Session end detection based on energy value drops
- New coordinator data fields: `energy_cumulative`, `last_session_energy`, period counters
- Reset timestamps tracked for each period (daily/weekly/monthly/yearly)
- All period sensors use `state_class: TOTAL_INCREASING` for proper HA statistics

### Documentation
- Updated ENTITIES.md with energy sensor details and examples
- Updated DATA_SCHEMAS.md with new cumulative tracking fields
- Updated CONSTANTS.md with new sensor constants
- Updated COORDINATOR.md with reset logic documentation
- Added comprehensive ENERGY_SENSORS.md guide with:
  - Detailed usage instructions for each sensor
  - Energy Dashboard setup guide
  - Example automations and Lovelace cards
  - Advanced use cases (solar optimization, dynamic pricing, load balancing)
  - Troubleshooting section
  - Migration guide

### Tests
- Added comprehensive test coverage for all new energy sensors
- Tests verify period calculations with and without active sessions
- Tests verify last_reset attribute formatting
- All existing tests continue to pass

[1.1.0]: https://github.com/JoaoPedroBelo/bmw-wallbox-ha/releases/tag/v1.1.0

## [1.0.1] - 2024-12-07

### Added
- Release process documentation (RELEASES.md)
- Repository description and topics for better discoverability
- HACS validation workflow for continuous integration

### Fixed
- Manifest.json key ordering to pass Hassfest validation
- HACS.json now at repository root as required by HACS
- Repository metadata for HACS compliance

### Documentation
- Comprehensive guide for creating new releases
- Improved README with CI/CD badges
- Better project structure and organization

[1.0.1]: https://github.com/JoaoPedroBelo/bmw-wallbox-ha/releases/tag/v1.0.1

## [1.0.0] - 2024-12-07

### Added
- Initial public release
- OCPP 2.0.1 protocol support for BMW-branded wallboxes
- 37 comprehensive sensors for monitoring
- Real-time power, energy, current, and voltage monitoring
- Per-phase measurements (L1, L2, L3) for 3-phase installations
- Smart charging controls (start/stop, current limiting)
- Binary sensors for charging and connection status
- Start/Stop charging buttons
- Current limit control (0-32A)
- Energy Dashboard integration
- WebSocket Secure (WSS) connection
- SSL/TLS certificate support
- HACS installation support
- Config flow for easy setup
- Comprehensive documentation
- Test suite with pytest
- English translations

### Features
- **Smart Start/Stop**: EVCC-style charging control without stuck transactions
- **Dynamic Current Limiting**: Adjust charging current in real-time
- **Transaction Management**: Proper handling of OCPP charging sessions
- **Connection Monitoring**: Heartbeat and status tracking
- **Meter Values**: Real-time and periodic energy measurements
- **Status Notifications**: Connector and charging state updates
- **Boot Notification**: Device info and firmware tracking

### Technical
- Acts as OCPP 2.0.1 Central System (server)
- Supports OCPP messages: BootNotification, StatusNotification, Heartbeat, TransactionEvent, NotifyReport
- Outgoing commands: RequestStartTransaction, RequestStopTransaction, SetChargingProfile, Reset
- Local-only operation (no cloud required)
- Async/await architecture for performance
- Proper error handling and logging

### Documentation
- Complete README with installation and usage
- Architecture documentation
- OCPP handler documentation
- Testing guide
- Troubleshooting guide
- Example automations for solar charging and dynamic limiting

[1.0.0]: https://github.com/JoaoPedroBelo/bmw-wallbox-ha/releases/tag/v1.0.0
