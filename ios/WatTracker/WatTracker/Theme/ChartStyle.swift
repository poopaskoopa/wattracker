import Charts
import SwiftUI
import UIKit

// What every chart in the app shares, matching `chart-theme.js` on the
// desktop: horizontal gridlines only, no axis lines, muted semibold ticks and
// a surface-2 readout.

enum ChartLine {
    /// The series a chart is about. It also gets a gradient fill.
    static let primary = StrokeStyle(lineWidth: 2.5, lineCap: .round, lineJoin: .round)
    static let secondary = StrokeStyle(lineWidth: 2, lineCap: .round, lineJoin: .round)
    /// Computed rather than measured.
    static let model = StrokeStyle(lineWidth: 2, lineCap: .round, lineJoin: .round, dash: [5, 4])
    /// A reference such as FTP.
    static let reference = StrokeStyle(lineWidth: 1.5, dash: [6, 4])
    static let grid = StrokeStyle(lineWidth: 1)
    /// The rule through a selected sample.
    static let selection = StrokeStyle(lineWidth: 1, dash: [4, 3])
    /// Recorded streams carry well over a thousand samples, so they are drawn
    /// thinner, at the desktop ride chart's own weights.
    static let primaryTrace = StrokeStyle(lineWidth: 1.75, lineJoin: .round)
    static let trace = StrokeStyle(lineWidth: 1.5, lineJoin: .round)
}

extension Color {
    /// The fill under a chart's primary line.
    func chartFill(_ strength: Double = 0.18) -> LinearGradient {
        LinearGradient(
            colors: [opacity(strength), opacity(strength * 0.12)],
            startPoint: .top, endPoint: .bottom
        )
    }
}

/// A y axis: gridlines and ticks, no line.
@AxisContentBuilder
func gridYAxis() -> some AxisContent {
    AxisMarks(position: .leading) { _ in
        AxisGridLine(stroke: ChartLine.grid)
            .foregroundStyle(Palette.chartGrid)
        AxisValueLabel()
            .font(.manrope(.tick, .semibold))
            .foregroundStyle(Palette.muted)
    }
}

/// The title of an axis.
struct AxisTitle: View {
    let text: String
    let color: Color

    /// Pass a `color` when the scale belongs to one series.
    init(_ text: String, color: Color = Palette.muted) {
        self.text = text
        self.color = color
    }

    var body: some View {
        Text(text)
            .font(.manrope(.tick, .semibold))
            .foregroundStyle(color)
    }
}

/// The rounded end of a bar. Its base stays square on the axis.
let barShape = UnevenRoundedRectangle(
    topLeadingRadius: Radius.sm, topTrailingRadius: Radius.sm
)

extension View {
    /// The box a chart's readout sits in.
    func chartReadout() -> some View {
        padding(.horizontal, Spacing.sp3)
            .padding(.vertical, Spacing.sp2)
            .background(Palette.surface2, in: .rect(cornerRadius: Radius.md))
    }
}

/// A chart card: heading, optional controls, a hairline, then the chart.
struct ChartCard<Controls: View, Content: View>: View {
    let title: String
    @ViewBuilder var controls: Controls
    @ViewBuilder var content: Content

    var body: some View {
        Panel {
            VStack(alignment: .leading, spacing: Spacing.sp3) {
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: Spacing.sp3) {
                        heading
                        Spacer(minLength: Spacing.sp2)
                        controls
                    }
                    VStack(alignment: .leading, spacing: Spacing.sp1) {
                        heading
                        controls
                    }
                }
                Divider().overlay(Palette.surfaceBorder)
                content
            }
        }
    }

    private var heading: some View {
        Text(title)
            .heading(.lg)
            .fixedSize(horizontal: false, vertical: true)
    }
}

extension ChartCard where Controls == EmptyView {
    init(title: String, @ViewBuilder content: () -> Content) {
        self.init(title: title, controls: { EmptyView() }, content: content)
    }
}

/// What a chart card shows when there is nothing to plot.
struct EmptyChart: View {
    let message: String

    var body: some View {
        Text(message)
            .font(.manrope(.base))
            .foregroundStyle(Palette.muted)
            .frame(maxWidth: .infinity, minHeight: 150, alignment: .center)
    }
}

/// Which of an x axis's labels to draw, and where, so that none overlaps its
/// neighbour or leaves the plot at any text size.
///
/// Swift Charts drops or cuts labels on its own, without knowing which matter.
enum AxisLabels {
    struct Label: Equatable {
        let text: String
        /// The tick's distance from the leading edge of the plot.
        let position: CGFloat
        let width: CGFloat
        /// The label starts at its tick, or ends there if it would not fit.
        let endsAtTick: Bool

        var frame: ClosedRange<CGFloat> {
            let start = endsAtTick ? position - width : position
            return start...(start + width)
        }
    }

    /// The labels in place, or nil if one leaves the plot or two are closer
    /// than a gap.
    static func fit(
        _ ticks: [(text: String, position: CGFloat)],
        in plotWidth: CGFloat,
        measure: (String) -> CGFloat
    ) -> [Label]? {
        // About a word space, which has to grow with the text.
        let gap = max(8, measure("0"))
        var labels: [Label] = []
        for tick in ticks {
            let width = measure(tick.text)
            let label = Label(
                text: tick.text, position: tick.position, width: width,
                endsAtTick: tick.position + width > plotWidth
            )
            guard label.frame.lowerBound >= 0, label.frame.upperBound <= plotWidth,
                  labels.last.map({ $0.frame.upperBound + gap <= label.frame.lowerBound }) ?? true
            else { return nil }
            labels.append(label)
        }
        return labels
    }

    /// The most labels an axis carries, however wide it is.
    static let limit = 7

    /// Labels at the smallest of `strides` through `values` at which they fit.
    ///
    /// A last label that must end at its tick can land on the one before it.
    /// The last is the one worth keeping, so the one before is dropped. If no
    /// stride fits, one label is drawn: the last value that has room.
    static func pick<Value>(
        _ values: [Value],
        strides: [Int],
        in plotWidth: CGFloat,
        measure: (String) -> CGFloat,
        position: (Value) -> CGFloat,
        texts: ([Value]) -> [String]
    ) -> [(value: Value, label: Label)] {
        guard plotWidth > 0 else { return [] }
        func fitted(_ values: [Value]) -> [(value: Value, label: Label)]? {
            let ticks = zip(texts(values), values).map { (text: $0, position: position($1)) }
            return fit(ticks, in: plotWidth, measure: measure)
                .map { labels in zip(values, labels).map { (value: $0, label: $1) } }
        }
        for step in strides {
            let kept = stride(from: 0, to: values.count, by: step).map { values[$0] }
            guard kept.count <= limit else { continue }
            if let labels = fitted(kept) { return labels }
            if kept.count > 2, let labels = fitted(kept.dropLast(2) + kept.suffix(1)) {
                return labels
            }
        }
        for value in values.reversed() {
            if let label = fitted([value]) { return label }
        }
        return []
    }

    /// Measures in the font tick labels are drawn in.
    static func measure(at size: DynamicTypeSize) -> (String) -> CGFloat {
        let font = Manrope.semibold.uiFont(.tick, at: size)
        return { ceil(($0 as NSString).size(withAttributes: [.font: font]).width) }
    }
}

/// An x axis of labels already fitted to the plot. See `AxisLabels`.
private struct FittedXAxis<Value: Plottable>: ViewModifier {
    let labels: (CGFloat, (String) -> CGFloat) -> [(value: Value, label: AxisLabels.Label)]
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    @State private var plotWidth: CGFloat = 0

    func body(content: Content) -> some View {
        let ticks = labels(plotWidth, AxisLabels.measure(at: dynamicTypeSize))
        content
            .chartXAxis {
                AxisMarks(values: ticks.map(\.value)) { value in
                    if ticks.indices.contains(value.index) {
                        let label = ticks[value.index].label
                        // Already fitted, so Charts must not drop or move any.
                        AxisValueLabel(
                            anchor: label.endsAtTick ? .topTrailing : .topLeading,
                            collisionResolution: .disabled,
                            horizontalSpacing: 0
                        ) {
                            Text(label.text)
                                .font(.manrope(.tick, .semibold))
                                .foregroundStyle(Palette.muted)
                                .fixedSize()
                        }
                    }
                }
            }
            .chartBackground { proxy in
                Color.clear
                    .onAppear { plotWidth = proxy.plotSize.width }
                    .onChange(of: proxy.plotSize.width) { _, width in plotWidth = width }
                    .accessibilityHidden(true)
            }
    }
}

extension View {
    /// Labels the x axis with what `labels` returns for the plot's width and a
    /// function that measures text. The chart must set its own x domain, since
    /// the labels are placed by it.
    func fittedXAxis<Value: Plottable>(
        _ labels: @escaping (CGFloat, (String) -> CGFloat)
            -> [(value: Value, label: AxisLabels.Label)]
    ) -> some View {
        modifier(FittedXAxis(labels: labels))
    }

    /// What VoiceOver reads in place of a chart's own marks, each span where
    /// its marks are drawn. Swift Charts names a span of marks in the device's
    /// zone, whatever calendar or environment it is given, which puts a
    /// date-only value a day out in the Americas.
    ///
    /// `label` names the chart and `domain` is its x domain. `audioGraph` is
    /// the same data for the audio graph, which goes with the marks.
    func spokenSpans(
        _ spans: [SpokenSpan], in domain: ClosedRange<Date>, label: String, identifier: String,
        audioGraph: DayAudioGraph
    ) -> some View {
        modifier(SpokenSpans(
            spans: spans, domain: domain, label: label, identifier: identifier,
            audioGraph: audioGraph
        ))
    }

    /// `fittedXAxis` for a linear scale of numbers from zero to `end`.
    func fittedXAxis(
        _ values: [Double], upTo end: Double, text: @escaping (Double) -> String
    ) -> some View {
        fittedXAxis { width, measure in
            AxisLabels.pick(
                values, strides: [1, 2, 3, 4], in: width, measure: measure,
                position: { width * CGFloat($0 / end) }, texts: { $0.map(text) }
            )
        }
    }
}

/// A stretch of a chart as VoiceOver reads it.
struct SpokenSpan: Equatable {
    /// From the start of the first day to the end of the last.
    let days: ClosedRange<Date>
    let label: String
    let value: String

    /// `values` in order, in at most `limit` runs of equal length. The last
    /// run may be shorter.
    static func runs<Value>(_ values: [Value], limit: Int) -> [ArraySlice<Value>] {
        let size = max(1, (values.count + limit - 1) / limit)
        return stride(from: 0, to: values.count, by: size).map {
            values[$0..<min($0 + size, values.count)]
        }
    }
}

/// See `spokenSpans`.
private struct SpokenSpans: ViewModifier {
    let spans: [SpokenSpan]
    let domain: ClosedRange<Date>
    let label: String
    let identifier: String
    let audioGraph: DayAudioGraph
    @State private var plot: CGRect = .zero

    func body(content: Content) -> some View {
        content
            .chartBackground { proxy in
                GeometryReader { geometry in
                    let frame = proxy.plotFrame.map { geometry[$0] } ?? .zero
                    Color.clear
                        .onAppear { plot = frame }
                        .onChange(of: frame) { _, frame in plot = frame }
                }
            }
            .accessibilityHidden(true)
            // Real views rather than `accessibilityChildren`, whose children did
            // not follow `plot` once the chart was laid out.
            .overlay(alignment: .topLeading) {
                ZStack(alignment: .topLeading) {
                    ForEach(Array(spans.enumerated()), id: \.offset) { _, span in
                        let start = position(span.days.lowerBound)
                        Color.clear
                            .frame(
                                width: max(0, position(span.days.upperBound) - start),
                                height: plot.height
                            )
                            .accessibilityElement()
                            .accessibilityLabel(span.label)
                            .accessibilityValue(span.value)
                            .offset(x: start, y: plot.minY)
                    }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                .allowsHitTesting(false)
                .accessibilityElement(children: .contain)
                .accessibilityLabel(label)
                .accessibilityIdentifier(identifier)
                .accessibilityChartDescriptor(audioGraph)
            }
    }

    private func position(_ date: Date) -> CGFloat {
        let length = domain.upperBound.timeIntervalSince(domain.lowerBound)
        guard length > 0 else { return plot.minX }
        return plot.minX
            + plot.width * CGFloat(date.timeIntervalSince(domain.lowerBound) / length)
    }
}

/// A chart of days as VoiceOver's audio graph plays it, naming days in UTC as
/// `DateTicks` does.
struct DayAudioGraph: AXChartDescriptorRepresentable {
    struct Series {
        let name: String
        let isContinuous: Bool
        let points: [(day: Date, value: Double)]
    }

    let title: String
    let unit: String
    let series: [Series]

    func makeChartDescriptor() -> AXChartDescriptor {
        let days = series.flatMap(\.points).map(\.day.timeIntervalSince1970)
        let values = series.flatMap(\.points).map(\.value)
        return AXChartDescriptor(
            title: title, summary: nil,
            xAxis: AXNumericDataAxisDescriptor(
                title: "Date", range: (days.min() ?? 0)...(days.max() ?? 0), gridlinePositions: []
            ) { DateTicks.spoken(Date(timeIntervalSince1970: $0)) },
            yAxis: AXNumericDataAxisDescriptor(
                title: unit, range: min(0, values.min() ?? 0)...max(0, values.max() ?? 0),
                gridlinePositions: []
            ) { DashboardData.number($0) },
            additionalAxes: [],
            series: series.map { series in
                AXDataSeriesDescriptor(
                    name: series.name, isContinuous: series.isContinuous,
                    dataPoints: series.points.map {
                        AXDataPoint(x: $0.day.timeIntervalSince1970, y: $0.value)
                    }
                )
            }
        )
    }

    /// The default does nothing, which would leave the last window's data.
    func updateChartDescriptor(_ descriptor: AXChartDescriptor) {
        let new = makeChartDescriptor()
        descriptor.title = new.title
        descriptor.xAxis = new.xAxis
        descriptor.yAxis = new.yAxis
        descriptor.series = new.series
    }
}

/// The labels of an axis of days, chosen as the desktop's `monthYearTicks` and
/// `dateAxisTicks` choose them: by how many days are drawn. A short stretch
/// names days. A longer one names the first of each month, with the year on
/// the first label and whenever it changes. No label is given twice, and there
/// are only as many as fit.
enum DateTicks {
    /// Load points and weeks are dated by day and parsed as midnight UTC, so
    /// they are counted and named in UTC: in the rider's zone they would be a
    /// day out. Weeks start on Monday, as the published ones do.
    static let calendar: Calendar = {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = .gmt
        calendar.firstWeekday = 2
        return calendar
    }()

    /// `SHORT_WINDOW_DAYS` in chart-theme.js.
    private static let shortSpanDays = 70

    /// The axis: every date drawn, the last one to the end of its bar.
    static func domain(of dates: [Date], barDays: Int = 1) -> ClosedRange<Date>? {
        guard let first = dates.min(), let last = dates.max(),
              let end = calendar.date(
                  byAdding: .day, value: barDays, to: calendar.startOfDay(for: last)
              )
        else { return nil }
        return calendar.startOfDay(for: first)...end
    }

    static func ticks(
        for dates: [Date],
        plotWidth: CGFloat,
        locale: Locale = .current,
        measure: (String) -> CGFloat
    ) -> [(value: Date, label: AxisLabels.Label)] {
        guard let domain = domain(of: dates) else { return [] }
        let start = domain.lowerBound
        let span = Int((domain.upperBound.timeIntervalSince(start) / 86_400).rounded()) - 1
        if span <= shortSpanDays {
            let days = (0...span).compactMap {
                calendar.date(byAdding: .day, value: $0, to: start)
            }
            return pick(
                days, strides: [1, 2, 7, 14, 28], in: domain, plotWidth: plotWidth,
                measure: measure
            ) { $0.map(style(locale).day().format) }
        }

        return pick(
            months(in: domain), strides: [1, 2, 3, 4, 6], in: domain, plotWidth: plotWidth,
            measure: measure
        ) { months in
            var labelledYear: Int?
            return months.map { month in
                let year = calendar.component(.year, from: month)
                // Over a year apart, a month's name alone could come twice.
                let isYearKnown = year == labelledYear && span <= 366
                labelledYear = year
                return (isYearKnown ? style(locale) : style(locale).year()).format(month)
            }
        }
    }

    /// The first days of bars a week wide, named by day.
    static func weekTicks(
        for weeks: [Date],
        plotWidth: CGFloat,
        locale: Locale = .current,
        measure: (String) -> CGFloat
    ) -> [(value: Date, label: AxisLabels.Label)] {
        guard let domain = domain(of: weeks, barDays: 7) else { return [] }
        return pick(
            weeks.sorted(), strides: [1, 2, 4, 8, 13, 26], in: domain, plotWidth: plotWidth,
            measure: measure
        ) { $0.map(style(locale).day().format) }
    }

    /// A day in full, for VoiceOver.
    static func spoken(_ day: Date, locale: Locale = .current) -> String {
        style(locale).day().year().format(day)
    }

    private static func style(_ locale: Locale) -> Date.FormatStyle {
        Date.FormatStyle(locale: locale, calendar: calendar, timeZone: .gmt)
            .month(.abbreviated)
    }

    private static func pick(
        _ dates: [Date], strides: [Int], in domain: ClosedRange<Date>, plotWidth: CGFloat,
        measure: (String) -> CGFloat, texts: ([Date]) -> [String]
    ) -> [(value: Date, label: AxisLabels.Label)] {
        let length = domain.upperBound.timeIntervalSince(domain.lowerBound)
        return AxisLabels.pick(
            dates, strides: strides, in: plotWidth, measure: measure,
            position: {
                plotWidth * CGFloat($0.timeIntervalSince(domain.lowerBound) / length)
            },
            texts: texts
        )
    }

    /// The first of each month in the domain.
    private static func months(in domain: ClosedRange<Date>) -> [Date] {
        var months: [Date] = []
        var month = calendar.dateInterval(of: .month, for: domain.lowerBound)?.start
        while let start = month, start < domain.upperBound {
            if start >= domain.lowerBound { months.append(start) }
            month = calendar.date(byAdding: .month, value: 1, to: start)
        }
        return months
    }
}
