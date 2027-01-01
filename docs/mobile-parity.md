# iOS and Android parity

The iOS app (`ios/`, Swift) and the Android app (`android/`, Kotlin) are two
native clients of one cloud read plane. They are meant to be the same product
on two platforms. Android kept falling behind because keeping it in step
depended on someone remembering to leave a comment on the epic, #192.

This file replaces that. It is the one place to read before Android work, and
the one place to update when a change alters what a rider sees on either app.
The earlier brief (the 2026-09-29 comment on #192, and the 2026-10-01 comments
on #195–#199) is folded in below; those comments stay as history.

## How the two apps stay in sync

**1. Every PR that touches product code answers for all four components.**
`.github/workflows/mobile-parity.yml` fails such a pull request unless its
description has these four lines, each on a line of its own:

```
Desktop: this PR
Cloud: #520
iOS: #502
Android: n/a - server-only refactor, no client-visible change
```

Each value is one of:

- `this PR`: valid only if the diff changes that component's product files.
- `#N`: the issue or PR in this repository that carries the work or the note.
  It must exist, so file it first. Words around it are fine
  (`Android: posted on #198`).
- `n/a <reason>`: a bare `n/a` or a placeholder fails, and so does `n/a` for a
  component whose own files the diff changes. If that change is internal, the
  answer is `this PR`. Reviewers challenge each `n/a`; the check cannot tell a
  good reason from a bad one.

The last line for each component counts, even when it is blank, so put the block
at the end. A summary bullet such as `- iOS: same as #502` further up does not
answer for it.

What counts as product code:

| Component | Paths |
|---|---|
| Desktop | `wattracker/` outside `cloud/`, `wattracker/cloud/desktop_sync.py`, `wattracker_connector/`, `packaging/`, and the local server's `Dockerfile`, `docker-compose.yml`, `start.sh` and `stop.sh` |
| Cloud | the rest of `wattracker/cloud/`, `infra/`, `Dockerfile.cloud` |
| Desktop or Cloud | `__init__.py`, `client.py`, `credentials.py`, `models.py`, `security.py` and `snapshot.py` in `wattracker/cloud/`, which the desktop app and the cloud server or its operator tools all use; and `pyproject.toml` |
| iOS | `ios/` outside `WatTrackerTests/` |
| Android | `android/` outside `src/test*/` and `src/androidTest*/` |
| None, but the lines are still required | `tests/vectors/`, which all of them share |

For the "Desktop or Cloud" files, `this PR` is valid for either, and at least one
of the two must not be `n/a`. `pyproject.toml` is exempt from that: it is often
edited for tooling alone, so both may be `n/a`.

These do not count, so a PR that changes nothing else needs no lines: Markdown,
`.gitignore`, the test trees above, `docs/`, `.github/`, the rest of `tests/`,
and `scripts/`. `scripts/` is excluded on purpose: it holds deploy, release and
developer tooling, not what a rider runs. Adding a Swift test file also edits
`project.pbxproj`, which does count.

If GitHub's API cannot say whether a `#N` exists, the check retries, then fails
and says to re-run the job; it does not pass a reference it could not check. It
looks up at most 20 numbers. Editing the description re-runs the check. The
logic is `scripts/check_android_parity.py`; the required status check keeps its
old name, `android-line`, because branch protection matches on it.

**2. Notes go on the specific Android screen issue, not the epic.** Pairing is
#195, Dashboard #196, Activities #197, Calendar and Volume #198, release #199,
backend selection #282. A note says what changed on iOS, which iOS file to
read, the exact copy if any, and whether a vector covers it. Android issues are
assigned to taksmon; anyone else posts notes there and nothing more.

**3. Any rule both apps must agree on gets a shared vector.** If the two
clients have to compute the same answer (a grid, a normalization, a decision
on a status code), put cases in `tests/vectors/`, and have both the Swift and
the Kotlin tests read the same file. A rule written down twice in prose drifts;
a rule in one file that both suites read cannot. `android.yml` runs on
`tests/vectors/**` for this reason, so a changed vector always runs the Kotlin
half.

**4. This file is updated in the same PR** whenever a change alters
user-visible behaviour on either client, or moves a row in the matrix below.

## Matrix

iOS paths are under `ios/WatTracker/WatTracker/`. Android status was last checked
against `android/` on `main` at `25e7220` (post-#419) on 2026-10-15; the
`feature/android-client-5` references are now #450 (merged 2026-10-26), #456
landed 2026-10-27, and `main` was at `a0e934c` on 2026-11-08. Rows have not
been re-verified one by one since 2026-10-15 except where a row says otherwise. "Pending"
means not on `main` and not in an open PR.

| Area | Behaviour | iOS source | Android issue | Android status |
|---|---|---|---|---|
| Pairing | Typed pairing code | `Screens/PairingScreen.swift`, `Cloud/PairingCode.swift` | #195 | Done (#376). **Differs:** Android refuses a code that fails local normalization and also strips `\r`/`\n`; iOS sends typed input as written and normalizes only scans. `pairing_code_v1.json` pins the shared rule |
| Pairing | QR scan, four camera states, local check of scanned codes | `Screens/QRCodeScanner.swift`, `Screens/PairingScreen.swift` | #195 | **Deliberate difference (B1, decided):** typed only in the first release; see the decisions table below. Manifest says "No camera" |
| Settings | Remove this device: on 401/404 with a `Date` within clock tolerance, finish locally; keep the credential on a missing or skewed `Date`, 429/503 or offline (#410) | `Cloud/CloudSession.swift` (`removeDevice`, `serverNoLongerKnowsCredential`) | #195 | Done (#419); all 23 vector cases pinned by `RemovalDecisionVectorTest.kt` |
| Settings | Revoked from the desktop shows "Device removed", not unpaired (#153) | `Cloud/CloudSession.swift` (`markRemoved`), `Shell/AppGate.swift` | #195 | Done (#376, `markRemovedState`) |
| Transport | Cold start of the scale-to-zero read app: 60/120 s timeouts, one retry after 3 s, a 10 s waking gate that never shortens a stronger gate or counts toward removal, "Waking up the cloud…" after 5 s (#422) | `Cloud/CloudSession.swift`, `Cloud/CloudTransport.swift`, `Theme/Panel.swift` | #196 | Timeouts, the ride-out and the gate: Done (#419), and the detail/stream reads joined them on #450. **Gap, was over-marked:** Android's notice comes from a `Failure.Waking` answer, never from iOS's 5 s in-flight watch (`CloudWakeNotice.during`, `Theme/Panel.swift`), so a read that spends the whole ride-out (60 s + 3 s + 60 s) shows only a spinner for all of it -- on the dashboard, the list and the detail alike. Unimplemented on every Android screen; not fixed by #419 |
| Transport | Pull to refresh lifts only a cold-start gate (`retryNowIfWaking`); detail and stream reads get the retry and waking gate | `Screens/ActivitiesModel.swift`, `Screens/ActivitiesScreen.swift`, `Screens/CalendarScreen.swift`, `Cloud/CloudSession.swift` | #196–#198 | Dashboard (#419), the activities list (#450) and the calendar and volume screens (#456) have pull to refresh; the detail/stream reads ride the wake out themselves (`ridingOutColdStart` + `noteColdStart` in `activityObject`) and hear `Failure.Waking`, and the detail pane gained its own pull to lift the gate, which iOS reaches through the list's (#450) |
| Transport | 413 `collection_too_large` on unpaginated routes keeps the cache (#379) | `Cloud/CloudSession.swift` | #196 | Done (#419) |
| Dashboard | Form/fitness/fatigue, training load, power curve; progress over ~15 pages; load window measured from the newest load point, not the clock | `Screens/DashboardScreen.swift`, `Cloud/MobileScreenData.swift` | #196 | Done (#419) |
| Dashboard | Zone `pct` is a display string (`"<56%"`, `"56–75%"`), top zone `max` may be null (#412) | `Cloud/CloudModels.swift` | #196 | Done (#419) |
| Dashboard | Daily TSS bars under the CTL/ATL/TSB lines, on the same y axis; only positive finite days draw (#475 B5) | `Screens/DashboardScreen.swift` (`DashboardData.tssBars`, `LoadChart`) | #196 (`DashboardCharts.kt`) | Done on iOS (Android-first feature added to iOS); `DashboardTssAndRecentRidesTests` |
| Dashboard, Volume | Date-only values (`load_point.date`, `volume_week.week_start`) are days, never instants: parsed, binned, labelled and read aloud in UTC with Monday weeks, so no device zone or first-weekday setting moves one. Swift Charts writes its own VoiceOver text in the device's zone, so both charts supply theirs: elements lying over the bars they describe, at most 8 runs of days with TSS, CTL, ATL and TSB, or one per week ("Week of Jan 5, 2026") and at most 13 runs of weeks past 13, with the weekly average in the chart's own label, plus an audio graph (#585) | `Theme/ChartStyle.swift` (`DateTicks`, `SpokenSpan`, `DayAudioGraph`), `Screens/DashboardScreen.swift` (`DashboardData.spoken`), `Screens/VolumeScreen.swift` | #196, #198 | Done on iOS; `ThemeTests`. Android reads the days as UTC too (`PublishedTime.parseDay`); its charts' TalkBack text was not compared |
| Dashboard | Recent rides strip: newest 5 from the activities route (the dashboard route carries no `activity` objects), read best-effort after the dashboard so its failure never blanks the dashboard; the date goes through `RideFormatting.date`, so it is the rider's local date and time (#585) (Android's `startTime.take(10)` raw slice, `DashboardScreen.kt:457`, was deliberately not ported) (#475 B5) | `Screens/DashboardScreen.swift` (`DashboardModel.recentRides`, `RecentRideLine`), `Screens/ActivitiesModel.swift` (`RideSummary.newestFirst`) | #196 | Done on iOS. **Differs:** Android still prints the raw date slice; fixing that is taksmon's |
| Activities | List and detail; two panes only on regular-width iPad; bounded detail/stream cache cleared on revoke (#351, #358); desktop publishes bounded/downsampled stream objects for every ride with a plottable power, heart-rate, cadence, or altitude channel; the 512 KiB decoded-input guard remains for derived reads and a separate 4 MiB stream-only fallback handles larger sources; a ride without plottable streams still maps 404 to "No recorded streams" | `Screens/ActivitiesScreen.swift`, `Screens/ActivitiesModel.swift`, `Cloud/CloudClient.swift` | #197 | Publisher/decoder contract in PR #445; Android built on #450: list + detail on the shared seam, streams 404 or empty payload → "No recorded streams", bounded (8, 5 min) detail/stream cache cleared on pair/sign-out/removal (iOS #351/#358), list/detail side by side on a phone in landscape and a tablet (the iOS two-pane is iPad-only). Verified on the emulators 2026-10-15 (paired list/detail/chart/zones, the no-streams mapping, the pushed portrait detail, the 300-ride scroll's flat memory); the paired tablet data check and a physical-device pass still owed. Ride start: both apps render the instant in the rider's zone. A naive published stamp is read as UTC, a fraction of up to nine digits is read at its own scale, and anything else is shown as published (iOS `PublishedTime` in `Screens/ActivitiesModel.swift`, since #585; Android `PublishedTime.kt`). iOS uses the same reader for the list, the detail, the calendar's rides and the dashboard's Recent rides. **Differs:** only the pattern, iOS's localized "Jan 2, 2026 at 1:04 PM" against Android's fixed "Jan 2, 2026, 1:04 PM" |
| Activities | **Ride graphs**: one combined chart, not per-channel charts; spec in [Ride graphs chart](#ride-graphs-chart) (#447, #448) | `Screens/ActivitiesScreen.swift` (`StreamCharts`), `Screens/ActivitiesModel.swift` (`CombinedChartSeries`, `MinutesClock`, `ChartAxis`, `ChartTicks`) | #197 | Built on #450 to look like iOS (desktop palette not copied): one combined chart, altitude behind, shared 0...1 band, true-minutes `MinutesClock`, nice 1/2/5 axes, tappable legend that does not rescale. Kotlin `RideDisplayTest` ports the iOS `RideDisplayTests`; chart verified on the emulator against a live 1,500-point publish (2026-10-15). The shared clock/axis vector is requested, not yet added |
| Activities | **Ride graphs: expand + touch readout**: full-screen cover reuses the chart and legend state; inline tap selection preserves vertical scrolling, expanded drag scrubs; nearest plotted sample shows raw W/rpm/bpm and elapsed clock, with missing and hidden channels handled | `Screens/ActivitiesScreen.swift`, `Screens/ActivitiesModel.swift` (`StreamSelection`, `StreamReadout`) | #197 | Android: not ported; follow-up is #506 (iOS landed in #503 for #495) |
| Activities | Ride-detail zone rows (power and heart rate): all zones always shown, zero rows included; a bar of the zone's percent (clamped 0–100, missing/NaN = 0); payload duration/percent strings unchanged | `Screens/ActivitiesModel.swift` (`ZoneStyle.barFraction`), `Screens/ActivitiesScreen.swift` (`ZoneSection`) | #197 | Done on both. **Differs since the iOS restyle:** iOS now draws what the desktop's table draws, one `Palette.s3` fill for every zone, growing from the left in its own track, under a single "Time in zones" card. Android still has the previous shared design: a translucent (22%) bar behind the row, anchored right, in a hue per zone, with a lighter label colour per zone at 4.5:1 (`ZoneStyle` in `RideDisplay.kt`, `RideDetailScreen.kt`) |
| Calendar | Ride detail shows the same Ride graphs chart, fed `duration_s` from the activity payload (#447, #448) | `Screens/CalendarScreen.swift` (`StreamCharts(streams:durationSeconds:)`) | #198 | Closed by reuse in #456: the day view's ride rows push the existing `activities/detail/<id>` route, so the calendar shows the one Ride graphs screen the activities list already feeds -- no second chart to keep in sync. Push verified on the paired emulators 2026-10-27 (ride opens with its metrics; the no-streams mapping renders) |
| Calendar | Paginated delta route with tombstones (#386) | `Cloud/CloudSession.swift` | #198 | Done (#419) |
| Calendar | Full Monday–Sunday weeks with adjacent months' real dates, date-only UTC arithmetic, cells keyed by ISO date (#431) | `Cloud/MobileScreenData.swift` (`CalendarMonth.gridDates()`), `Screens/CalendarScreen.swift` | #198 | Done (#456): Kotlin `CalendarMonth.gridDates()`; `CalendarGridVectorTest.kt` reads `calendar_grid_v1.json`, so the vector that pinned "Android consumes it once it has a calendar grid" now actually pins Android. Local adapter drops the desktop's adjacent-month week cells from the month's own cache and accumulates visited months. Verified on the emulators 2026-10-27, both backends: tablet portrait and landscape render the detailed cell (the pane is 520dp for a reason), a landscape phone the compact one; adjacent-month cells recede but still show real content -- an in-OOTO skipped 1 Nov appears inside October's last week, exactly as the desktop page draws it. **Differs:** the cell border and the compact content dot use a separate cell-content flag that leaves `phase` out, so a plan window does not light up every day it covers -- the #456 emulator pass found that happening, and iOS still does it, because its cell border uses `hasContent`, which counts `phase != nil`. Android keeps `phase` in the *month*-level `hasContent`, matching iOS, so a month whose only content is the plan still shows its grid instead of a "no data" panel (`CalendarDataTest.phaseIsTheMonthsContentButNotTheCells`) |
| Calendar | Day view: workout power graph, step list, "at FTP N W", back arrow (#413/#416) | `Screens/CalendarScreen.swift` | #198 | Done (#456): Canvas profile chart (zone-opacities fill; dashed FTP rule, and the y-axis is built to reach the FTP rather than only the targets -- the desktop's `maxW` starts at the FTP for the same reason, because the line is what makes a workout read as under or over threshold and an axis that stops at the top target dropped it for every below-threshold ride; %FTP x 100 scale when the rider has no FTP), step list and "at FTP %1$d W" via the ported formatter (step watts half-to-even, printed percents half away from zero as `Math.round` and Swift `.rounded()` do it, and the at-FTP number rounded to the nearest watt rather than truncated -- the steps under it are built on the unrounded FTP; `calendar_day_profile.json` vector read from Kotlin). A workout whose blocks are all max-effort or untargeted says "no power targets to plot for this workout", not "nothing planned or recorded on this day", which contradicted the heading it sat under. **Differs:** the day detail is a side pane on wide viewports and a bottom sheet in portrait, not iOS's push with a back arrow. Verified on the emulators 2026-10-27: the sheet (phone portrait) and the pane (phone landscape, tablet) render the profile chart, the step list and the at-FTP line in the desktop's exact wording (112–162 W (45%–65% FTP), 175 W (70% FTP) at FTP 250 W) |
| Calendar | Month states: what an empty month and an unreadable month show, and how the rider leaves either | `Screens/CalendarScreen.swift` (`CalendarModel.apply` → `.noData`; the chevrons live inside the ready-state content) | #198 | Done (#456): the month stepper is painted above the body in **every** paired state; a month that was read and held nothing says "nothing planned or recorded in <month>" (`monthIsEmpty`) instead of "your paired backend has not published calendar data yet"; the month-level decision is scoped to the month, so the cloud's one whole-feed snapshot can no longer call an empty September "has content" because October rode; and a month move drops the previous month's grid, so a June header never sits over May's rows with May's "updated" stamp. **Differs:** iOS shows its `.noData` panel with no chevrons (an empty month is a dead end there too, and the emulator pass showed the local backend reaches it easily) and keeps the old grid up after a failed month move. `CalendarViewModelTest.anEmptyMonthSaysSoAndStaysNavigable` and `movingToAMonthThatCannotBeReadLeavesNoGridUnderTheNewHeader` pin Android's rules. An empty month *inferred from the cache* also keeps the "Offline" badge a cached grid gets -- the cloud's read seam answers from the cache when its network step fails, so that empty is not a server answer (`monthIsEmptyFromCache`, found on the 2026-10-27 tablet pass). A side read's **terminal** answer -- cloud `notPaired`/`deviceRemoved` or the desktop's 401 `LocalClientException.Unauthorized` -- ends the screen instead of thinning it (#456 review, finding 2); `aLocalUnauthorizedAnswerFromTheRideReadEndsTheScreenToo` pins the local half |
| Calendar | What one month move costs: iOS's `moveMonth` re-reads the calendar **and** the activities collection (not the dashboard); Android reads the month and joins the side collections it already cached, fetching one only when the cache has never held it | `Screens/CalendarScreen.swift` (`CalendarModel.moveMonth`) | #198 | **Differs** (#456 review, finding 1): over the cloud each side collection is a paginated delta walk over the rider's whole history, so two reads per chevron tap is a quota bill a month boundary does not justify. A refresh or a pull-to-refresh still re-reads everything, and a move to a month whose side collection was never cached still reads it, so a cold start paints no thinner a calendar. `aMonthMoveJoinsTheCachedRidesInsteadOfReReadingThem` pins the budget; `aMonthMoveStillFetchesTheRidesTheCacheNeverHad` pins the fallback |
| Calendar | Localized month name and day heading | `Cloud/MobileScreenData.swift` (`setLocalizedDateFormatFromTemplate("LLLLyyyy")`), `Screens/CalendarScreen.swift` (`displayDate`, fixed `"EEEE, MMM d, yyyy"`) | #198 | Done (#456 review round, 2026-10-27, finding 4): Android asks the platform for the locale's own month-year skeleton -- `android.text.format.DateFormat.getBestDateTimePattern(locale, "yyyyMMMM")` in the screen, remembered per locale -- and passes it to `CalendarMonth.title(locale, pattern)`; that is the equivalent of iOS's template call, so ja reads "2026年9月" rather than "9月 2026" and a skeleton the date-only formatter cannot apply falls back to `LLLL yyyy` instead of throwing on a device. `CalendarMonthTest` pins what a skeleton does (en, fr, ja, hu) and the fallback. **Differs, still:** iOS's day heading uses a fixed `dateFormat` too, so Android's fixed day pattern matches it exactly. **Not verified:** the framework lookup itself is unreachable from the JVM suite (no Robolectric, per the dependency rule), so the year-first title still owes an emulator/physical-device check |
| Volume | Hours / TSS / Distance / Calories × last 4 weeks / 12 weeks / year to date | `Screens/VolumeScreen.swift`, `Cloud/MobileScreenData.swift` | #198 | Done (#456): bars in the blue iOS used at the time (**differs since the iOS restyle:** iOS gives each metric the desktop's colour, `s1`–`s4`, and its metric tiles are the selector, with a sparkline and their own change), dense zero weeks, YTD by the bucket's Monday year, change only against a complete previous window; `VolumeDataTest.kt` pins those rules. The dense fill steps the server's Monday cadence and never drops a published bucket -- an off-cadence `week_start` keeps its own date and its own totals rather than vanishing from every window and total (#456 review, finding 3; `anOffCadenceBucketCountsAndTheMondayGridHoldsItsSpacing`, `theZeroFillAnchorsOnMondaysNotOnTheFirstBucket`). **Differs:** a change of exactly zero prints the desktop's flat ▬ and no "+" (iOS puts "+0%" under an up arrow), and the axis tick labels keep a decimal the value needs -- a window whose busiest week is under 2 h steps by 0.5 and reads "0, 0.5, 1", not "0, 0, 1, 1" Numbers cross-checked against the desktop server's own `/api/volume` on the paired emulators 2026-10-27, both backends: Last 12 26.1 h / 1573 TSS / 759.3 km / 17506 kcal, Last 4 10.2 h, YTD 76.2 h, change −33% -- every tile agrees with the server to the printed digit |
| Backend | Rider picks local desktop or cloud | `Shell/SessionGate.swift`, `Screens/SettingsScreen.swift` | #282 | Done: manual picker in `SettingsScreen.kt` |
| Backend | Prefer the paired desktop when reachable, cloud otherwise (#281) | `Cloud/LocalBackend.swift`, `Shell/SessionGate.swift` | #282 | Pending. iOS code is in; #281 stays open for the device check |
| Backend | A stored backend choice survives a launch that could not inspect its backend | `Shell/SessionGate.swift:296-312` | #282, #484 | **Differs on purpose.** iOS drops the override whenever `deviceState != .paired`, including when `makeSession()` threw. Android keeps it when nothing was *seen* unpaired: a Keystore that refused the vault, a read that failed, or an unparsed member of the backend's own vault half all leave `BackendObservation.Unknown`, and `keepOverride` drops only on a seen `Unpaired` (`cloud/BackendSelection.kt`; the unparsed-member flag is per member, so one half this build cannot read does not leave the other half unconcluded). A bad launch must not delete a rider's pick, and Android's vault has more ways to be temporarily unreadable than an iOS Keychain read. #483's `backend_selection_v1.json` vector needs a third input for this -- "could not observe" -- or the two clients cannot share a vector. |
| Sync | **Foreground-only, owner decision 2026-10-26:** neither client syncs in the background. iOS refreshes on launch, foreground and network-path change; Android must match, with no WorkManager prefetch | `Shell/SessionGate.swift`, `Cloud/CloudSession.swift` | #194, #282 | Remaining gap: the connectivity-change refresh (`ConnectivityManager.NetworkCallback`) |
| Release | Real cloud host from a gitignored per-machine file, never from the tree (#420). iOS: `Release.xcconfig` does an optional `#include?` of the gitignored `Production.local.xcconfig` | `ios/WatTracker/Config/` | #199 | Done (#419): `-PwattrackerCloudAuthority` or `local.properties`, keeping the build's refusal to ship the `.example` placeholder `releaseCloudAuthority` |
| Release | App shown as `wattracker`, store identity unchanged (#427) | `Info.plist` (`CFBundleDisplayName`) | #199 | iOS now uses `wattracker`; Android remains pending and must not change `applicationId` |

## Deliberate differences and decisions (#475 section B)

Owner decisions recorded on #475. Each is a deliberate difference, not a gap,
unless the status says it is planned. Matrix rows that restate one of these point here.

| Id | Area | iOS | Android | Reason | Revisit |
|---|---|---|---|---|---|
| B1 | QR pairing | Camera scan, four camera states, auto-pairs valid codes (`Screens/QRCodeScanner.swift`, `Screens/PairingScreen.swift`) | **No QR in the first release.** Typed entry only, no camera; the manifest keeps "No camera" | QR needs Play services or CameraX plus a decoder, which conflicts with the no-third-party-dependency rule, and #195 has held up #199 since 2026-10-01. Typed pairing works today and is pinned by `pairing_code_v1.json`; it stays the fallback if QR is added later | After the first release, or if pairing friction shows up in real use |
| B2 | Software signing keys | Always refused: release builds will not run without the Secure Enclave (`Cloud/DeviceKey.swift`) | **Planned, not implemented.** Refuse software keys in release builds on the cloud path only; debug builds may use them; no attestation. Today Android still falls through StrongBox, TEE, software and shows "Software Key (Fallback)" (`cloud/DeviceKeyStore.kt`, `SettingsScreen.kt`) | The "software" case is still a non-exportable P-256 key in AndroidKeyStore, so the gain is small (a TEE resists extraction from a compromised OS, not on-device misuse; the key signs 300 s read-only contexts with immediate revocation), but refusing matches iOS and costs almost nothing on real hardware (minSdk 30). Basis was a source read, no device or emulator run | The AES-GCM vault key that protects the desktop-connector token is **deliberately not gated**; that gap is a follow-up for a security review (#481) |
| B3 | Orientation and phone navigation | iPhone is landscape-first with a 64 pt side rail (`WatTrackerApp.swift`, `Shell/RootView.swift`) | Both orientations: bottom bar in portrait, rail in landscape (`RootScreen.kt`) | Android's portrait layouts are built and verified; iOS's own code calls portrait the worse layout there | Only if iOS builds a proper portrait layout |
| B4 | Typed pairing codes | Sends the code as typed; normalizes only scans | Refuses a code that fails local normalization (and strips `\r`/`\n`) | Already pinned by `pairing_code_v1.json`. The hard-coded refusal message moves to `strings.xml` (A8) | None; the vector holds both sides |
| B5 | Dashboard TSS bars and Recent Rides strip | Being added to iOS in PR #480 (its own Dashboard rows) | Already has them; not removed | Owner decision: add to iOS, keep on Android | None |
| B6 | Calendar day view | A sheet with pushed ride detail | Side pane on wide viewports, bottom sheet in portrait | Owner decision: keep each platform's pattern | None |

B2 implementation requirements, for whoever builds it: a build-time allowance
(`buildConfigField`, e.g. `WATTRACKER_ALLOW_SOFTWARE_KEYS`: debug true, release
false) with a Gradle guard that fails a release build if it is true, the same
pattern as the `allowPlaceholderHost` guard; refusal makes only the cloud
backend unusable, not app init (iOS: Unusable only when cloud fails and local is
not paired, `Shell/SessionGate.swift`); applied to both the existing-key and
new-key paths in `DeviceKeyStore.kt`; `KeyKind` classification hardened first
so an unreadable or unknown `KeyInfo` is not treated as Software, refusing only
on an explicit software result, with the level-to-kind mapping a pure function
under JVM tests; copy in `strings.xml`.

## Ride graphs chart

Activities ride detail and Calendar ride detail show **one** combined chart
titled "Ride graphs" inside a panel. There are no per-channel charts. Android
is to be built to look like iOS. Sources of truth: iOS `StreamCharts`
(`Screens/ActivitiesScreen.swift`), `CombinedChartSeries`, `MinutesClock`,
`ChartAxis` and `ChartTicks` (`Screens/ActivitiesModel.swift`); the desktop
reference is `renderActivityDetail` in `wattracker/web/static/app.js`. Where
iOS and desktop differ (colours), follow iOS.

Chart height 220 pt. Under the title, the legend, then a caption row: power axis
title ("W") at the left in the power colour, shared axis title ("bpm / rpm") at
the right in `muted`; each is empty when that axis is not shown. Under the
chart: the caption "Time (min). Altitude is a faint background without an axis."
in `muted`.

### Series, order and style

Drawn in this order (first is behind): altitude, power, heart rate, cadence.
A channel that is absent, empty or all nil/non-finite is dropped (nil samples
are skipped individually). If no series remains, the chart is not shown (iOS
shows the loading or "No recorded streams" state instead).

| Series | Legend title | Colour (iOS token, hex) | Style | Scale |
|---|---|---|---|---|
| Altitude | Altitude (m) | `Palette.sContext` `#8a94a0` | Filled area, fill opacity 0.12, plus 1 pt line at opacity 0.35; drawn first | Own min..max of the altitude values; no axis, no ticks |
| Power | Power (W) | `Palette.sPower` `#f4f6fa` | 1.75 pt line over a gradient fill, 0.14 fading down | Left axis, zero-based, "W" |
| Heart rate | Heart rate (bpm) | `Palette.sHR` `#ff4d4d` | 1.5 pt line | Right axis, zero-based, shared with cadence, "bpm / rpm" |
| Cadence | Cadence (rpm) | `Palette.sCadence` `#5cc8ff` | 1.5 pt line | Right axis, shared with heart rate |

Other tokens: axis tick labels `Palette.muted` `#9aa3b2` (the power axis in the
power colour), horizontal grid lines `Palette.chartGrid` `#222836` and no
vertical ones, legend text `Palette.text` `#eef1f6`, title `Palette.textBright`
`#f8fafc`. Lines are linear (no smoothing) and have no point markers.

These are the desktop's own colours and opacities: since the December 2026
restyle iOS copies them, and `tests/test_ios_theme.py` keeps the tokens equal.
Android still has the previous iOS set (power `#f2a900`, heart rate `#d55181`,
cadence `#4caf7d`, altitude 0.18 / 0.5).

### Scaling

Every series is plotted on a shared internal 0..1 vertical band, and axis tick
labels are mapped back to real values (`value = lower + position * (upper - lower)`).

- Power axis is built from every power sample; right axis from every heart-rate
  and cadence sample together. "Nice" ticks: about 5 intervals with a 1/2/5 x 10^n
  step; bounds enclose the data, always span a positive range. Zero-based means
  the lower bound is `min(0, data min)`.
- Axes are built from **all** series on that side whether or not they are hidden,
  so toggling the legend never rescales the plot.
- An axis (labels and title) disappears when all of its series are hidden. Grid
  lines come from the power axis, or from the right axis when power is hidden.
- Altitude: `(v - min) / (max - min)`; a flat altitude (max == min) plots at 0.5.
- Other series with a zero span cannot occur on an axis (bounds always span a
  positive range); a constant series plots as a flat line at its value, so an
  all-zero series is flat at the bottom.
- Negative values: iOS does not clip. A negative sample extends the axis floor
  below zero. (If Android wants clipping, that is a deliberate difference to be
  agreed first.)
- A single sample draws nothing visible (a one-point line has no segment).

### X axis: true minutes

Domain is `0 ... ride duration` in minutes (maximum plotted minute across all
series, never less than 1/60). Tick step is the first of
1, 2, 5, 10, 15, 20, 30, 60, 120, 240 minutes with `minutes / step <= 6` (480
if none), ticks at `0, step, 2*step ...` up to the duration. Labels are plain
numbers; one decimal place only when not whole.

**Data trap: the published `time` channel is effectively all nil.** The desktop
stores ISO timestamp strings and `_downsample` in
`wattracker/cloud/snapshot.py` only handles numbers, so clients cannot use the
sample index or the time channel. iOS `MinutesClock` rules, in order:

1. If the `time` channel has any finite numeric value, use each sample's time
   (seconds) / 60. A sample without its own time falls back to its index as seconds.
2. Else, if the ride duration (seconds, finite, > 0) is known and the stream
   has more than one sample, spread samples evenly:
   `minutes = index / (count - 1) * duration_s / 60`, where `count` is the
   longest channel length (indexes are positions in the original array, so
   dropped nil samples leave gaps rather than shifting the rest).
3. Else assume 1 Hz: `minutes = index / 60`.

The ride duration is `duration_s` of the activity summary (Activities) or of
the calendar activity payload (Calendar).

Worked example: an 86-minute ride (`duration_s` 5160) downsampled to 1,500
samples. Sample 0 is minute 0; sample 749 is `749/1499*86` = 42.97 min; sample
1499 is minute 86. Using the index as seconds would label the axis 0..25 min,
which is the bug this rule replaced. Ticks for 86 min: step 15 (86/15 = 5.7),
labels 0, 15, 30, 45, 60, 75.

### Legend

Below the chart, a wrapping grid (adaptive columns, min 150 pt) of tappable
items: coloured 9 pt dot plus "`<title> <low>-<high>`" in caption text. Tapping
toggles the series (hidden items are drawn at opacity 0.4). Range is rounded
integers of the data: altitude shows min-max; power, heart rate and cadence show
`0-<max>`. Hidden state is per chart instance and starts empty (all visible).

### Not yet pinned by a shared vector

The clock and axis rules above are covered only by iOS unit tests. A
`tests/vectors/` file for the 86-minute example is not yet added; adding one
needs a generator in `scripts/generate_behaviour_vectors.py`, a Python test and a
Swift reader, and is left for the Android issue to request.

## Shared vectors

Python generates or checks each file; the mobile suites read the same file
from the repository root. A Kotlin cell marked pending means the Android code
that would consume the vector does not exist on `main` yet.

| File | Pins | Python | Swift | Kotlin |
|---|---|---|---|---|
| `canonical_request_v1.json` | Canonical request bytes and ECDSA signatures | `tests/test_canonical_request_vectors.py` (`scripts/generate_canonical_vectors.py`) | `CanonicalRequestVectorTests.swift` | `CanonicalRequestVectorTest.kt`, `EcdsaTest.kt` |
| `cloud_objects_v1.json` | The published object kinds and their shapes | `tests/test_cloud_api.py` | `CloudModelsTests.swift` | `CloudObjectsTest.kt` (real zone strings arrive with PR #419) |
| `calendar_day_profile.json` | `calendar_day` workout `profile` from the real publisher; drift-tested | `tests/test_cloud_snapshot_derived.py` | `CloudModelsTests.swift` | `CloudObjectsTest.kt` |
| `calendar_grid_v1.json` | Monday–Sunday month grid; agrees with the desktop's `/api/calendar` | `tests/test_behaviour_vectors.py` (`scripts/generate_behaviour_vectors.py`) | `BehaviourVectorTests.swift` | `CalendarGridVectorTest.kt` (since #456) |
| `pairing_code_v1.json` | Pairing code normalization; `client_may_accept` cases allow a client to also strip `\r`/`\n` | `tests/test_behaviour_vectors.py` (`scripts/generate_behaviour_vectors.py`) | `BehaviourVectorTests.swift` | `PairingCodeVectorTest.kt` |
| `removal_decision_v1.json` | Remove-device decision on 401/404 and `Date` skew (240 s, inside the server's 300 s) | `tests/test_behaviour_vectors.py` (`scripts/generate_behaviour_vectors.py`) | `BehaviourVectorTests.swift` (`CloudSession.removalCompletesLocally`) | `RemovalDecisionVectorTest.kt` (`CloudSession.removalCompletesLocally`) |
