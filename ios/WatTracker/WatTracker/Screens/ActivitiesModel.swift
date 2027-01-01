import Foundation
import Observation
import SwiftUI

/// What the activities list is allowed to show, and the reads that decide it.
///
/// The screen used to hold `snapshot` + `errorMessage` in `@State` and funnel
/// every failure into the message. That cannot express "stop showing this
/// rider's rides": a revoke observed during a pull-to-refresh wiped the
/// credential and the cache inside the session, but the already-rendered
/// snapshot stayed in the view, so the revoked rider's full ride list kept
/// rendering with an error line above it until the app was backgrounded. The
/// terminal states clear the data here, the way `DashboardModel` does.
@MainActor
@Observable
final class ActivitiesModel {
    enum Availability: Equatable {
        case available
        case unpaired
        case removed
    }

    private(set) var snapshot: CloudSnapshot?
    private(set) var availability: Availability = .available
    private(set) var errorMessage: String?
    private(set) var isLoading = false
    var selectedID: String?
    let wake = CloudWakeNotice()

    var rides: [RideSummary] { RideSummary.newestFirst(snapshot?.items ?? []) }

    /// Takes the session rather than building one.
    ///
    /// This screen used to build its own when none was passed in. That
    /// predates the gate: two sessions over one keychain credential means a
    /// sign-out or a revoke performed in Settings leaves this screen holding
    /// one that still believes it is paired, listing a signed-out rider's
    /// rides. The signing-key failure the old initialiser reported as
    /// `startupError` is the gate's to report now -- it never gets as far as
    /// showing this screen.
    ///
    /// `userInitiated` is pull to refresh: the rider asked, so a backoff left
    /// by the cloud waking up is lifted rather than making them wait it out.
    func refresh(session: (any ReadSession)?, userInitiated: Bool = false) async {
        // No session means the gate has not produced one: no credential yet,
        // or the signing key could not be read. Neither is a ride list.
        guard let session else {
            clear(.unpaired, message: CloudSession.Failure.notPaired.description)
            return
        }

        switch await session.deviceState {
        case .unpaired:
            clear(.unpaired, message: CloudSession.Failure.notPaired.description)
            return
        case .removed:
            clear(.removed, message: CloudSession.Failure.deviceRemoved.description)
            return
        case .paired:
            break
        }

        // First paint from cache before the network, the way the Dashboard
        // does it. In the view's `init` previously; the injected session is
        // not readable there.
        if snapshot == nil { snapshot = session.cached(.activities) }
        isLoading = true
        defer { isLoading = false }
        if userInitiated { await session.retryNowIfWaking() }
        do {
            snapshot = try await wake.during(session) { try await session.load(.activities) }
            availability = .available
            errorMessage = nil
            if selectedID == nil { selectedID = rides.first?.id }
        } catch let failure as CloudSession.Failure {
            switch failure {
            case .notPaired:
                clear(.unpaired, message: failure.description)
            case .deviceRemoved:
                clear(.removed, message: failure.description)
            default:
                // A cached, usable list stays visible when the refresh fails
                // for an ordinary network reason -- the session normally
                // returns it as `.cache` anyway. Revocation and unpairing are
                // handled above so they always clear the view.
                errorMessage = failure.description
            }
        } catch {
            errorMessage = String(describing: error)
        }
    }

    /// Leave nothing of the previous rider's rides behind.
    private func clear(_ availability: Availability, message: String) {
        self.availability = availability
        snapshot = nil
        selectedID = nil
        errorMessage = message
    }
}

struct RideSummary: Identifiable {
    let id: String
    let activityID: Int
    let summary: ActivitySummary
    let startedAt: String

    /// The live rides in `items`, newest first. Shared by the Activities list
    /// and the dashboard's Recent rides strip so they cannot disagree on order.
    static func newestFirst(_ items: [CloudItem]) -> [RideSummary] {
        items.compactMap(RideSummary.init(item:)).sorted {
            if $0.startedAt != $1.startedAt { return $0.startedAt > $1.startedAt }
            return $0.id > $1.id
        }
    }

    init?(item: CloudItem) {
        guard !item.deleted, case let .activity(summary) = item.payload else { return nil }
        let numericID = summary.id.map(Int.init)
            ?? Int(item.id.split(separator: "-").last ?? "")
        guard let numericID else { return nil }
        id = item.id
        activityID = numericID
        self.summary = summary
        startedAt = summary.startTime ?? ""
    }
}

struct StreamPoint: Identifiable { let id: Int; let time: Double; let value: Double }

struct StreamSeries: Identifiable {
    let id: String
    let title: String
    let color: Color
    let points: [StreamPoint]

    static func all(in payload: ActivityStreams) -> [StreamSeries] {
        let channels = payload.streams
        return [
            make("power", "Power (W)", Palette.sPower, channels.power, channels.time),
            make("heart-rate", "Heart rate (bpm)", Palette.sHR, channels.heartrate, channels.time),
            make("cadence", "Cadence (rpm)", Palette.sCadence, channels.cadence, channels.time),
            make("altitude", "Altitude (m)", Palette.sContext, channels.altitude, channels.time),
        ].compactMap { $0 }
    }

    private static func make(
        _ id: String, _ title: String, _ color: Color,
        _ values: [Double?]?, _ times: [Double?]?
    ) -> StreamSeries? {
        guard let values else { return nil }
        let points = values.enumerated().compactMap { index, value -> StreamPoint? in
            guard let value, value.isFinite else { return nil }
            let time: Double
            if let times, index < times.count, let candidate = times[index], candidate.isFinite {
                time = candidate
            } else { time = Double(index) }
            return StreamPoint(id: index, time: time, value: value)
        }
        guard !points.isEmpty else { return nil }
        return StreamSeries(id: id, title: title, color: color, points: points)
    }
}

/// A y-axis of the combined ride chart: real-unit ticks over `lower...upper`.
struct ChartAxis: Equatable {
    let lower: Double
    let upper: Double
    let ticks: [Double]
    let title: String

    /// Tick positions on the shared 0...1 plot band.
    var scaledTicks: [Double] { ticks.map { ($0 - lower) / (upper - lower) } }

    /// Real value at a 0...1 plot position (inverse of the series scaling).
    func value(atScaled position: Double) -> Double { lower + position * (upper - lower) }

    /// Zero-based "nice" axis covering `values` (negatives extend the floor).
    static func zeroBased(for values: [Double], title: String) -> ChartAxis {
        let hi = values.max() ?? 0, lo = min(0, values.min() ?? 0)
        let (ticks, lower, upper) = ChartTicks.nice(lower: lo, upper: hi, target: 5)
        return ChartAxis(lower: lower, upper: upper, ticks: ticks, title: title)
    }
}

enum ChartTicks {
    /// Round tick values with 1/2/5 x 10^n steps; the returned bounds enclose
    /// `lower...upper` and always span a positive range.
    static func nice(lower: Double, upper: Double, target: Int) -> (ticks: [Double], lower: Double, upper: Double) {
        let hi = max(upper, lower), span = hi - lower
        let rough = (span > 1e-9 ? span : 1) / Double(max(target, 1))
        let magnitude = pow(10, floor(log10(rough)))
        let step = [1.0, 2, 5, 10].map { $0 * magnitude }.first { $0 >= rough } ?? 10 * magnitude
        let lo = (lower / step).rounded(.down) * step
        var top = (hi / step).rounded(.up) * step
        if top <= lo { top = lo + step }
        let count = Int(((top - lo) / step).rounded())
        return ((0...count).map { lo + Double($0) * step }, lo, top)
    }

    /// Minute ticks for 0...`minutes`: whole-minute steps, at most ~6 labels.
    static func minutes(upTo minutes: Double) -> [Double] {
        guard minutes.isFinite, minutes > 0 else { return [0] }
        let step = [1.0, 2, 5, 10, 15, 20, 30, 60, 120, 240].first { minutes / $0 <= 6 } ?? 480
        return Array(stride(from: 0.0, through: minutes, by: step))
    }
}

/// One series of the combined ride chart, rescaled onto a shared 0...1 band.
/// Mirrors the desktop chart (wattracker/web/static/app.js, renderActivityDetail):
/// power has its own left axis, heart rate and cadence share one right axis
/// (both zero-based), and altitude is a faint filled background on an auto
/// (min...max) scale with no axis.
struct CombinedChartSeries: Identifiable {
    struct Point: Identifiable { let id: Int; let minutes: Double; let value: Double; let scaled: Double }
    let id: String
    let title: String
    let color: Color
    let isBackground: Bool
    let lower: Double
    let upper: Double
    let points: [Point]

    /// Desktop draws altitude as fill 0.12 / border 0.35 of the context colour.
    static let altitudeFillOpacity = 0.12
    static let altitudeLineOpacity = 0.35

    /// Altitude first (drawn behind), then power, heart rate, cadence.
    static func build(from payload: ActivityStreams, durationSeconds: Double? = nil) -> [CombinedChartSeries] {
        let all = StreamSeries.all(in: payload)
        let order = ["altitude", "power", "heart-rate", "cadence"]
        let clock = MinutesClock(payload, durationSeconds: durationSeconds)
        let powerAxis = axis(.power, in: all)
        let sharedAxis = axis(.shared, in: all)
        return order.compactMap { id in
            guard let source = all.first(where: { $0.id == id }) else { return nil }
            let isAltitude = id == "altitude"
            let values = source.points.map(\.value)
            let lo: Double, hi: Double
            if isAltitude {
                lo = values.min() ?? 0; hi = values.max() ?? 0
            } else {
                let a = id == "power" ? powerAxis : sharedAxis
                lo = a?.lower ?? 0; hi = a?.upper ?? 1
            }
            let span = hi - lo
            let points = source.points.map { p in
                Point(id: p.id, minutes: clock.minutes(for: p), value: p.value,
                      scaled: span > 0 ? (p.value - lo) / span : 0.5)
            }
            return CombinedChartSeries(
                id: id, title: source.title,
                color: source.color,
                isBackground: isAltitude, lower: lo, upper: hi, points: points)
        }
    }

    enum Side { case power, shared }

    /// Left (power, "W") or right (heart rate + cadence, "bpm / rpm") axis,
    /// built from every series on that side whether or not it is hidden, so
    /// toggling the legend never rescales the plot.
    static func axis(_ side: Side, in all: [StreamSeries]) -> ChartAxis? {
        let ids: Set<String> = side == .power ? ["power"] : ["heart-rate", "cadence"]
        let values = all.filter { ids.contains($0.id) }.flatMap { $0.points.map(\.value) }
        guard !values.isEmpty else { return nil }
        return .zeroBased(for: values, title: side == .power ? "W" : "bpm / rpm")
    }

    /// X-axis extent in minutes (0...ride length) for a built chart.
    static func extent(_ series: [CombinedChartSeries]) -> Double {
        series.flatMap(\.points).map(\.minutes).max() ?? 0
    }
}

/// Everything the ride chart draws from one stream load, so that selecting a
/// sample or hiding a series does not work it out again.
final class StreamChartData {
    let series: [CombinedChartSeries]
    let powerAxis: ChartAxis?
    let sharedAxis: ChartAxis?
    /// Where the x axis ends, in minutes.
    let xEnd: Double
    let xTicks: [Double]
    /// Every selectable sample. See `StreamSelection`.
    let xs: [Double]

    init(streams: ActivityStreams, durationSeconds: Double?) {
        series = CombinedChartSeries.build(from: streams, durationSeconds: durationSeconds)
        let all = StreamSeries.all(in: streams)
        powerAxis = CombinedChartSeries.axis(.power, in: all)
        sharedAxis = CombinedChartSeries.axis(.shared, in: all)
        let extent = CombinedChartSeries.extent(series)
        xTicks = ChartTicks.minutes(upTo: extent)
        xEnd = max(extent, 1.0 / 60)
        xs = StreamSelection.xs(in: series)
    }

    /// What the selected time reads, or nil with nothing selected.
    func readout(at minutes: Double?, hidden: Set<String>) -> StreamReadout? {
        guard let minutes, let index = StreamSelection.nearestIndex(xs: xs, at: minutes)
        else { return nil }
        return StreamReadout(series: series, xs: xs, index: index, hidden: hidden)
    }
}

/// Keeps the last `StreamChartData`, and makes a new one only for other
/// streams or another duration. A view holds one in `@State`.
class StreamChartCache {
    private var last: (streams: ActivityStreams, durationSeconds: Double?, data: StreamChartData)?

    func data(for streams: ActivityStreams, durationSeconds: Double?) -> StreamChartData {
        if let last, last.durationSeconds == durationSeconds, last.streams == streams {
            return last.data
        }
        let data = StreamChartData(streams: streams, durationSeconds: durationSeconds)
        last = (streams, durationSeconds, data)
        return data
    }
}

/// The selected time on the ride chart. Only the views drawn over and under
/// the plot read it, so selecting a sample does not redraw the plot.
@MainActor
@Observable
final class StreamSelectionState {
    var minutes: Double?
}

/// Selection uses the union of plotted sample positions, never a second clock.
enum StreamSelection {
    static func xs(in series: [CombinedChartSeries]) -> [Double] {
        Array(Set(series.flatMap(\.points).map(\.minutes))).sorted()
    }

    /// Expanded scrubbing clamps to an edge sample even in the label gutters
    /// or beyond the plot vertically. Inline taps outside the plot clear.
    static func plotX(at point: CGPoint, frame: CGRect, dragging: Bool) -> Double? {
        guard dragging || frame.contains(point) else { return nil }
        return min(max(point.x, frame.minX), frame.maxX) - frame.minX
    }

    /// Binary search; an exact midpoint belongs to the earlier sample.
    static func nearestIndex(xs: [Double], at x: Double) -> Int? {
        guard !xs.isEmpty, x.isFinite else { return nil }
        var low = 0, high = xs.count
        while low < high {
            let mid = low + (high - low) / 2
            if xs[mid] < x { low = mid + 1 } else { high = mid }
        }
        if low == 0 { return 0 }
        if low == xs.count { return xs.count - 1 }
        return x - xs[low - 1] <= xs[low] - x ? low - 1 : low
    }
}

struct StreamReadout {
    let minutes: Double
    let text: String

    /// `xs` is `StreamSelection.xs(in: series)`.
    init?(series: [CombinedChartSeries], xs: [Double], index: Int, hidden: Set<String>) {
        guard xs.indices.contains(index) else { return nil }
        let selected = xs[index]
        minutes = selected
        let seconds = max(0, Int((minutes * 60).rounded()))
        let time = seconds >= 3_600
            ? String(format: "%d:%02d:%02d", seconds / 3_600, seconds % 3_600 / 60, seconds % 60)
            : String(format: "%d:%02d", seconds / 60, seconds % 60)
        let channels = [("power", "W"), ("cadence", "rpm"), ("heart-rate", "bpm")]
        let values = channels.compactMap { id, unit -> String? in
            guard !hidden.contains(id) else { return nil }
            let point = series.first { $0.id == id }?.points.first { $0.minutes == selected }
            return point.map { "\(Int($0.value.rounded())) \(unit)" } ?? "— \(unit)"
        }
        text = ([time] + values).joined(separator: " · ")
    }
}

/// Converts a stream sample to true elapsed minutes.
///
/// The cloud's `time` channel is usually all nil: the desktop stores ISO
/// timestamps and the publisher's numeric downsampler drops them. Falling back
/// to the sample index (as this once did) labelled a 1,500-point downsample of
/// an 86-minute ride 0...25 minutes. With the ride duration known, samples are
/// spread evenly over 0...duration (the downsample is uniform); without it, 1 Hz
/// is assumed.
struct MinutesClock {
    private let hasTime: Bool
    private let count: Int
    private let durationSeconds: Double?

    init(_ payload: ActivityStreams, durationSeconds: Double?) {
        let c = payload.streams
        hasTime = (c.time ?? []).contains { $0?.isFinite == true }
        count = [c.power, c.heartrate, c.cadence, c.altitude, c.time]
            .map { $0?.count ?? 0 }.max() ?? 0
        self.durationSeconds = durationSeconds.flatMap { $0.isFinite && $0 > 0 ? $0 : nil }
    }

    func minutes(for point: StreamPoint) -> Double {
        if hasTime { return point.time / 60 }
        if let durationSeconds, count > 1 {
            return Double(point.id) / Double(count - 1) * durationSeconds / 60
        }
        return Double(point.id) / 60
    }
}

struct ZoneGroup: Identifiable {
    let id: String
    let title: String
    let rows: [ZoneRow]

    static func extract(from value: JSONValue?) -> [ZoneGroup] {
        [("power", "Power zones"), ("heart_rate", "Heart-rate zones")].compactMap {
            (key, title) -> ZoneGroup? in
            guard case let .array(values)? = value?[key]?["zones"] else { return nil }
            let rows = values.enumerated().compactMap { index, value -> ZoneRow? in
                guard let rawSeconds = value["seconds"]?.doubleValue else {
                    return nil
                }
                // Keep unreached zones; only missing/non-numeric time drops a row.
                // Invalid negative or non-finite time is shown as zero on both clients.
                let seconds = rawSeconds.isFinite && rawSeconds >= 0 ? rawSeconds : 0
                return ZoneRow(
                    id: "\(key)-\(index)",
                    label: value["label"]?.stringValue ?? "Z\(index + 1)",
                    seconds: seconds,
                    percent: value["percent"]?.doubleValue ?? 0,
                    duration: value["duration"]?.stringValue
                )
            }
            return rows.isEmpty ? nil : ZoneGroup(id: key, title: title, rows: rows)
        }
    }
}

struct ZoneRow: Identifiable {
    let id: String
    let label: String
    let seconds: Double
    let percent: Double
    let duration: String?

    init(id: String, label: String, seconds: Double, percent: Double, duration: String? = nil) {
        self.id = id
        self.label = label
        self.seconds = seconds
        self.percent = percent
        self.duration = duration
    }

    var durationText: String { duration ?? ZoneFormatting.duration(seconds) }
}

enum ZoneFormatting {
    // Mirrors wattracker/analysis/zones.py:55-59: zone minutes are not padded.
    static func duration(_ seconds: Double?) -> String {
        guard let seconds, seconds.isFinite, seconds >= 0 else { return "—" }
        let total = Int(seconds.rounded(.toNearestOrEven)), hours = total / 3_600
        let minutes = (total % 3_600) / 60, remainder = total % 60
        return hours > 0 ? String(format: "%d:%02d:%02d", hours, minutes, remainder)
            : String(format: "%d:%02d", minutes, remainder)
    }
}

/// The time-in-zone bar. Every zone uses the one fill, `Palette.s3`, as the
/// desktop's table does: the row's label names the zone and the bar only says
/// how much of the ride it took.
enum ZoneStyle {
    /// A zone's percent as the bar's fraction of its track, clamped to
    /// 0...1; a nil or non-finite percent draws no bar.
    static func barFraction(percent: Double?) -> Double {
        guard let percent, percent.isFinite else { return 0 }
        return min(max(percent / 100, 0), 1)
    }
}

/// The one reader and writer of the ride start times the server publishes,
/// shared by every screen that shows one. Reads what Android's
/// `PublishedTime.kt` reads, so both apps show a ride at the same time.
enum PublishedTime {
    /// `value` as an instant, or nil when it is not a published timestamp.
    ///
    /// A time without an offset is UTC: the server writes those from UTC
    /// datetimes, with up to six fractional digits. Nothing else is guessed
    /// at. A bare date in particular is a day, not an instant, and must never
    /// be moved by a time zone, so it is refused.
    static func instant(_ value: String?) -> Date? {
        let pattern = #/
            (\d{4})-(\d{2})-(\d{2})[Tt](\d{2}):(\d{2})
            (?: :(\d{2}) (?: \.(\d{0,9}) )? )?
            ( [Zz] | ([+\-])(\d{2}):(\d{2}) )?
        /#.asciiOnlyDigits()
        guard let match = value?.wholeMatch(of: pattern)?.output else { return nil }
        let parts = DateComponents(
            year: Int(match.1), month: Int(match.2), day: Int(match.3),
            hour: Int(match.4), minute: Int(match.5), second: match.6.flatMap { Int($0) } ?? 0
        )
        // `date(from:)` alone would roll 30 February over into March.
        guard parts.isValidDate(in: DateTicks.calendar),
              let date = DateTicks.calendar.date(from: parts) else { return nil }
        var offset = 0
        if let sign = match.9, let hours = match.10.flatMap({ Int($0) }),
           let minutes = match.11.flatMap({ Int($0) }) {
            offset = hours * 3_600 + minutes * 60
            guard minutes < 60, offset <= 18 * 3_600 else { return nil }
            if sign == "-" { offset = -offset }
        }
        let fraction = match.7.flatMap { Double("0.\($0)") } ?? 0
        return date.addingTimeInterval(fraction - Double(offset))
    }

    /// `value` as the rider's own date and time of day, or nil when it is not
    /// a published timestamp. The zone and calendar are parameters for tests.
    static func text(
        _ value: String?,
        timeZone: TimeZone = .autoupdatingCurrent,
        calendar: Calendar = .autoupdatingCurrent,
        locale: Locale = .autoupdatingCurrent
    ) -> String? {
        instant(value).map {
            Date.FormatStyle(
                date: .abbreviated, time: .shortened,
                locale: locale, calendar: calendar, timeZone: timeZone
            ).format($0)
        }
    }
}

enum RideFormatting {
    static func date(_ value: String?, timeZone: TimeZone = .autoupdatingCurrent) -> String {
        guard let value else { return "Unknown date" }
        return PublishedTime.text(value, timeZone: timeZone)
            ?? value.replacingOccurrences(of: "T", with: " ")
    }

    static func relative(_ date: Date) -> String {
        RelativeDateTimeFormatter().localizedString(for: date, relativeTo: Date())
    }

    static func duration(_ seconds: Double?) -> String {
        guard let seconds, seconds.isFinite, seconds >= 0 else { return "—" }
        let total = Int(seconds.rounded(.toNearestOrEven)), hours = total / 3_600
        let minutes = (total % 3_600) / 60, remainder = total % 60
        return hours > 0 ? String(format: "%d:%02d:%02d", hours, minutes, remainder)
            : String(format: "%02d:%02d", minutes, remainder)
    }

    static func distance(_ meters: Double?) -> String {
        guard let meters, meters.isFinite else { return "—" }
        return String(format: "%.1f km", meters / 1_000)
    }

    static func watts(_ value: Double?) -> String {
        guard let value, value.isFinite else { return "—" }
        return "\(Int(value.rounded())) W"
    }

    static func decimal(_ value: Double?, _ places: Int) -> String {
        guard let value, value.isFinite else { return "—" }
        return String(format: "%.*f", places, value)
    }
}
