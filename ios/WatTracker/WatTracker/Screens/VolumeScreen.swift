import Charts
import Foundation
import Observation
import SwiftUI

struct VolumeScreen: View {
    @Environment(SessionGate.self) private var gate
    @State private var model = VolumeScreenModel()

    var body: some View {
        ScreenScaffold(
            title: "Volume",
            subtitle: "Weekly training totals"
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
                    symbol: "arrow.triangle.2.circlepath",
                    title: "Syncing volume…",
                    showsProgress: true
                )
            }
        case .unpaired:
            StatusPanel(
                symbol: "link.badge.plus",
                title: "Pair your desktop",
                message: "Pair this device to see your training volume."
            )
        case .removed:
            StatusPanel(
                symbol: "lock.slash",
                title: "Device removed",
                message: "Pair this device again from the desktop to continue."
            )
        case .noData:
            StatusPanel(
                symbol: "chart.bar",
                title: "No volume data yet",
                message: "Your paired desktop has not published any weekly totals yet."
            )
        case let .error(message):
            StatusPanel(
                symbol: "exclamationmark.triangle",
                title: "Volume unavailable",
                message: message,
                level: .alert
            )
        case let .ready(data):
            VolumeContent(model: model, data: data)
        }
    }
}

@MainActor
@Observable
final class VolumeScreenModel {
    enum State {
        case starting
        case unpaired
        case removed
        case noData
        case error(String)
        case ready(VolumeData)
    }

    private(set) var state: State = .starting
    var selectedMetric: VolumeMetric = .hours
    let wake = CloudWakeNotice()

    var isReady: Bool {
        if case .ready = state { return true }
        return false
    }
    var selectedRange: VolumeRange = .last12

    func start(session: (any ReadSession)?, userInitiated: Bool = false) async {
        state = .starting
        guard let session else {
            state = .unpaired
            return
        }

        switch await session.deviceState {
        case .unpaired:
            state = .unpaired
            return
        case .removed:
            state = .removed
            return
        case .paired:
            break
        }

        if let cached = session.cached(.volume) {
            apply(cached)
        }

        if userInitiated { await session.retryNowIfWaking() }
        do {
            apply(try await wake.during(session) { try await session.load(.volume) })
        } catch let failure as CloudSession.Failure {
            switch failure {
            case .notPaired:
                state = .unpaired
            case .deviceRemoved:
                state = .removed
            default:
                if case .ready = state { return }
                state = .error(failure.description)
            }
        } catch {
            if case .ready = state { return }
            state = .error(error.localizedDescription)
        }
    }

    private func apply(_ snapshot: CloudSnapshot) {
        let data = VolumeData(snapshot: snapshot)
        state = data.weeks.isEmpty ? .noData : .ready(data)
    }
}

private struct VolumeContent: View {
    @Bindable var model: VolumeScreenModel
    let data: VolumeData

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.sp4) {
            if data.source == .cache {
                CacheBanner(asOf: data.asOf, subject: "volume")
            }

            VStack(alignment: .leading, spacing: Spacing.sp3) {
                HStack(spacing: Spacing.sp3) {
                    Text("At a glance").heading(.lg)
                    PeriodPill(text: model.selectedRange.title)
                }
                VolumeMetricPicker(
                    data: data,
                    range: model.selectedRange,
                    selection: $model.selectedMetric
                )
            }

            ChartCard(title: "Weekly volume") {
                SegmentedPills(
                    label: "Range",
                    options: VolumeRange.allCases,
                    title: \.shortTitle,
                    selection: $model.selectedRange
                )
                .accessibilityIdentifier("volume-range-picker")
            } content: {
                VolumeChart(
                    weeks: data.weeks(for: model.selectedRange),
                    metric: model.selectedMetric
                )
            }

            VolumePeriodSummaryRow(data: data, metric: model.selectedMetric)
        }
    }
}

extension VolumeMetric {
    /// The desktop's colour for this metric, in its tile and in the chart.
    var color: Color {
        switch self {
        case .hours: Palette.s1
        case .tss: Palette.s2
        case .distanceKm: Palette.s3
        case .calories: Palette.s4
        }
    }
}

/// The metric tiles. As on the desktop they are the metric selector as well:
/// tapping one plots it in the chart below.
private struct VolumeMetricPicker: View {
    let data: VolumeData
    let range: VolumeRange
    @Binding var selection: VolumeMetric

    var body: some View {
        let weeks = data.weeks(for: range)
        let summary = data.summary(for: range)
        TileGrid(minimum: 140) {
            ForEach(VolumeMetric.allCases) { metric in
                Button { selection = metric } label: {
                    VolumeMetricTile(
                        metric: metric,
                        total: VolumeFormat.value(summary.value(for: metric), metric: metric),
                        values: weeks.map(metric.value(from:)),
                        change: data.change(for: metric, range: range),
                        isSelected: metric == selection
                    )
                }
                .buttonStyle(.plain)
                .accessibilityAddTraits(metric == selection ? .isSelected : [])
                .accessibilityHint("Plots this metric in the chart")
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Metric")
        .accessibilityIdentifier("volume-metric-picker")
    }
}

private struct VolumeMetricTile: View {
    let metric: VolumeMetric
    let total: String
    let values: [Double]
    let change: Double?
    let isSelected: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.sp2) {
            StatText(title: metric.title, value: total)
            Sparkline(values: values, color: metric.color)
                .frame(height: 30)
                .accessibilityHidden(true)
            // Always present, so the tiles stay one height.
            Text(change.map { ($0 >= 0 ? "▲ " : "▼ ") + VolumeFormat.percent($0) + " vs prev" } ?? " ")
                .font(.manrope(.xs, .medium))
                .foregroundStyle(Palette.muted)
                .lineLimit(1)
                .minimumScaleFactor(0.8)
                .accessibilityLabel(
                    change.map {
                        "changed " + VolumeFormat.percent($0) + " from the previous period"
                    } ?? ""
                )
            Capsule()
                .fill(isSelected ? Palette.accent : .clear)
                .frame(height: 3)
        }
        .padding(Spacing.sp4)
        .background {
            PanelSurface(fill: isSelected ? Palette.surface2 : Palette.panel)
        }
        .contentShape(.rect(cornerRadius: Radius.xl))
        .accessibilityElement(children: .combine)
    }
}

/// A tile's trend line. Its floor is zero, like the chart's.
private struct Sparkline: View {
    let values: [Double]
    let color: Color

    var body: some View {
        GeometryReader { proxy in
            let points = points(in: proxy.size)
            if points.count > 1 {
                Path { path in
                    path.move(to: CGPoint(x: 0, y: proxy.size.height))
                    points.forEach { path.addLine(to: $0) }
                    path.addLine(to: CGPoint(x: proxy.size.width, y: proxy.size.height))
                    path.closeSubpath()
                }
                .fill(color.opacity(0.18))
                Path { path in path.addLines(points) }
                    .stroke(color, style: StrokeStyle(lineWidth: 1.5, lineJoin: .round))
            }
        }
    }

    private func points(in size: CGSize) -> [CGPoint] {
        guard let top = values.max(), top > 0, values.count > 1 else { return [] }
        return values.enumerated().map { index, value in
            CGPoint(
                x: size.width * CGFloat(index) / CGFloat(values.count - 1),
                y: size.height * (1 - CGFloat(max(0, value) / top) * 0.95)
            )
        }
    }
}

private struct VolumeChartPoint: Identifiable {
    let weekStart: Date
    let value: Double

    var id: Date { weekStart }
}

struct VolumeChart: View {
    let weeks: [VolumeWeek]
    let metric: VolumeMetric

    private var points: [VolumeChartPoint] {
        weeks.compactMap { week in
            guard let date = DashboardData.date(week.weekStart) else { return nil }
            return VolumeChartPoint(
                weekStart: date,
                value: metric.value(from: week)
            )
        }
    }

    /// What VoiceOver reads for a volume chart: each week, or at most `limit`
    /// runs of them when there are more.
    static func spoken(
        _ weeks: [VolumeWeek], metric: VolumeMetric, limit: Int = 13, locale: Locale = .current
    ) -> [SpokenSpan] {
        let dated = weeks.compactMap { week in
            DashboardData.date(week.weekStart).map { (start: $0, value: metric.value(from: week)) }
        }
        return SpokenSpan.runs(dated, limit: limit).compactMap { run in
            guard let first = run.first, let last = run.last,
                  let days = DateTicks.domain(of: [first.start, last.start], barDays: 7)
            else { return nil }
            func text(_ value: Double) -> String { VolumeFormat.value(value, metric: metric) }
            let name = DateTicks.spoken(first.start, locale: locale)
            guard run.count > 1 else {
                return SpokenSpan(days: days, label: "Week of " + name, value: text(first.value))
            }
            let values = run.map(\.value)
            let low = text(values.min() ?? 0), high = text(values.max() ?? 0)
            return SpokenSpan(
                days: days,
                label: "Weeks of \(name) to \(DateTicks.spoken(last.start, locale: locale))",
                value: "\(text(values.reduce(0, +))) in total, "
                    + (low == high ? low : "\(low) to \(high)") + " a week"
            )
        }
    }

    private var average: Double? {
        guard !points.isEmpty else { return nil }
        return points.reduce(0) { $0 + $1.value } / Double(points.count)
    }

    var body: some View {
        if points.isEmpty {
            EmptyChart(message: "No weeks in this range")
        } else {
            let weekStarts = points.map(\.weekStart)
            let label = "\(metric.title) by week"
                + (average.map { ", average \(VolumeFormat.value($0, metric: metric))" } ?? "")
            let domain = DateTicks.domain(of: weekStarts, barDays: 7)
                ?? .distantPast ... .distantFuture
            Chart {
                ForEach(points) { point in
                    BarMark(
                        x: .value(
                            "Week", point.weekStart, unit: .weekOfYear,
                            calendar: DateTicks.calendar
                        ),
                        y: .value(metric.title, point.value)
                    )
                    .foregroundStyle(metric.color.opacity(0.4))
                    .clipShape(barShape)
                }

                if let average {
                    RuleMark(y: .value("Weekly average", average))
                        .foregroundStyle(metric.color)
                        .lineStyle(ChartLine.model)
                        .annotation(position: .top, alignment: .trailing) {
                            Text("avg \(VolumeFormat.value(average, metric: metric))")
                                .font(.manrope(.tick, .bold))
                                .foregroundStyle(Palette.textBright)
                        }
                }
            }
            .chartYAxisLabel { AxisTitle(metric.unit) }
            .chartXScale(domain: domain)
            .fittedXAxis { DateTicks.weekTicks(for: weekStarts, plotWidth: $0, measure: $1) }
            .spokenSpans(Self.spoken(weeks, metric: metric), in: domain, label: label,
                         identifier: "volume-chart", audioGraph: DayAudioGraph(
                title: metric.title, unit: metric.unit,
                series: [.init(
                    name: metric.title, isContinuous: false,
                    points: points.map { (day: $0.weekStart, value: $0.value) }
                )]
            ))
            .chartYAxis { gridYAxis() }
            .frame(minHeight: 230)
        }
    }
}

private struct VolumePeriodSummaryRow: View {
    let data: VolumeData
    let metric: VolumeMetric

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.sp3) {
            Text("Period summary · \(metric.title)").heading(.lg)
            TileGrid {
                ForEach(VolumeRange.allCases) { range in
                    let value = VolumeFormat.value(
                        data.summary(for: range).value(for: metric), metric: metric
                    )
                    StatTile(title: range.title, value: value)
                        .accessibilityLabel("\(range.title): \(value)")
                }
            }
        }
    }
}

private enum VolumeFormat {
    static func value(_ value: Double, metric: VolumeMetric) -> String {
        let decimals = metric == .hours || metric == .distanceKm ? 1 : 0
        let format = decimals == 0 ? "%.0f" : "%.1f"
        return String(format: format, locale: .current, value) + " " + metric.unit
    }

    static func percent(_ value: Double) -> String {
        String(format: "%+.0f%%", locale: .current, value * 100)
    }
}
