import Charts
import SwiftUI

struct ActivitiesScreen: View {
    /// The one session, owned by `SessionGate` and injected by `AppGate`.
    @Environment(\.readSession) private var session
    @Environment(SessionGate.self) private var gate
    @Environment(\.horizontalSizeClass) private var horizontalSizeClass
    @State private var model = ActivitiesModel()
    /// The pushed ride, where the list and the detail do not share the screen.
    @State private var path: [String] = []

    var body: some View {
        Group {
            if usesTwoPaneLayout {
                HStack(spacing: 0) {
                    activityList(selectionEnabled: true)
                        .frame(minWidth: 330, idealWidth: 390, maxWidth: 440)
                    detailPane
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .id(model.selectedID)
                }
            } else {
                NavigationStack(path: $path) {
                    activityList(selectionEnabled: false)
                        .navigationDestination(for: String.self) { id in
                            if let ride = rides.first(where: { $0.id == id }),
                               let session {
                                ActivityDetailScreen(ride: ride, session: session)
                            }
                        }
                }
            }
        }
        .background(Palette.bg)
        // The stack is gone while both panes show. Narrowing the window again
        // starts at the list, not at whatever was open before.
        .onChange(of: usesTwoPaneLayout) { _, isTwoPane in if isTwoPane { path = [] } }
        .task(id: gate.backend) { await model.refresh(session: gate.activeSession) }
        .onChange(of: rides.map(\.id)) { _, ids in
            if model.selectedID == nil || !ids.contains(model.selectedID ?? "") {
                model.selectedID = ids.first
            }
        }
    }

    private var usesTwoPaneLayout: Bool {
        horizontalSizeClass == .regular && UIDevice.current.userInterfaceIdiom == .pad
    }

    private var rides: [RideSummary] { model.rides }

    @ViewBuilder private var detailPane: some View {
        if let selectedID = model.selectedID,
           let ride = rides.first(where: { $0.id == selectedID }),
           let session {
            ActivityDetailScreen(ride: ride, session: session)
        } else {
            StatusPanel(
                symbol: "bicycle",
                title: "Select an activity",
                message: "Ride details and recorded streams appear here."
            )
            .padding(Spacing.sp4)
        }
    }

    private func activityList(selectionEnabled: Bool) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            header
            List {
                Group {
                    switch model.availability {
                    case .unpaired:
                        StatusPanel(
                            symbol: "link.badge.plus",
                            title: "Pair your desktop",
                            message: "Pair this device to see your rides."
                        )
                    case .removed:
                        StatusPanel(
                            symbol: "lock.slash",
                            title: "Device removed",
                            message: "Pair this device again from the desktop to continue."
                        )
                    case .available:
                        if let message = model.errorMessage, rides.isEmpty {
                            StatusPanel(
                                symbol: "wifi.exclamationmark",
                                title: "Activities unavailable",
                                message: message,
                                level: .alert
                            )
                        } else if rides.isEmpty, !model.isLoading {
                            StatusPanel(
                                symbol: "bicycle",
                                title: "No activities",
                                message: "Recorded rides appear after the desktop syncs."
                            )
                        } else {
                            ForEach(rides) { ride in
                                row(ride, selectionEnabled: selectionEnabled)
                            }
                        }
                    }
                }
                .listRowSeparator(.hidden)
                .listRowInsets(EdgeInsets(
                    top: Spacing.sp1, leading: Spacing.sp4,
                    bottom: Spacing.sp1, trailing: Spacing.sp4
                ))
                .listRowBackground(Color.clear)
            }
            .listStyle(.plain)
            .scrollContentBackground(.hidden)
            .overlay {
                if model.isLoading, model.snapshot == nil { ProgressView().tint(Palette.accent) }
            }
            .refreshable { await model.refresh(session: session, userInitiated: true) }
        }
        .background(Palette.bg)
    }

    @ViewBuilder
    private func row(_ ride: RideSummary, selectionEnabled: Bool) -> some View {
        if selectionEnabled {
            let isSelected = model.selectedID == ride.id
            Button { model.selectedID = ride.id } label: {
                ActivityRow(ride: ride, isSelected: isSelected)
            }
            .buttonStyle(.plain)
            .accessibilityAddTraits(isSelected ? .isSelected : [])
        } else {
            // A button and not a `NavigationLink`: a list draws a link's
            // disclosure mark outside the row's content, and here the card
            // carries its own. Assigning, so a double tap pushes one ride.
            Button { path = [ride.id] } label: {
                ActivityRow(ride: ride, showsChevron: true)
            }
            .buttonStyle(.plain)
        }
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack {
                Text("Activities").heading(.xl, .extrabold)
                Spacer()
                if model.snapshot?.source == .cache {
                    Label("Offline", systemImage: "icloud.slash")
                        .font(.manrope(.xs, .semibold)).foregroundStyle(Palette.muted)
                }
            }
            Text(model.snapshot.map { "Newest first · updated \(RideFormatting.relative($0.asOf))" }
                ?? "Every recorded ride")
                .font(.manrope(.base)).foregroundStyle(Palette.muted)
            if model.wake.isShowing { WakingLabel() }
            if let errorMessage = model.errorMessage, !rides.isEmpty {
                Text(errorMessage).font(.manrope(.sm)).foregroundStyle(Palette.alert).lineLimit(1)
            }
        }
        .padding(Spacing.sp4)
    }
}

private struct ActivityRow: View {
    let ride: RideSummary
    var isSelected = false
    var showsChevron = false
    @ScaledMetric(relativeTo: .subheadline) private var metricWidth: CGFloat = 66

    var body: some View {
        HStack(spacing: Spacing.sp3) {
            VStack(alignment: .leading, spacing: Spacing.sp2) {
                HStack(alignment: .firstTextBaseline) {
                    Text(RideFormatting.date(ride.summary.startTime))
                        .font(.manrope(.md, .bold)).foregroundStyle(Palette.textBright)
                    Spacer()
                    Text(RideFormatting.duration(ride.summary.durationS))
                        .font(.manrope(.base, .semibold)).foregroundStyle(Palette.muted)
                }
                LazyVGrid(
                    columns: [GridItem(.adaptive(minimum: metricWidth), alignment: .leading)],
                    alignment: .leading, spacing: Spacing.sp2
                ) {
                    RideMetric("Dist", RideFormatting.distance(ride.summary.distanceM))
                    RideMetric("Avg", RideFormatting.watts(ride.summary.avgPower))
                    RideMetric("NP", RideFormatting.watts(ride.summary.np))
                    RideMetric("IF", RideFormatting.decimal(ride.summary.intensityFactor, 2))
                    RideMetric("TSS", RideFormatting.decimal(ride.summary.tss, 0))
                    RideMetric("RPE", RideFormatting.decimal(ride.summary.rpe, 0))
                }
            }
            if showsChevron {
                Image(systemName: "chevron.right")
                    .font(.manrope(.sm, .bold))
                    .foregroundStyle(Palette.muted)
                    .accessibilityHidden(true)
            }
        }
        .padding(.horizontal, Spacing.sp4)
        .padding(.vertical, Spacing.sp3)
        .background(
            isSelected ? Palette.surface3 : Palette.panel,
            in: .rect(cornerRadius: Radius.lg)
        )
        .contentShape(.rect(cornerRadius: Radius.lg))
        .accessibilityElement(children: .combine)
    }
}

private struct RideMetric: View {
    let label: String
    let value: String

    init(_ label: String, _ value: String) { self.label = label; self.value = value }

    var body: some View {
        VStack(alignment: .leading, spacing: 1) {
            Text(label).fieldLabel()
            Text(value).font(.manrope(.base, .semibold)).foregroundStyle(Palette.text)
        }
    }
}

private struct ActivityDetailScreen: View {
    let ride: RideSummary
    let session: any ReadSession
    @State private var detail: ActivityDetail?
    @State private var streams: ActivityStreams?
    @State private var detailError: String?
    @State private var streamsError: String?
    @State private var isLoading = true
    @State private var wake = CloudWakeNotice()

    var body: some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: Spacing.sp4) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(RideFormatting.date(ride.summary.startTime))
                        .heading(.xl, .extrabold)
                    Text("Activity detail").font(.manrope(.base)).foregroundStyle(Palette.muted)
                    if wake.isShowing { WakingLabel() }
                }
                summary
                if let detail { ZoneSection(zones: detail.zones) }
                if let streams, !StreamSeries.all(in: streams).isEmpty {
                    StreamCharts(streams: streams, durationSeconds: ride.summary.durationS)
                } else if isLoading {
                    StreamStatusPanel(message: "Loading recorded streams…", showsProgress: true)
                } else if let streamsError {
                    StreamStatusPanel(message: streamsError)
                } else if streams != nil {
                    StreamStatusPanel(message: "No recorded streams for this activity.")
                }
                if let detailError {
                    Text(detailError).font(.manrope(.sm)).foregroundStyle(Palette.alert)
                }
            }
            .padding(Spacing.sp4).frame(maxWidth: .infinity, alignment: .leading)
        }
        .background(Palette.bg)
        .navigationTitle("Ride").navigationBarTitleDisplayMode(.inline)
        .task(id: ride.activityID) { await load() }
    }

    private var summary: some View {
        ViewThatFits(in: .horizontal) {
            summaryTiles.frame(minWidth: 262, idealWidth: 262, maxWidth: .infinity)
            // Beside the list on a portrait iPad there is only room for one
            // column of tiles, which would push the graphs far off screen.
            compactSummary
        }
    }

    private var compactSummary: some View {
        Panel {
            LazyVGrid(
                columns: [GridItem(.adaptive(minimum: 70), alignment: .leading)],
                alignment: .leading, spacing: Spacing.sp3
            ) {
                RideMetric("Duration", RideFormatting.duration(ride.summary.durationS))
                RideMetric("Distance", RideFormatting.distance(ride.summary.distanceM))
                RideMetric("Power", RideFormatting.watts(ride.summary.avgPower))
                RideMetric("NP", RideFormatting.watts(ride.summary.np))
                RideMetric("IF", RideFormatting.decimal(ride.summary.intensityFactor, 2))
                RideMetric("TSS", RideFormatting.decimal(ride.summary.tss, 0))
                RideMetric("RPE", RideFormatting.decimal(ride.summary.rpe, 0))
                if let avgHr = ride.summary.avgHr {
                    RideMetric("Avg HR", "\(Int(avgHr.rounded())) bpm")
                }
            }
        }
    }

    private var summaryTiles: some View {
        TileGrid(minimum: 124) {
            StatTile(title: "Duration", value: RideFormatting.duration(ride.summary.durationS))
            StatTile(title: "Distance", value: RideFormatting.distance(ride.summary.distanceM))
            StatTile(title: "Avg Power", value: RideFormatting.watts(ride.summary.avgPower))
            StatTile(title: "NP", value: RideFormatting.watts(ride.summary.np))
            StatTile(title: "IF", value: RideFormatting.decimal(ride.summary.intensityFactor, 2))
            StatTile(title: "TSS", value: RideFormatting.decimal(ride.summary.tss, 0))
            StatTile(title: "RPE", value: RideFormatting.decimal(ride.summary.rpe, 0))
            if let avgHr = ride.summary.avgHr {
                StatTile(title: "Avg HR", value: "\(Int(avgHr.rounded())) bpm")
            }
        }
    }

    @MainActor private func load() async {
        detail = nil
        streams = nil
        isLoading = true
        detailError = nil
        streamsError = nil
        async let detailResult = wake.during(session) {
            try await session.activityDetail(ride.activityID)
        }
        async let streamResult = wake.during(session) {
            try await session.activityStreams(ride.activityID)
        }
        do { detail = try await detailResult } catch {
            detailError = String(describing: error)
        }
        do {
            streams = try await streamResult
            if let streams, StreamSeries.all(in: streams).isEmpty {
                streamsError = "No recorded streams for this activity."
            }
        } catch let failure as CloudSession.Failure {
            if case let .server(.http(status, _, _, _)) = failure, status == 404 {
                streamsError = "No recorded streams for this activity."
            } else { streamsError = String(describing: failure) }
        } catch { streamsError = String(describing: error) }
        isLoading = false
    }
}

/// What stands in for the ride chart while there is none.
struct StreamStatusPanel: View {
    let message: String
    var showsProgress = false

    var body: some View {
        StatusPanel(
            symbol: "waveform.path.ecg", title: message, showsProgress: showsProgress
        )
    }
}

struct StreamCharts: View {
    let streams: ActivityStreams
    var durationSeconds: Double?
    @State private var hidden: Set<String> = []
    @State private var expanded = false
    // Not private, so a test can select a sample and count the chart's builds.
    @State var selection = StreamSelectionState()
    @State var cache = StreamChartCache()

    var body: some View {
        Panel { chartContent(expanded: false) }
            .fullScreenCover(isPresented: $expanded, onDismiss: { selection.minutes = nil }) {
                chartContent(expanded: true)
                    .padding(Spacing.sp4)
                    .background(Palette.bg)
            }
            .onChange(of: streams) { _, _ in selection.minutes = nil }
            .onChange(of: durationSeconds) { _, _ in selection.minutes = nil }
    }

    private func chartContent(expanded: Bool) -> some View {
        let data = cache.data(for: streams, durationSeconds: durationSeconds)
        let series = data.series
        let visible = series.filter { !hidden.contains($0.id) }
        let powerAxis = visible.contains { $0.id == "power" } ? data.powerAxis : nil
        let sharedAxis = visible.contains { $0.id == "heart-rate" || $0.id == "cadence" }
            ? data.sharedAxis : nil
        return VStack(alignment: .leading, spacing: Spacing.sp2) {
            HStack {
                Text("Ride graphs").heading(.lg)
                Spacer()
                Button {
                    if expanded { selection.minutes = nil; self.expanded = false }
                    else { self.expanded = true }
                } label: {
                    Image(systemName: expanded ? "xmark" : "arrow.up.left.and.arrow.down.right")
                        .font(.manrope(.base, .bold))
                        .foregroundStyle(Palette.text)
                        .frame(width: 34, height: 34)
                        .background(Palette.surface3, in: .circle)
                        .frame(width: Spacing.touchTarget, height: Spacing.touchTarget)
                        .contentShape(.rect)
                }
                .buttonStyle(.plain)
                .accessibilityLabel(expanded ? "Close ride graph" : "Expand ride graph")
            }
            Divider().overlay(Palette.surfaceBorder)
            legend(series)
            HStack {
                AxisTitle(powerAxis?.title ?? "", color: Palette.sPower)
                Spacer()
                AxisTitle(sharedAxis?.title ?? "")
            }
            Chart {
                ForEach(visible) { s in
                    ForEach(s.points) { p in
                        if s.isBackground {
                            AreaMark(x: .value("Minutes", p.minutes),
                                     y: .value(s.title, p.scaled),
                                     series: .value("Series", s.id),
                                     stacking: .unstacked)
                                .foregroundStyle(s.color.opacity(CombinedChartSeries.altitudeFillOpacity))
                                .interpolationMethod(.linear)
                            LineMark(x: .value("Minutes", p.minutes),
                                     y: .value(s.title, p.scaled),
                                     series: .value("Series", s.id))
                                .foregroundStyle(s.color.opacity(CombinedChartSeries.altitudeLineOpacity))
                                .lineStyle(ChartLine.grid)
                                .interpolationMethod(.linear)
                        } else {
                            if s.id == "power" {
                                AreaMark(x: .value("Minutes", p.minutes),
                                         y: .value(s.title, p.scaled),
                                         series: .value("Series", "power-fill"),
                                         stacking: .unstacked)
                                    .foregroundStyle(s.color.chartFill(0.14))
                                    .interpolationMethod(.linear)
                                    .accessibilityHidden(true)
                            }
                            LineMark(x: .value("Minutes", p.minutes),
                                     y: .value(s.title, p.scaled),
                                     series: .value("Series", s.id))
                                .foregroundStyle(s.color)
                                .lineStyle(s.id == "power" ? ChartLine.primaryTrace : ChartLine.trace)
                                .interpolationMethod(.linear)
                        }
                    }
                }
            }
            .chartForegroundStyleScale(domain: series.map(\.id), range: series.map(\.color))
            .chartLegend(.hidden)
            .chartYScale(domain: 0...1)
            .chartXScale(domain: 0...data.xEnd)
            .chartYAxis {
                if let powerAxis {
                    AxisMarks(position: .leading, values: powerAxis.scaledTicks) { value in
                        AxisGridLine(stroke: ChartLine.grid).foregroundStyle(Palette.chartGrid)
                        AxisValueLabel {
                            if let p = value.as(Double.self) {
                                Text(Self.tickLabel(powerAxis.value(atScaled: p)))
                            }
                        }
                        .font(.manrope(.tick, .semibold)).foregroundStyle(Palette.sPower)
                    }
                }
                if let sharedAxis {
                    AxisMarks(position: .trailing, values: sharedAxis.scaledTicks) { value in
                        if powerAxis == nil {
                            AxisGridLine(stroke: ChartLine.grid).foregroundStyle(Palette.chartGrid)
                        }
                        AxisValueLabel {
                            if let p = value.as(Double.self) {
                                Text(Self.tickLabel(sharedAxis.value(atScaled: p)))
                            }
                        }
                        .font(.manrope(.tick, .semibold)).foregroundStyle(Palette.muted)
                    }
                }
            }
            .fittedXAxis(data.xTicks, upTo: data.xEnd, text: Self.tickLabel)
            .chartBackground { proxy in
                StreamSelectionRule(data: data, hidden: hidden, selection: selection, proxy: proxy)
            }
            .chartOverlay { proxy in
                GeometryReader { geometry in
                    if let anchor = proxy.plotFrame {
                        let frame = geometry[anchor]
                        ZStack(alignment: .topLeading) {
                            if expanded {
                                Rectangle().fill(.clear).contentShape(Rectangle())
                                    .gesture(DragGesture(minimumDistance: 0).onChanged { value in
                                        select(at: value.location, frame: frame, proxy: proxy, xs: data.xs, dragging: true)
                                    })
                            } else {
                                // Taps only: vertical drags belong to the surrounding ScrollView.
                                Rectangle().fill(.clear).contentShape(Rectangle())
                                    .gesture(SpatialTapGesture().onEnded { value in
                                        select(at: value.location, frame: frame, proxy: proxy, xs: data.xs)
                                    })
                            }
                            StreamSelectionReadout(
                                data: data, hidden: hidden, selection: selection, frame: frame
                            )
                        }
                    }
                }
            }
            .frame(height: expanded ? nil : 220)
            .frame(maxHeight: expanded ? .infinity : nil)
            .accessibilityLabel("Ride graphs chart")
            .modifier(StreamSelectionValue(data: data, hidden: hidden, selection: selection))
            Text("Time (min). Altitude is a faint background without an axis.")
                .font(.manrope(.xs)).foregroundStyle(Palette.muted)
        }
        .contentShape(Rectangle())
        .onTapGesture { selection.minutes = nil }
    }

    private func select(
        at point: CGPoint, frame: CGRect, proxy: ChartProxy, xs: [Double], dragging: Bool = false
    ) {
        guard let plotX = StreamSelection.plotX(at: point, frame: frame, dragging: dragging),
              let x: Double = proxy.value(atX: plotX),
              let index = StreamSelection.nearestIndex(xs: xs, at: x) else {
            selection.minutes = nil
            return
        }
        selection.minutes = xs[index]
    }

    private static func range(_ s: CombinedChartSeries) -> String {
        let values = s.points.map(\.value)
        guard let lo = values.min(), let hi = values.max() else { return "" }
        let low = s.isBackground ? lo : 0
        return "\(Int(low.rounded()))-\(Int(hi.rounded()))"
    }

    static func tickLabel(_ value: Double) -> String {
        let rounded = (value * 10).rounded() / 10
        return rounded == rounded.rounded() ? String(Int(rounded)) : String(format: "%.1f", rounded)
    }

    private func legend(_ series: [CombinedChartSeries]) -> some View {
        // Each chip is a 44pt target already, so lines need no gap of their own.
        WrappingRow(spacing: 6, lineSpacing: 0) {
            ForEach(series) { s in
                let off = hidden.contains(s.id)
                Button {
                    selection.minutes = nil
                    if off { hidden.remove(s.id) } else { hidden.insert(s.id) }
                } label: {
                    LegendChip(title: s.title, color: s.color, value: Self.range(s))
                        .opacity(off ? 0.45 : 1)
                        .frame(minHeight: Spacing.touchTarget)
                        .contentShape(.rect)
                }
                .buttonStyle(.plain)
                .accessibilityAddTraits(off ? [] : .isSelected)
                .accessibilityHint(off ? "Shows this series" : "Hides this series")
            }
        }
    }
}

// The parts of the ride chart that follow the selection. Each reads it in its
// own body, so a new sample redraws these and not the plot.

/// The dashed line through the selected sample, behind the series.
struct StreamSelectionRule: View {
    let data: StreamChartData
    let hidden: Set<String>
    let selection: StreamSelectionState
    let proxy: ChartProxy

    var body: some View {
        GeometryReader { geometry in
            if let readout = data.readout(at: selection.minutes, hidden: hidden),
               let anchor = proxy.plotFrame,
               let x = proxy.position(forX: readout.minutes) {
                let frame = geometry[anchor]
                Path { path in
                    // Upwards, so the dashes start at the bottom as a RuleMark's do.
                    path.move(to: CGPoint(x: frame.minX + x, y: frame.maxY))
                    path.addLine(to: CGPoint(x: frame.minX + x, y: frame.minY))
                }
                .stroke(Palette.textBright, style: ChartLine.selection)
            }
        }
        .allowsHitTesting(false)
        .accessibilityHidden(true)
    }
}

/// The selected sample's time and values, over the top of the plot.
struct StreamSelectionReadout: View {
    let data: StreamChartData
    let hidden: Set<String>
    let selection: StreamSelectionState
    let frame: CGRect

    var body: some View {
        if let readout = data.readout(at: selection.minutes, hidden: hidden) {
            Text(readout.text)
                .font(.manrope(.sm, .bold))
                .foregroundStyle(Palette.textBright)
                .chartReadout()
                .padding(Spacing.sp1)
                .frame(width: max(0, frame.width), alignment: .leading)
                .offset(x: frame.minX, y: frame.minY)
                .allowsHitTesting(false)
        }
    }
}

/// Speaks the selected sample as the chart's value.
private struct StreamSelectionValue: ViewModifier {
    let data: StreamChartData
    let hidden: Set<String>
    let selection: StreamSelectionState

    func body(content: Content) -> some View {
        content.accessibilityValue(
            data.readout(at: selection.minutes, hidden: hidden)?.text ?? "No sample selected"
        )
    }
}

private struct ZoneSection: View {
    let zones: JSONValue?

    var body: some View {
        let groups = ZoneGroup.extract(from: zones)
        if !groups.isEmpty {
            Panel {
                VStack(alignment: .leading, spacing: Spacing.sp3) {
                    Text("Time in zones").heading(.lg)
                    ViewThatFits(in: .horizontal) {
                        HStack(alignment: .top, spacing: Spacing.sp3) {
                            tables(groups).frame(minWidth: 270)
                        }
                        VStack(spacing: Spacing.sp3) { tables(groups) }
                    }
                }
            }
        }
    }

    private func tables(_ groups: [ZoneGroup]) -> some View {
        ForEach(groups) { ZoneTable(group: $0) }
    }
}

private struct ZoneTable: View {
    let group: ZoneGroup

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.sp2) {
            Text(group.title).heading(.md)
            Grid(alignment: .leading, horizontalSpacing: Spacing.sp3, verticalSpacing: 6) {
                ForEach(group.rows) { row in
                    GridRow {
                        Text(row.label)
                            .font(.manrope(.sm, .semibold)).foregroundStyle(Palette.text)
                        bar(ZoneStyle.barFraction(percent: row.percent))
                        Text(row.durationText)
                            .font(.manrope(.sm, .semibold)).foregroundStyle(Palette.textBright)
                            .gridColumnAlignment(.trailing)
                        Text("\(Int(row.percent.rounded()))%")
                            .font(.manrope(.sm, .medium)).foregroundStyle(Palette.muted)
                            .gridColumnAlignment(.trailing)
                    }
                    .accessibilityElement(children: .combine)
                }
            }
        }
        .padding(Spacing.sp3)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Palette.surfaceInset, in: .rect(cornerRadius: Radius.lg))
    }

    /// Fills from the left; the whole track is 100%.
    private func bar(_ fraction: Double) -> some View {
        GeometryReader { geo in
            ZStack(alignment: .leading) {
                Capsule().fill(Palette.surface2)
                Capsule().fill(Palette.s3).frame(width: geo.size.width * fraction)
            }
        }
        .frame(minWidth: 24, minHeight: 9, maxHeight: 9)
        .accessibilityHidden(true)
    }
}
