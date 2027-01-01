import Foundation
import Charts
import Observation
import SwiftUI

/// The first screen a rider sees after opening the app.
///
/// The model deliberately owns the read lifecycle instead of making the view
/// know about credentials, signing or cache files. A cached snapshot is
/// applied before the asynchronous network read, so a returning rider sees
/// their last dashboard immediately.
struct DashboardScreen: View {
    /// The one session, owned by `SessionGate` and injected by `AppGate`.
    ///
    /// This screen used to build its own with `makeSession()`. That predates
    /// the gate: with two sessions over one keychain credential, a sign-out or
    /// a revoke performed in Settings would leave this screen holding a
    /// session that still believed it was paired, and it would keep rendering
    /// a signed-out rider's numbers until something forced it to reload.
    @Environment(SessionGate.self) private var gate
    @State private var model = DashboardModel()

    var body: some View {
        ScreenScaffold(
            title: "Dashboard",
            subtitle: "Today's form, fitness and fatigue"
        ) {
            content
        }
        .task(id: gate.backend) { await model.start(session: gate.activeSession) }
        .refreshable {
            await model.start(session: gate.activeSession, userInitiated: true)
        }
    }

    @ViewBuilder
    private var content: some View {
        if model.wake.isShowing {
            CloudWakingPanel(showingCache: model.isReady)
        }
        switch model.state {
        case .starting:
            if !model.wake.isShowing {
                StatusPanel(
                    symbol: "gauge", title: "Syncing dashboard…", showsProgress: true
                )
            }
        case .unpaired:
            StatusPanel(
                symbol: "link.badge.plus",
                title: "Pair your desktop",
                message: "Pair this device to see your training data."
            )
        case .removed:
            StatusPanel(
                symbol: "lock.slash",
                title: "Device removed",
                message: "Pair this device again from the desktop to continue."
            )
        case .noData:
            StatusPanel(
                symbol: "chart.xyaxis.line",
                title: "No dashboard data yet",
                message: "Your paired desktop has not published training data yet."
            )
        case let .error(message):
            StatusPanel(
                symbol: "exclamationmark.triangle",
                title: "Dashboard unavailable",
                message: message,
                level: .alert
            )
        case let .ready(dashboard):
            DashboardContent(model: model, dashboard: dashboard)
        }
    }
}

@MainActor
@Observable
final class DashboardModel {
    enum State {
        case starting
        case unpaired
        case removed
        case noData
        case error(String)
        case ready(DashboardData)
    }

    private(set) var state: State = .starting
    /// The newest rides for the dashboard strip. Read from the activities
    /// route, not the dashboard's (which carries no `activity` objects), so a
    /// failure here never takes the dashboard down with it.
    private(set) var recentRides: [RideSummary] = []
    static let recentRideLimit = 5
    /// The session `recentRides` came from. The strip is scoped to it.
    @ObservationIgnored private var ridesSession: (any ReadSession)?
    /// Bumped by every `start`, so a read a newer start has superseded drops
    /// its answer instead of overwriting the newer one's.
    @ObservationIgnored private var requestGeneration = 0
    var selectedWindow: LoadWindow = .sixWeeks
    let wake = CloudWakeNotice()

    var isReady: Bool {
        if case .ready = state { return true }
        return false
    }

    /// Takes the session rather than building one.
    ///
    /// This model used to construct its own `CloudSession` when none was
    /// supplied. That predates `SessionGate`, which now owns the single
    /// session over the single keychain credential. Two sessions over one
    /// credential means a sign-out or a revoke in Settings leaves this screen
    /// holding one that still believes it is paired, rendering a signed-out
    /// rider's numbers until something forces a reload.
    func start(session: (any ReadSession)?, userInitiated: Bool = false) async {
        requestGeneration += 1
        let generation = requestGeneration
        state = .starting
        // No session means the gate has not produced one: no credential yet,
        // or the signing key could not be read. Both are the shell's to
        // explain, and neither is a dashboard this screen can fill.
        guard let session else {
            state = .unpaired
            recentRides = []
            ridesSession = nil
            return
        }

        // The view keeps this model while `.task(id: gate.backend)` restarts
        // it on a backend switch, so the strip must be cleared here, before
        // anything of the new backend's is shown. Otherwise a new backend
        // with no activities cache and a failed activities read would show
        // its own metrics beside the previous backend's rides.
        if !Self.isSameSession(ridesSession, session) {
            recentRides = []
            ridesSession = session
        }

        let deviceState = await session.deviceState
        guard generation == requestGeneration else { return }
        switch deviceState {
        case .unpaired:
            state = .unpaired
            recentRides = []
            return
        case .removed:
            state = .removed
            recentRides = []
            return
        case .paired:
            break
        }

        // The session's cache is intentionally checked before load. load may
        // return the same cache after an offline failure, but reading it here
        // is what removes the network from the first-paint path.
        if let cached = session.cached(.dashboard) {
            apply(cached)
        }
        applyRecentRides(session.cached(.activities))

        if userInitiated { await session.retryNowIfWaking() }
        do {
            let dashboard = try await wake.during(session) { try await session.load(.dashboard) }
            guard generation == requestGeneration else { return }
            apply(dashboard)
            await refreshRecentRides(session, generation: generation)
        } catch let failure as CloudSession.Failure {
            // A read that a newer start has superseded (a backend switch, or
            // a later refresh) must not touch what that newer start shows.
            guard generation == requestGeneration else { return }
            switch failure {
            case .notPaired:
                state = .unpaired
                recentRides = []
            case .deviceRemoved:
                state = .removed
                recentRides = []
            default:
                // A cached, usable dashboard remains visible if the refresh
                // fails for an ordinary network reason. The session normally
                // returns it as .cache; this guard also protects the already-
                // rendered view from a late transport error. Revocation and
                // unpairing are handled above so they always clear the view.
                if case .ready = state { return }
                state = .error(failure.description)
            }
        } catch {
            guard generation == requestGeneration else { return }
            if case .ready = state { return }
            state = .error(error.localizedDescription)
        }
    }

    /// Best effort: the strip is a bonus on top of a dashboard that has
    /// already loaded. An ordinary failure leaves whatever rides are showing,
    /// which are always this session's (`start` clears them on a switch);
    /// a revoked or unpaired device clears them with the rest of the screen.
    private func refreshRecentRides(_ session: any ReadSession, generation: Int) async {
        do {
            let activities = try await session.load(.activities)
            guard generation == requestGeneration else { return }
            applyRecentRides(activities)
        } catch let failure as CloudSession.Failure {
            guard generation == requestGeneration else { return }
            switch failure {
            case .notPaired:
                state = .unpaired
                recentRides = []
            case .deviceRemoved:
                state = .removed
                recentRides = []
            default:
                break
            }
        } catch {}
    }

    private func applyRecentRides(_ snapshot: CloudSnapshot?) {
        guard let snapshot else { return }
        recentRides = Self.recentRides(from: snapshot)
    }

    /// Both production sessions (`CloudSession`, `LocalSession`) are actors,
    /// so this is object identity. The model holds the session it compares
    /// against, so a deallocated session's address cannot be reused by a new
    /// one and pass as the same. A value-type conformer would never compare
    /// equal, which only costs a refresh its strip, never shows a stale one.
    private static func isSameSession(_ lhs: (any ReadSession)?, _ rhs: any ReadSession) -> Bool {
        guard let lhs else { return false }
        return (lhs as AnyObject) === (rhs as AnyObject)
    }

    static func recentRides(from snapshot: CloudSnapshot) -> [RideSummary] {
        Array(RideSummary.newestFirst(snapshot.items).prefix(recentRideLimit))
    }

    private func apply(_ snapshot: CloudSnapshot) {
        let dashboard = DashboardData(snapshot: snapshot)
        state = dashboard.hasAnyData ? .ready(dashboard) : .noData
    }

}

enum LoadWindow: String, CaseIterable, Identifiable, Sendable {
    case sixWeeks = "6 weeks"
    case sixMonths = "6 months"
    case oneYear = "1 year"

    var id: String { rawValue }

    var days: Int {
        switch self {
        case .sixWeeks: return 42
        case .sixMonths: return 183
        case .oneYear: return 365
        }
    }
}

/// A load point with its date already parsed. The charts read `date` from
/// here, so drawing them never parses one.
struct DatedLoadPoint: Sendable, Equatable {
    let point: LoadPoint
    /// Nil when the published date is missing or unreadable.
    let date: Date?
}

/// The subset of a dashboard snapshot the screen needs to render.
///
/// This stays independent of SwiftUI so extraction and windowing can be
/// checked without a simulator. Unknown and unrelated cloud kinds remain in
/// the cache but do not affect the dashboard.
struct DashboardData: Sendable, Equatable {
    let profile: RiderProfile?
    let training: TrainingState?
    let curve: PowerCurve?
    /// Oldest first, then the ones with no readable date.
    let loadPoints: [DatedLoadPoint]
    let source: CloudSnapshot.Source
    let asOf: Date

    /// `parseDate` is called once per load point, here and nowhere else. It is
    /// a parameter so a test can count the calls.
    init(snapshot: CloudSnapshot, parseDate: (String?) -> Date? = Self.date) {
        var profile: RiderProfile?
        var training: TrainingState?
        var curve: PowerCurve?
        var points: [DatedLoadPoint] = []

        for item in snapshot.items where !item.deleted {
            switch item.payload {
            case let .profile(value): profile = value
            case let .trainingState(value): training = value
            case let .loadPoint(value): points.append(DatedLoadPoint(point: value, date: parseDate(value.date)))
            case let .curve(value): curve = value
            default: break
            }
        }

        self.profile = profile
        self.training = training
        self.curve = curve
        self.loadPoints = points.sorted { lhs, rhs in
            switch (lhs.date, rhs.date) {
            case let (left?, right?): return left < right
            case (_?, nil): return true
            case (nil, _?): return false
            case (nil, nil): return (lhs.point.date ?? "") < (rhs.point.date ?? "")
            }
        }
        source = snapshot.source
        asOf = snapshot.asOf
    }

    /// A publisher emits the profile/training/curve envelope even when every
    /// value is null or the load series is empty. That envelope is not yet
    /// usable dashboard data and should produce the honest empty state.
    var hasAnyData: Bool {
        if loadPoints.contains(where: { dated in
            let point = dated.point
            return point.tss != nil || point.ctl != nil || point.atl != nil || point.tsb != nil
        }) {
            return true
        }
        if let profile,
           profile.resolvedFTP != nil || profile.weightKg != nil
            || profile.power?.available == true
            || profile.heartRate?.available == true {
            return true
        }
        if let training,
           training.ftp != nil || training.cp != nil || training.wprime != nil
            || training.decoupling != nil {
            return true
        }
        guard let curve else { return false }
        return !(curve.measured ?? []).isEmpty
            || !(curve.allTime ?? []).isEmpty
            || !(curve.lastRide ?? []).isEmpty
            || !(curve.model ?? []).isEmpty
            || curve.cp != nil
            || curve.wprime != nil
    }

    /// The newest usable load record. A publisher can include a partial or
    /// undated placeholder, which must not displace a dated record when the
    /// training-state object is absent.
    var latestLoadPoint: LoadPoint? {
        loadPoints
            .filter { dated in
                let point = dated.point
                return dated.date != nil
                    && (point.ctl != nil || point.atl != nil || point.tsb != nil)
            }
            .max { lhs, rhs in
                guard let left = lhs.date, let right = rhs.date else { return false }
                return left < right
            }?
            .point
    }

    /// Keep a window relative to the newest point in the snapshot rather than
    /// the phone's current clock. This matters when an old cache is opened
    /// offline: its useful history must not disappear simply because the
    /// calendar moved on while the phone was disconnected.
    func points(for window: LoadWindow) -> [DatedLoadPoint] {
        guard let latest = loadPoints.compactMap(\.date).max()
        else { return [] }

        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(secondsFromGMT: 0)!
        let cutoff = calendar.date(
            byAdding: .day,
            value: -window.days,
            to: latest
        ) ?? latest
        return loadPoints.filter { point in
            guard let date = point.date else { return false }
            return date >= cutoff && date <= latest
        }
    }

    /// One positive, finite TSS day per load point, ready to draw as a bar.
    /// Zero, negative, missing and non-finite days draw nothing, as on Android.
    static func tssBars(_ points: [DatedLoadPoint]) -> [(date: Date, tss: Double)] {
        points.compactMap { dated in
            guard let date = dated.date, let tss = dated.point.tss,
                  tss.isFinite, tss > 0 else { return nil }
            return (date, tss)
        }
    }

    /// What VoiceOver reads for a load chart: at most `limit` spans of days,
    /// each with its training stress and where the three lines go.
    static func spoken(
        _ points: [DatedLoadPoint], limit: Int = 8, locale: Locale = .current
    ) -> [SpokenSpan] {
        let dated = points.filter { $0.date != nil }
        let size = max(1, (dated.count + limit - 1) / limit)
        return stride(from: 0, to: dated.count, by: size).compactMap { start in
            let span = dated[start..<min(start + size, dated.count)]
            guard let first = span.first?.date, let last = span.last?.date else { return nil }
            func line(_ name: String, _ key: KeyPath<LoadPoint, Double?>) -> String? {
                let values = span.compactMap { $0.point[keyPath: key] }.filter(\.isFinite)
                guard let from = values.first, let to = values.last else { return nil }
                let ends = [number(from), number(to)]
                return name + " " + (ends[0] == ends[1] ? ends[0] : ends.joined(separator: " to "))
            }
            let stress = tssBars(Array(span)).reduce(0) { $0 + $1.tss }
            return SpokenSpan(
                label: first == last
                    ? DateTicks.spoken(first, locale: locale)
                    : DateTicks.spoken(first, locale: locale) + " to "
                        + DateTicks.spoken(last, locale: locale),
                value: [
                    "TSS " + number(stress) + (span.count > 1 ? " in total" : ""),
                    line("CTL", \.ctl), line("ATL", \.atl), line("TSB", \.tsb),
                ].compactMap { $0 }.joined(separator: ", ")
            )
        }
    }

    /// Parse both the date-only load-point wire value and the timestamp shape
    /// used by the other cloud collections.
    static func date(_ value: String?) -> Date? {
        guard let value else { return nil }
        for formatter in dateFormatters {
            if let date = formatter.date(from: value) { return date }
        }
        return nil
    }

    /// Date-only first, because that is what every load point carries.
    ///
    /// Shared, and never mutated after construction: `DateFormatter` is
    /// documented thread-safe for parsing on iOS 7 and later, and building one
    /// per date is what made this screen stall (#582).
    private static let dateFormatters: [DateFormatter] = [
        "yyyy-MM-dd",
        "yyyy-MM-dd'T'HH:mm:ss.SSSXXXXX",
        "yyyy-MM-dd'T'HH:mm:ssXXXXX",
        "yyyy-MM-dd'T'HH:mm:ss.SSS",
        "yyyy-MM-dd'T'HH:mm:ss",
    ].map { format in
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.calendar = Calendar(identifier: .gregorian)
        formatter.timeZone = TimeZone(secondsFromGMT: 0)
        formatter.dateFormat = format
        return formatter
    }

    static func number(_ value: Double?, suffix: String = "") -> String {
        guard let value, value.isFinite else { return "—" }
        let formatted = String(format: "%.1f", value)
        let trimmed = formatted.hasSuffix(".0")
            ? String(formatted.dropLast(2))
            : formatted
        return trimmed + suffix
    }
}

private struct DashboardContent: View {
    @Bindable var model: DashboardModel
    let dashboard: DashboardData

    private var currentLoad: LoadPoint? { dashboard.latestLoadPoint }
    private var ftp: Double? { dashboard.training?.ftp ?? dashboard.profile?.resolvedFTP }

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.sp4) {
            if dashboard.source == .cache {
                CacheBanner(asOf: dashboard.asOf, subject: "dashboard")
            }

            // The desktop's tiles in the desktop's order. Its hero row, the
            // training status and the readiness ring, is absent because
            // neither is in the published snapshot.
            TileGrid {
                StatTile(
                    title: "Training FTP",
                    value: DashboardData.number(ftp, suffix: " W"),
                    valueColor: Palette.accent
                )
                StatTile(
                    title: "CP",
                    value: DashboardData.number(
                        dashboard.training?.cp ?? dashboard.curve?.cp, suffix: " W"
                    )
                )
                StatTile(
                    title: "W′",
                    value: DashboardData.number(
                        dashboard.training?.wprime ?? dashboard.curve?.wprime, suffix: " J"
                    )
                )
                StatTile(
                    title: "CTL (Fitness)",
                    value: DashboardData.number(dashboard.training?.ctl ?? currentLoad?.ctl)
                )
                StatTile(
                    title: "ATL (Fatigue)",
                    value: DashboardData.number(dashboard.training?.atl ?? currentLoad?.atl)
                )
                StatTile(
                    title: "TSB (Form)",
                    value: DashboardData.number(dashboard.training?.tsb ?? currentLoad?.tsb)
                )
                StatTile(
                    title: "Decoupling",
                    value: DashboardData.number(dashboard.training?.decoupling, suffix: "%")
                )
                StatTile(
                    title: "Body Weight",
                    value: DashboardData.number(dashboard.profile?.weightKg, suffix: " kg")
                )
            }

            LoadChart(
                points: dashboard.points(for: model.selectedWindow),
                window: $model.selectedWindow
            )
            CurveChart(curve: dashboard.curve, ftp: ftp)

            if !model.recentRides.isEmpty {
                RecentRidesStrip(rides: model.recentRides)
            }
        }
    }
}

/// What one Recent rides row prints. Pure so the strings are testable without
/// a view. The date goes through `RideFormatting.date`, which parses the
/// timestamp, rather than slicing the first ten characters of it.
struct RecentRideLine: Equatable {
    let date: String
    let detail: String
    let load: String

    init(_ summary: ActivitySummary, timeZone: TimeZone = .autoupdatingCurrent) {
        date = RideFormatting.date(summary.startTime, timeZone: timeZone)
        detail = RideFormatting.duration(summary.durationS)
            + " · " + RideFormatting.distance(summary.distanceM)
        var parts: [String] = []
        if let np = summary.np, np.isFinite { parts.append(RideFormatting.watts(np) + " NP") }
        if let tss = summary.tss, tss.isFinite { parts.append(RideFormatting.decimal(tss, 0) + " TSS") }
        load = parts.joined(separator: " · ")
    }
}

private struct RecentRidesStrip: View {
    let rides: [RideSummary]

    var body: some View {
        Panel {
            VStack(alignment: .leading, spacing: Spacing.sp2) {
                Text("Recent rides").heading(.lg)
                ForEach(rides) { ride in
                    let line = RecentRideLine(ride.summary)
                    HStack(alignment: .center, spacing: Spacing.sp2) {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(line.date)
                                .font(.manrope(.base, .semibold))
                                .foregroundStyle(Palette.textBright)
                            Text(line.detail)
                                .font(.manrope(.sm))
                                .foregroundStyle(Palette.muted)
                        }
                        Spacer(minLength: Spacing.sp2)
                        Text(line.load)
                            .font(.manrope(.sm, .bold))
                            .foregroundStyle(Palette.text)
                    }
                    .padding(.horizontal, Spacing.sp3)
                    .padding(.vertical, Spacing.sp2)
                    .background(Palette.surfaceInset, in: .rect(cornerRadius: Radius.md))
                    .accessibilityElement(children: .combine)
                }
            }
        }
        .accessibilityIdentifier("dashboard-recent-rides")
    }
}

struct LoadSeriesPoint: Identifiable {
    enum Metric: String, CaseIterable {
        case ctl = "CTL"
        case atl = "ATL"
        case tsb = "TSB"
        /// Daily training stress, drawn as bars under the lines.
        case tss = "TSS"

        var color: Color {
            switch self {
            case .tss: return Palette.chartBlockPast
            case .ctl: return Palette.s1
            case .atl: return Palette.s2
            case .tsb: return Palette.s3
            }
        }
    }

    let id: String
    let date: Date
    let metric: Metric
    let value: Double

    /// The CTL, ATL and TSB values of every dated point.
    static func series(_ points: [DatedLoadPoint]) -> [LoadSeriesPoint] {
        points.flatMap { dated -> [LoadSeriesPoint] in
            guard let date = dated.date else { return [] }
            let point = dated.point
            let values: [(LoadSeriesPoint.Metric, Double?)] = [
                (.ctl, point.ctl), (.atl, point.atl), (.tsb, point.tsb),
            ]
            return values.compactMap { metric, value in
                value.map {
                    LoadSeriesPoint(
                        id: "\(date.timeIntervalSince1970)-\(metric.rawValue)",
                        date: date, metric: metric, value: $0
                    )
                }
            }
        }
    }
}

struct LoadChart: View {
    let points: [DatedLoadPoint]
    @Binding var window: LoadWindow

    var body: some View {
        let series = LoadSeriesPoint.series(points)
        let bars = DashboardData.tssBars(points)
        ChartCard(title: "Fitness / Fatigue / Form") {
            SegmentedPills(
                label: "Window",
                options: LoadWindow.allCases,
                title: \.rawValue,
                selection: $window
            )
        } content: {
            if series.isEmpty && bars.isEmpty {
                EmptyChart(message: "No load history yet")
            } else {
                LegendRow {
                    ForEach(LoadSeriesPoint.Metric.allCases, id: \.self) { metric in
                        LegendChip(
                            title: metric.rawValue,
                            color: metric.color,
                            value: series.last { $0.metric == metric }
                                .map { DashboardData.number($0.value) }
                        )
                    }
                }
                chart(series, bars)
            }
        }
    }

    private func chart(
        _ series: [LoadSeriesPoint], _ bars: [(date: Date, tss: Double)]
    ) -> some View {
        let dates = bars.map(\.date) + series.map(\.date)
        let domain = DateTicks.domain(of: dates) ?? .distantPast ... .distantFuture
        return Chart {
            // Bars first so the lines draw over them. One chart, one y axis: a
            // 250-TSS day sets the top of the axis.
            ForEach(bars, id: \.date) { bar in
                BarMark(
                    x: .value("Date", bar.date, unit: .day, calendar: DateTicks.calendar),
                    y: .value("Load", bar.tss)
                )
                .foregroundStyle(LoadSeriesPoint.Metric.tss.color)
                .clipShape(barShape)
            }
            RuleMark(y: .value("Zero", 0))
                .foregroundStyle(Palette.axis)
                .lineStyle(ChartLine.grid)
                .accessibilityHidden(true)
            ForEach(series.filter { $0.metric == .ctl }) { point in
                AreaMark(
                    x: .value("Date", point.date),
                    y: .value("Load", point.value)
                )
                .foregroundStyle(point.metric.color.chartFill())
                .interpolationMethod(.linear)
                .accessibilityHidden(true)
            }
            ForEach(series) { point in
                LineMark(
                    x: .value("Date", point.date),
                    y: .value("Load", point.value),
                    series: .value("Series", point.metric.rawValue)
                )
                .foregroundStyle(point.metric.color)
                .lineStyle(point.metric == .ctl ? ChartLine.primary : ChartLine.secondary)
                .interpolationMethod(.linear)
            }
        }
        .chartLegend(.hidden)
        .chartXScale(domain: domain)
        .chartYAxisLabel { AxisTitle("Load") }
        .chartYAxis { gridYAxis() }
        // By the days drawn, not the window asked for: a new rider's year may
        // hold a fortnight.
        .fittedXAxis { DateTicks.ticks(for: dates, plotWidth: $0, measure: $1) }
        .spokenSpans(DashboardData.spoken(points), audioGraph: DayAudioGraph(
            title: "Fitness / Fatigue / Form", unit: "Load",
            series: LoadSeriesPoint.Metric.allCases.map { metric in
                DayAudioGraph.Series(
                    name: metric.rawValue, isContinuous: metric != .tss,
                    points: metric == .tss
                        ? bars.map { (day: $0.date, value: $0.tss) }
                        : series.filter { $0.metric == metric && $0.value.isFinite }
                            .map { (day: $0.date, value: $0.value) }
                )
            }
        ))
        .frame(minHeight: 240)
        .accessibilityIdentifier("dashboard-load-chart")
    }
}

private struct CurveSeriesPoint: Identifiable {
    enum Series: String, CaseIterable {
        case measured = "Last 90 days MMP"
        case allTime = "All-time MMP"
        case lastRide = "Last ride MMP"
        case model = "CP/W′ model"

        var color: Color {
            switch self {
            case .measured: return Palette.s2
            case .allTime: return Palette.s3
            case .lastRide: return Palette.s4
            case .model: return Palette.s1
            }
        }

        var line: StrokeStyle {
            switch self {
            case .measured: return ChartLine.primary
            case .allTime, .lastRide: return ChartLine.secondary
            case .model: return ChartLine.model
            }
        }
    }

    let id: String
    let duration: Double
    let power: Double
    let series: Series
}

private struct CurveChart: View {
    let curve: PowerCurve?
    let ftp: Double?

    private var points: [CurveSeriesPoint] {
        guard let curve else { return [] }
        let values: [(CurveSeriesPoint.Series, [CurvePoint])] = [
            (.measured, curve.measured ?? []),
            (.allTime, curve.allTime ?? []),
            (.lastRide, curve.lastRide ?? []),
            (.model, curve.model ?? []),
        ]
        return values.flatMap { series, curvePoints in
            curvePoints.compactMap { point in
                guard let duration = point.t, duration > 0,
                      let power = point.power, power.isFinite else { return nil }
                return CurveSeriesPoint(
                    id: "\(series.rawValue)-\(duration)",
                    duration: duration,
                    power: power,
                    series: series
                )
            }
        }
    }

    var body: some View {
        let points = points
        ChartCard(title: "Power–Duration Curve") {
            if points.isEmpty {
                EmptyChart(message: "No power data yet")
            } else {
                LegendRow {
                    ForEach(CurveSeriesPoint.Series.allCases, id: \.self) { series in
                        if points.contains(where: { $0.series == series }) {
                            LegendChip(title: series.rawValue, color: series.color)
                        }
                    }
                }
                chart(points)
            }
        }
    }

    private func chart(_ points: [CurveSeriesPoint]) -> some View {
        let durations = points.map(\.duration)
        let shortest = durations.min() ?? 1
        // A log scale cannot span nothing, which one lone duration would ask.
        let longest = max(durations.max() ?? 1, shortest * 1.01)
        return Chart {
            ForEach(points.filter { $0.series == .measured }) { point in
                AreaMark(
                    x: .value("Duration", point.duration),
                    y: .value("Power", point.power)
                )
                .foregroundStyle(point.series.color.chartFill(0.12))
                .interpolationMethod(.linear)
                .accessibilityHidden(true)
            }
            // The primary series last, so nothing is drawn over it.
            ForEach(CurveSeriesPoint.Series.allCases.reversed(), id: \.self) { series in
                ForEach(points.filter { $0.series == series }) { point in
                    LineMark(
                        x: .value("Duration", point.duration),
                        y: .value("Power", point.power),
                        series: .value("Series", series.rawValue)
                    )
                    .foregroundStyle(series.color)
                    .lineStyle(series.line)
                    .interpolationMethod(.linear)
                }
            }

            if let ftp, ftp.isFinite {
                RuleMark(y: .value("FTP", ftp))
                    .foregroundStyle(Palette.muted)
                    .lineStyle(ChartLine.reference)
                    .annotation(position: .top, alignment: .trailing) {
                        AxisTitle("FTP")
                    }
            }
        }
        .chartLegend(.hidden)
        .chartXAxisLabel(alignment: .center) { AxisTitle("Duration") }
        .chartYAxisLabel { AxisTitle("Power (W)") }
        .chartXScale(domain: shortest...longest, type: .log)
        .chartYAxis { gridYAxis() }
        .fittedXAxis { width, measure in
            AxisLabels.pick(
                DurationTicks.values.filter { $0 >= shortest && $0 <= longest },
                strides: [1, 2, 3, 4], in: width, measure: measure,
                position: { width * CGFloat(log($0 / shortest) / log(longest / shortest)) },
                texts: { $0.map(DurationTicks.label) }
            )
        }
        .frame(minHeight: 260)
        .accessibilityIdentifier("dashboard-power-curve-chart")
    }
}

/// The curve's duration ticks, evenly readable on a log axis.
private enum DurationTicks {
    static let values: [Double] = [1, 5, 15, 60, 300, 1_200, 3_600, 10_800]

    static func label(_ seconds: Double) -> String {
        if seconds < 60 { return "\(Int(seconds))s" }
        if seconds < 3_600 { return "\(Int(seconds / 60))m" }
        return "\(Int(seconds / 3_600))h"
    }
}
