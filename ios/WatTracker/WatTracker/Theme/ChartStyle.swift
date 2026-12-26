import Charts
import SwiftUI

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
