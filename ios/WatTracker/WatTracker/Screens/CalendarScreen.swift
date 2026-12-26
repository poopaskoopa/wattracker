import Foundation
import Charts
import Observation
import SwiftUI

/// The month view of planned work, completed rides and training context.
///
/// Calendar data is deliberately read through the shared session. That keeps
/// the screen on the same credential and cache as Dashboard and means a
/// cached calendar is useful while the phone is offline.
struct CalendarScreen: View {
    @Environment(SessionGate.self) private var gate
    @State private var model = CalendarModel()
    @State private var selectedDay: CalendarDayEntry?

    var body: some View {
        ScreenScaffold(
            title: "Calendar",
            subtitle: "Planned and completed, by day"
        ) {
            content
        }
        .task(id: gate.backend) { await model.start(session: gate.activeSession) }
        .refreshable {
            await model.start(session: gate.activeSession, userInitiated: true)
        }
        .sheet(item: $selectedDay) { day in
            CalendarDayDetail(day: day)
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
                    symbol: "calendar",
                    title: "Syncing calendar…",
                    showsProgress: true
                )
            }
        case .unpaired:
            StatusPanel(
                symbol: "link.badge.plus",
                title: "Pair your desktop",
                message: "Pair this device to see your training calendar."
            )
        case .removed:
            StatusPanel(
                symbol: "lock.slash",
                title: "Device removed",
                message: "Pair this device again from the desktop to continue."
            )
        case .noData:
            StatusPanel(
                symbol: "calendar.badge.exclamationmark",
                title: "No calendar data yet",
                message: "Your paired desktop has not published calendar data yet."
            )
        case let .error(message):
            StatusPanel(
                symbol: "exclamationmark.triangle",
                title: "Calendar unavailable",
                message: message,
                level: .alert
            )
        case let .ready(calendar):
            CalendarContent(
                model: model,
                calendar: calendar,
                selectDay: { selectedDay = $0 }
            )
        }
    }
}

@MainActor
@Observable
final class CalendarModel {
    enum State {
        case starting
        case unpaired
        case removed
        case noData
        case error(String)
        case ready(CalendarData)
    }

    private(set) var state: State = .starting
    var month = CalendarMonth.current()
    let wake = CloudWakeNotice()

    var isReady: Bool {
        if case .ready = state { return true }
        return false
    }

    private var requestGeneration = 0

    func start(session: (any ReadSession)?, userInitiated: Bool = false) async {
        let generation = beginRequest()
        state = .starting
        currentFTP = nil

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

        guard generation == requestGeneration else { return }

        // Applying the cache before awaiting the network gives the calendar
        // an immediate first paint while retaining offline use.
        let cachedActivities = session.cached(.activities)
        let cachedDashboard = session.cached(.dashboard)
        if let cached = session.cached(.calendar, month: month) {
            apply(
                cached,
                activities: cachedActivities,
                ftp: CalendarData.currentFTP(from: cachedDashboard),
                session: session
            )
        }

        if userInitiated { await session.retryNowIfWaking() }
        do {
            let calendar = try await wake.during(session) {
                try await session.load(.calendar, month: month)
            }
            // Linked rides are intentionally omitted from calendar_day
            // objects to avoid publishing the same activity twice. The
            // activities collection supplies those summaries when it is
            // available; a calendar-only response still renders completed
            // workout status and remains useful offline.
            var activities = cachedActivities
            do {
                activities = try await session.load(.activities)
            } catch let failure as CloudSession.Failure {
                switch failure {
                case .notPaired, .deviceRemoved:
                    // Preserve the session's terminal lifecycle state. A
                    // calendar response arriving just before revocation must
                    // never keep this screen presenting stale rider data.
                    throw failure
                default:
                    activities = cachedActivities
                }
            } catch {
                // A missing activities collection should not hide a usable
                // calendar snapshot.
            }
            var dashboard = cachedDashboard
            do {
                dashboard = try await session.load(.dashboard)
            } catch let failure as CloudSession.Failure {
                switch failure {
                case .notPaired, .deviceRemoved:
                    throw failure
                default:
                    break
                }
            } catch {
                // A dashboard outage must not hide a usable calendar.
            }
            guard generation == requestGeneration else { return }
            apply(
                calendar,
                activities: activities ?? cachedActivities,
                ftp: CalendarData.currentFTP(from: dashboard),
                session: session
            )
        } catch let failure as CloudSession.Failure {
            guard generation == requestGeneration else { return }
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
            guard generation == requestGeneration else { return }
            if case .ready = state { return }
            state = .error(error.localizedDescription)
        }
    }

    func moveMonth(by offset: Int, session: (any ReadSession)?) async {
        let selectedMonth = month.adding(months: offset)
        month = selectedMonth
        let generation = beginRequest()
        guard let session else {
            state = .unpaired
            return
        }
        do {
            let calendar = try await wake.during(session) {
                try await session.load(.calendar, month: selectedMonth)
            }
            guard generation == requestGeneration, selectedMonth == month else { return }
            var activities = session.cached(.activities)
            do {
                activities = try await session.load(.activities)
            } catch let failure as CloudSession.Failure {
                switch failure {
                case .notPaired, .deviceRemoved: throw failure
                default: break
                }
            } catch {
                // Calendar data remains useful when the activity list is offline.
            }
            guard generation == requestGeneration, selectedMonth == month else { return }
            apply(calendar, activities: activities, ftp: currentFTP, session: session)
        } catch let failure as CloudSession.Failure {
            guard generation == requestGeneration, selectedMonth == month else { return }
            switch failure {
            case .notPaired: state = .unpaired
            case .deviceRemoved: state = .removed
            default:
                if case .ready = state { return }
                state = .error(failure.description)
            }
        } catch {
            guard generation == requestGeneration, selectedMonth == month else { return }
            if case .ready = state { return }
            state = .error(error.localizedDescription)
        }
    }

    private func beginRequest() -> Int {
        requestGeneration += 1
        return requestGeneration
    }

    private var currentFTP: Double?

    private func apply(
        _ snapshot: CloudSnapshot,
        activities: CloudSnapshot? = nil,
        ftp: Double? = nil,
        session: any ReadSession
    ) {
        currentFTP = ftp
        // The grid's leading and trailing cells are the adjacent months' real
        // dates; whatever the cache already holds for them is shown too.
        let gridSnapshot = CalendarData.gridSnapshot(
            snapshot,
            month: month,
            adjacent: [
                session.cached(.calendar, month: month.adding(months: -1)),
                session.cached(.calendar, month: month.adding(months: 1)),
            ]
        )
        let calendar = CalendarData(
            snapshot: gridSnapshot,
            activitySnapshot: activities,
            ftp: currentFTP
        )
        // Whether the month has data is still decided by the month alone.
        let hasContent = CalendarData(snapshot: snapshot).hasContent
        state = hasContent ? .ready(calendar) : .noData
    }
}

private struct CalendarContent: View {
    @Bindable var model: CalendarModel
    let calendar: CalendarData
    let selectDay: (CalendarDayEntry) -> Void
    @Environment(SessionGate.self) private var gate

    private let weekdays = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.sp4) {
            if calendar.source == .cache {
                CacheBanner(asOf: calendar.asOf, subject: "calendar")
            }

            HStack(spacing: Spacing.sp2) {
                Button {
                    Task { await model.moveMonth(by: -1, session: gate.activeSession) }
                } label: {
                    Image(systemName: "arrow.left")
                }
                .buttonStyle(.pill)
                .accessibilityLabel("Previous month")

                Text(model.month.title)
                    .heading(.lg)
                    .frame(maxWidth: .infinity)

                Button {
                    Task { await model.moveMonth(by: 1, session: gate.activeSession) }
                } label: {
                    Image(systemName: "arrow.right")
                }
                .buttonStyle(.pill)
                .accessibilityLabel("Next month")
            }

            monthGrid

            Text("Tap a day for planned workouts and completed rides.")
                .font(.manrope(.sm))
                .foregroundStyle(Palette.muted)
        }
    }

    /// A table, like the desktop's: a `Grid` rather than a `LazyVGrid`, so
    /// every cell of a week is as tall as the week's fullest day.
    private var monthGrid: some View {
        let days = model.month.gridDates()
        let weekStarts = Array(stride(from: 0, to: days.count, by: 7))
        return Grid(horizontalSpacing: 0, verticalSpacing: 0) {
            GridRow {
                ForEach(weekdays, id: \.self) { weekday in
                    Text(weekday)
                        .fieldLabel()
                        .lineLimit(1)
                        .minimumScaleFactor(0.7)
                        .frame(maxWidth: .infinity)
                        .padding(.bottom, Spacing.sp2)
                        .accessibilityHidden(true)
                }
            }

            // Every cell is keyed by its ISO date, so its identity is unique.
            // Separate blank and day ForEaches keyed by Int collided (blank 1
            // vs day 1) and SwiftUI reused or dropped cells, shifting the
            // month's weekdays.
            ForEach(weekStarts, id: \.self) { start in
                GridRow {
                    ForEach(days[start..<min(start + 7, days.count)], id: \.isoDate) { gridDay in
                        let entry = calendar.entry(for: gridDay.isoDate)
                            ?? CalendarDayEntry(
                                dateISO: gridDay.isoDate,
                                ooto: false,
                                phase: nil,
                                race: nil,
                                workouts: [],
                                activities: [],
                                currentFTP: calendar.currentFTP
                            )
                        CalendarDayCell(
                            day: gridDay.day,
                            isInMonth: gridDay.isInMonth,
                            entry: entry
                        ) {
                            selectDay(entry)
                        }
                    }
                }
            }
        }
        // Seven columns cannot grow with the text, so past this size a workout's
        // name would be cut to a syllable. The day itself opens at full size.
        .dynamicTypeSize(...DynamicTypeSize.xLarge)
    }
}

private struct CalendarDayCell: View {
    let day: Int
    let isInMonth: Bool
    let entry: CalendarDayEntry
    let select: () -> Void

    /// More than this and the cell says how many it left out.
    private static let maxWorkouts = 2

    var body: some View {
        Button(action: select) {
            ViewThatFits(in: .horizontal) {
                // The chips wrap, so what has to fit is a useful width and not
                // the length of a workout's name on one line.
                detailedContent.frame(minWidth: 68, idealWidth: 68, maxWidth: .infinity)
                compactContent
            }
            .padding(Spacing.sp1)
            .frame(maxWidth: .infinity, minHeight: 76, maxHeight: .infinity, alignment: .topLeading)
            .background { DayTint(tint: tint, isHatched: entry.ooto) }
            .overlay {
                // Neighbours share one hairline instead of drawing two.
                Rectangle()
                    .stroke(Palette.surfaceBorder, lineWidth: 1)
            }
            .contentShape(.rect)
        }
        .buttonStyle(.plain)
        .accessibilityElement(children: .combine)
        .accessibilityLabel(accessibilityLabel)
    }

    private var race: JSONValue? {
        CalendarJSON.isPresent(entry.race) ? entry.race : nil
    }

    private var tint: Color? {
        if entry.ooto { return Palette.alert }
        return race == nil ? nil : Palette.ok
    }

    private var dayNumber: some View {
        Text(String(day))
            .font(.manrope(.sm, isInMonth ? .bold : .medium))
            .foregroundStyle(isInMonth ? Palette.text : Palette.muted)
    }

    private var detailedContent: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 3) {
                dayNumber
                if entry.ooto {
                    Badge(text: "OOTO", isCompact: true, fill: Palette.alert)
                }
                if let race {
                    let priority = CalendarJSON.racePriority(race)
                    Badge(
                        text: priority ?? "Race",
                        isCompact: true,
                        fill: priority == "A" ? Palette.accent : Palette.ok
                    )
                }
                Spacer(minLength: 0)
            }

            if let phase = entry.phase, !phase.isEmpty {
                Text(phase)
                    .font(.manrope(.tick, .semibold))
                    .foregroundStyle(Palette.muted)
                    .lineLimit(1)
                    .padding(.horizontal, Spacing.sp1)
                    .overlay {
                        RoundedRectangle(cornerRadius: Radius.sm)
                            .strokeBorder(Palette.surfaceBorder, lineWidth: 1)
                    }
            }

            ForEach(Array(entry.workouts.prefix(Self.maxWorkouts).enumerated()), id: \.offset) {
                WorkoutChip(workout: $0.element, isDimmed: !isInMonth)
            }
            if entry.workoutCount > Self.maxWorkouts {
                overflow
            }
            if entry.activityCount > 0 {
                DayChip(style: .ride, text: ridesText, isDimmed: !isInMonth)
            }
        }
    }

    /// The workouts left out. A missed one among them must not go unseen, so
    /// the line then carries the missed chip's mark and colour.
    private var overflow: some View {
        let hidden = entry.workouts.dropFirst(Self.maxWorkouts)
        let isAlert = CalendarJSON.missedCount(Array(hidden)) > 0
        let more = Text("+\(hidden.count) more")
        return (isAlert ? Text(Image(systemName: "xmark")).fontWeight(.bold) + Text(" ") + more : more)
            .font(.manrope(.tick, .semibold))
            .foregroundStyle(isAlert ? Palette.alert : Palette.muted)
    }

    private var ridesText: String {
        guard entry.activityCount == 1, let ride = entry.activities.first else {
            return "\(entry.activityCount) rides"
        }
        return CalendarJSON.duration(ride).map { "Ride · \($0)" } ?? "Ride"
    }

    private var compactContent: some View {
        VStack(spacing: Spacing.sp1) {
            dayNumber
            if entry.hasContent {
                Circle()
                    .fill(tint ?? (entry.activityCount > 0 ? Palette.ok : Palette.accent))
                    .frame(width: 6, height: 6)
                    .accessibilityHidden(true)
            }
        }
        .frame(maxWidth: .infinity)
    }

    private var accessibilityLabel: String {
        var parts = [isInMonth ? "Day \(day)" : "\(entry.dateISO), adjacent month"]
        if let phase = entry.phase, !phase.isEmpty { parts.append(phase) }
        if entry.ooto { parts.append("out of office") }
        if CalendarJSON.isPresent(entry.race) { parts.append("race") }
        if entry.workoutCount > 0 {
            parts.append("\(entry.workoutCount) planned workouts")
        }
        let missed = CalendarJSON.missedCount(entry.workouts)
        if missed > 0 { parts.append("\(missed) missed") }
        if entry.activityCount > 0 {
            parts.append("\(entry.activityCount) completed rides")
        }
        return parts.joined(separator: ", ")
    }
}

/// The wash and top bar of a race or out-of-office day. An out-of-office day
/// is hatched as well, so the two are not told apart by hue alone.
private struct DayTint: View {
    let tint: Color?
    let isHatched: Bool

    var body: some View {
        if let tint {
            tint.opacity(0.14)
                .overlay {
                    if isHatched {
                        Canvas { context, size in
                            var stripes = Path()
                            for x in stride(from: -size.height, to: size.width, by: 12) {
                                stripes.move(to: CGPoint(x: x, y: size.height))
                                stripes.addLine(to: CGPoint(x: x + size.height, y: 0))
                            }
                            context.stroke(stripes, with: .color(tint.opacity(0.14)), lineWidth: 4)
                        }
                    }
                }
                .overlay(alignment: .top) { tint.frame(height: 3) }
                .clipped()
        }
    }
}

/// How a calendar chip looks: its colour, how strong the wash is, the mark
/// before its name, and whether its bar is dashed or its text struck through.
private struct DayChipStyle {
    let color: Color
    let wash: Double
    var mark: String?
    var markColor: Color?
    var isDashed = false
    var isStruck = false

    static let ride = DayChipStyle(color: Palette.ok, wash: 0.12)

    /// Status first, then the workout's type, in the desktop's order.
    static func workout(_ workout: JSONValue) -> DayChipStyle {
        switch CalendarJSON.workoutStatus(workout) {
        case "Completed":
            return DayChipStyle(color: Palette.ok, wash: 0.28, mark: "checkmark")
        case "Missed":
            return DayChipStyle(color: Palette.alert, wash: 0.10, mark: "xmark", isDashed: true)
        case "Skipped":
            return DayChipStyle(color: Palette.alert, wash: 0.10, mark: "nosign", isStruck: true)
        case "Adapted":
            let base = typed(workout)
            return DayChipStyle(
                color: base.color, wash: base.wash,
                mark: "arrow.clockwise", markColor: Palette.accent, isDashed: true
            )
        default:
            return typed(workout)
        }
    }

    private static func typed(_ workout: JSONValue) -> DayChipStyle {
        switch CalendarJSON.string(workout, keys: ["type"]) {
        case "vo2max", "threshold": DayChipStyle(color: Palette.alert, wash: 0.18)
        case "endurance", "recovery": DayChipStyle(color: Palette.ok, wash: 0.15)
        default: DayChipStyle(color: Palette.accent, wash: 0.15)
        }
    }
}

private struct WorkoutChip: View {
    let workout: JSONValue
    let isDimmed: Bool

    var body: some View {
        DayChip(
            style: .workout(workout),
            text: CalendarJSON.title(workout, fallback: "Workout"),
            maxLines: 3,
            isDimmed: isDimmed
        )
    }
}

private struct DayChip: View {
    let style: DayChipStyle
    let text: String
    var maxLines = 1
    let isDimmed: Bool

    var body: some View {
        label
            .font(.manrope(.tick, .medium))
            .foregroundStyle(Palette.text)
            // A mark can take a line of its own in a narrow cell.
            .lineLimit(maxLines)
            .minimumScaleFactor(0.85)
            .multilineTextAlignment(.leading)
            .padding(.leading, 7)
            .padding(.trailing, 3)
            .padding(.vertical, 3)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(style.color.opacity(style.wash))
            .overlay(alignment: .leading) {
                LeadingBar()
                    .stroke(style.color, style: StrokeStyle(
                        lineWidth: 3, dash: style.isDashed ? [4, 2] : []
                    ))
                    .frame(width: 3)
            }
            .clipShape(.rect(cornerRadius: Radius.sm))
            // Adjacent months recede, but stay readable: they can be tapped.
            .opacity(isDimmed ? 0.65 : 1)
    }

    private var label: Text {
        let name = Text(text).strikethrough(style.isStruck, color: Palette.alert)
        guard let mark = style.mark else { return name }
        return Text(Image(systemName: mark))
            .foregroundStyle(style.markColor ?? style.color)
            .fontWeight(.bold)
            + Text(" ") + name
    }
}

private struct LeadingBar: Shape {
    func path(in rect: CGRect) -> Path {
        Path { path in
            path.move(to: CGPoint(x: rect.midX, y: rect.minY))
            path.addLine(to: CGPoint(x: rect.midX, y: rect.maxY))
        }
    }
}

private struct CalendarDayDetail: View {
    let day: CalendarDayEntry
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: Spacing.sp4) {
                    VStack(alignment: .leading, spacing: Spacing.sp2) {
                        Text(CalendarJSON.displayDate(day.dateISO))
                            .heading(.xl, .extrabold)
                        WrappingRow {
                            if day.ooto {
                                Badge(text: "Out of office", wraps: true, fill: Palette.alert)
                            }
                            if let race = day.race, CalendarJSON.isPresent(race) {
                                Badge(
                                    text: "Race: " + CalendarJSON.raceTitle(race),
                                    wraps: true,
                                    fill: CalendarJSON.racePriority(race) == "A"
                                        ? Palette.accent : Palette.ok
                                )
                            }
                            if let phase = day.phase, !phase.isEmpty {
                                Badge(
                                    text: "Training phase: " + phase,
                                    wraps: true,
                                    fill: Palette.surface2, ink: Palette.text
                                )
                            }
                        }
                    }

                    if !day.workouts.isEmpty {
                        CalendarWorkoutPanel(
                            workouts: day.workouts,
                            ftp: day.currentFTP
                        )
                    }

                    if !day.activities.isEmpty {
                        Panel {
                            VStack(alignment: .leading, spacing: Spacing.sp2) {
                                Text("Completed rides").heading(.lg)
                                ForEach(
                                    Array(day.activities.enumerated()),
                                    id: \.offset
                                ) { _, activity in
                                    NavigationLink {
                                        CalendarActivityDetail(activity: activity)
                                    } label: {
                                        CalendarActivityRow(activity: activity)
                                    }
                                    .buttonStyle(.plain)
                                }
                            }
                        }
                    }

                    if day.workouts.isEmpty && day.activities.isEmpty {
                        StatusPanel(
                            symbol: "calendar",
                            title: "Nothing planned or recorded on this day."
                        )
                    }
                }
                .padding(Spacing.sp4)
            }
            .background(Palette.bg)
            .navigationTitle("Calendar day")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button {
                        dismiss()
                    } label: {
                        Image(systemName: "chevron.left")
                    }
                    .accessibilityLabel("Back to calendar")
                }
            }
        }
        .preferredColorScheme(.dark)
    }
}

private struct CalendarWorkoutPanel: View {
    let workouts: [JSONValue]
    let ftp: Double?

    var body: some View {
        Panel {
            VStack(alignment: .leading, spacing: Spacing.sp3) {
                ForEach(Array(workouts.enumerated()), id: \.offset) { index, workout in
                    VStack(alignment: .leading, spacing: Spacing.sp2) {
                        HStack(alignment: .firstTextBaseline) {
                            Text(CalendarJSON.title(workout, fallback: "Workout"))
                                .heading(.lg)
                            Spacer(minLength: Spacing.sp2)
                            let status = CalendarJSON.statusColor(workout)
                            Badge(
                                text: CalendarJSON.workoutStatus(workout),
                                fill: status.opacity(0.14), ink: status
                            )
                        }
                        HStack(spacing: Spacing.sp3) {
                            if let type = CalendarJSON.string(workout, keys: ["type"]), !type.isEmpty {
                                Text(type)
                            }
                            if let duration = CalendarJSON.duration(workout) {
                                Text(duration)
                            }
                            if let tss = CalendarJSON.number(workout, keys: ["tss"]) {
                                Text("TSS \(CalendarJSON.numberString(tss))")
                            }
                        }
                        .font(.manrope(.sm, .medium))
                        .foregroundStyle(Palette.muted)
                        let profile = CalendarJSON.profile(workout)
                        if !profile.isEmpty {
                            if let ftp, ftp.isFinite, ftp > 0 {
                                Text(
                                    "at FTP \(Int(ftp.rounded(.toNearestOrEven))) W"
                                )
                                .font(.manrope(.sm, .semibold))
                                .foregroundStyle(Palette.accent)
                                .accessibilityIdentifier("calendar-workout-ftp")
                            }
                            CalendarWorkoutProfileChart(profile: profile, ftp: ftp)
                                .padding(Spacing.sp3)
                                .background(
                                    Palette.surfaceInset, in: .rect(cornerRadius: Radius.lg)
                                )
                            VStack(alignment: .leading, spacing: 6) {
                                ForEach(
                                    Array(
                                        CalendarWorkoutFormatting.stepDescriptions(
                                            profile, ftp: ftp
                                        ).enumerated()
                                    ),
                                    id: \.offset
                                ) { _, description in
                                    Text(description)
                                        .font(.manrope(.base, .medium))
                                        .foregroundStyle(Palette.text)
                                }
                                ForEach(
                                    Array(
                                        CalendarWorkoutFormatting.coachingTexts(profile)
                                            .enumerated()
                                    ),
                                    id: \.offset
                                ) { _, text in
                                    Text(text)
                                        .font(.manrope(.sm))
                                        .foregroundStyle(Palette.muted)
                                }
                            }
                            .accessibilityIdentifier("calendar-workout-steps")
                        }
                    }
                    if index < workouts.count - 1 {
                        Divider().overlay(Palette.surfaceBorder)
                    }
                }
            }
        }
    }
}

private struct CalendarWorkoutProfileChart: View {
    let profile: [CalendarWorkoutProfileBlock]
    let ftp: Double?

    var body: some View {
        let hasFTP = ftp?.isFinite == true && (ftp ?? 0) > 0
        let timeMax = profile.map(\.end).max() ?? 0
        let lines = CalendarWorkoutFormatting.outlineNumbers(profile)
        Chart {
            ForEach(profile) { step in
                if step.free {
                    // No target to ride to, so a band and no line.
                    RectangleMark(
                        xStart: .value("Time", step.start),
                        xEnd: .value("Time", step.end)
                    )
                    .foregroundStyle(Palette.accent.opacity(0.30))
                }
                if !step.free,
                   let start = CalendarWorkoutFormatting.chartTarget(
                       step.targetStart, ftp: ftp
                   ),
                   let end = CalendarWorkoutFormatting.chartTarget(
                       step.targetEnd, ftp: ftp
                   ) {
                    let opacity = CalendarWorkoutFormatting.zoneOpacity(
                        ((step.targetStart ?? 0) + (step.targetEnd ?? 0)) / 2
                    )
                    AreaMark(
                        x: .value("Time", step.start),
                        yStart: .value("Baseline", 0.0),
                        yEnd: .value("Power", start),
                        series: .value("Step", step.id)
                    )
                    .foregroundStyle(Palette.accent.opacity(opacity))
                    AreaMark(
                        x: .value("Time", step.end),
                        yStart: .value("Baseline", 0.0),
                        yEnd: .value("Power", end),
                        series: .value("Step", step.id)
                    )
                    .foregroundStyle(Palette.accent.opacity(opacity))
                    LineMark(
                        x: .value("Time", step.start),
                        y: .value("Power", start),
                        series: .value("Line", lines[step.id] ?? 0)
                    )
                    .foregroundStyle(Palette.accent)
                    .lineStyle(ChartLine.secondary)
                    LineMark(
                        x: .value("Time", step.end),
                        y: .value("Power", end),
                        series: .value("Line", lines[step.id] ?? 0)
                    )
                    .foregroundStyle(Palette.accent)
                    .lineStyle(ChartLine.secondary)
                }
            }
            if hasFTP, let ftp {
                RuleMark(y: .value("FTP", ftp))
                    .foregroundStyle(Palette.muted)
                    .lineStyle(ChartLine.reference)
                    .annotation(position: .top, alignment: .trailing) {
                        AxisTitle("FTP")
                    }
            }
        }
        .chartXAxis {
            AxisMarks(values: CalendarWorkoutFormatting.chartTimeTicks(upTo: timeMax)) { value in
                AxisValueLabel {
                    if let seconds = value.as(Double.self) {
                        Text(CalendarWorkoutFormatting.chartTime(seconds))
                            .fixedSize()
                    }
                }
                .font(.manrope(.tick, .semibold))
                .foregroundStyle(Palette.muted)
            }
        }
        // Room for the last label, which is centred on its tick.
        .chartXScale(domain: 0...max(timeMax, 1), range: .plotDimension(endPadding: 16))
        .chartXAxisLabel(alignment: .center) { AxisTitle("Time (mm:ss)") }
        .chartYAxis { gridYAxis() }
        .chartYAxisLabel { AxisTitle(hasFTP ? "Power (W)" : "Target (% FTP)") }
        .frame(minHeight: 190)
        .accessibilityIdentifier("calendar-workout-profile-chart")
    }
}

private struct CalendarActivityRow: View {
    let activity: JSONValue

    var body: some View {
        HStack(spacing: Spacing.sp3) {
            Image(systemName: "figure.outdoor.cycle")
                .font(.manrope(.md, .semibold))
                .foregroundStyle(Palette.ok)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 3) {
                Text(CalendarJSON.title(activity, fallback: "Recorded ride"))
                    .font(.manrope(.base, .semibold))
                    .foregroundStyle(Palette.textBright)
                HStack(spacing: 8) {
                    if let start = CalendarJSON.string(activity, keys: ["start_time"]) {
                        Text(CalendarJSON.displayDateTime(start))
                    }
                    if let duration = CalendarJSON.duration(activity) {
                        Text(duration)
                    }
                    if let distance = CalendarJSON.number(activity, keys: ["distance_m"]) {
                        Text(CalendarJSON.distanceString(distance))
                    }
                }
                .font(.manrope(.sm))
                .foregroundStyle(Palette.muted)
            }
            Spacer(minLength: 4)
            Image(systemName: "chevron.right")
                .font(.manrope(.sm, .bold))
                .foregroundStyle(Palette.muted)
                .accessibilityHidden(true)
        }
        .padding(Spacing.sp3)
        .frame(minHeight: Spacing.touchTarget)
        .background(Palette.surfaceInset, in: .rect(cornerRadius: Radius.md))
        .contentShape(Rectangle())
    }
}

private struct CalendarActivityDetail: View {
    private struct StreamTaskID: Equatable {
        let activityID: Int?
        let sessionID: ObjectIdentifier?
    }

    let activity: JSONValue
    @Environment(SessionGate.self) private var gate
    @State private var streams: ActivityStreams?
    @State private var streamsError: String?
    @State private var isLoading = true
    @State private var wake = CloudWakeNotice()

    private var activityID: Int? {
        CalendarData.activityID(activity)
    }

    private var streamTaskID: StreamTaskID {
        StreamTaskID(
            activityID: activityID,
            sessionID: gate.activeSession.map { ObjectIdentifier($0 as AnyObject) }
        )
    }

    private var metrics: [CalendarMetric] {
        [
            CalendarJSON.number(activity, keys: ["duration_s"]).map {
                CalendarMetric(label: "Duration", value: CalendarJSON.durationString($0))
            },
            CalendarJSON.number(activity, keys: ["distance_m"]).map {
                CalendarMetric(label: "Distance", value: CalendarJSON.distanceString($0))
            },
            CalendarJSON.number(activity, keys: ["avg_power"]).map {
                CalendarMetric(label: "Average power", value: "\(CalendarJSON.numberString($0)) W")
            },
            CalendarJSON.number(activity, keys: ["np"]).map {
                CalendarMetric(label: "Normalized power", value: "\(CalendarJSON.numberString($0)) W")
            },
            CalendarJSON.number(activity, keys: ["avg_hr"]).map {
                CalendarMetric(label: "Average heart rate", value: "\(CalendarJSON.numberString($0)) bpm")
            },
            CalendarJSON.number(activity, keys: ["tss"]).map {
                CalendarMetric(label: "TSS", value: CalendarJSON.numberString($0))
            },
            CalendarJSON.number(activity, keys: ["rpe"]).map {
                CalendarMetric(label: "RPE", value: CalendarJSON.numberString($0))
            },
        ].compactMap { $0 }
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: Spacing.sp4) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(CalendarJSON.title(activity, fallback: "Recorded ride"))
                        .heading(.xl, .extrabold)
                    if let start = CalendarJSON.string(activity, keys: ["start_time"]) {
                        Text(CalendarJSON.displayDateTime(start))
                            .font(.manrope(.base))
                            .foregroundStyle(Palette.muted)
                    }
                }
                if wake.isShowing { WakingLabel() }
                if !metrics.isEmpty {
                    TileGrid(minimum: 150) {
                        ForEach(metrics) { metric in
                            StatTile(title: metric.label, value: metric.value)
                        }
                    }
                }
                if activityID != nil, gate.activeSession != nil {
                    if let streams, !StreamSeries.all(in: streams).isEmpty {
                        StreamCharts(streams: streams,
                                     durationSeconds: CalendarJSON.number(activity, keys: ["duration_s"]))
                    } else if isLoading {
                        StreamStatusPanel(message: "Loading recorded streams…", showsProgress: true)
                    } else if let streamsError {
                        StreamStatusPanel(message: streamsError)
                    } else if streams != nil {
                        StreamStatusPanel(message: "No recorded streams for this activity.")
                    }
                }
            }
            .padding(Spacing.sp4)
        }
        .background(Palette.bg)
        .navigationTitle("Ride detail")
        .navigationBarTitleDisplayMode(.inline)
        .task(id: streamTaskID) { await loadStreams() }
    }

    @MainActor private func loadStreams() async {
        streams = nil
        streamsError = nil
        guard let activityID, let session = gate.activeSession else {
            isLoading = false
            return
        }

        isLoading = true
        defer { isLoading = false }
        do {
            streams = try await wake.during(session) {
                try await session.activityStreams(activityID)
            }
            if let streams, StreamSeries.all(in: streams).isEmpty {
                streamsError = "No recorded streams for this activity."
            }
        } catch let failure as CloudSession.Failure {
            if case let .server(.http(status, _, _, _)) = failure, status == 404 {
                streamsError = "No recorded streams for this activity."
            } else {
                streamsError = String(describing: failure)
            }
        } catch {
            streamsError = String(describing: error)
        }
    }
}

private struct CalendarMetric: Identifiable {
    let id = UUID()
    let label: String
    let value: String
}

private enum CalendarJSON {
    static func value(_ object: JSONValue, key: String) -> JSONValue? {
        object[key]
    }

    static func string(_ object: JSONValue, keys: [String]) -> String? {
        for key in keys {
            if let value = value(object, key: key)?.stringValue, !value.isEmpty {
                return value
            }
        }
        return nil
    }

    static func number(_ object: JSONValue, keys: [String]) -> Double? {
        for key in keys {
            if let value = value(object, key: key)?.doubleValue, value.isFinite {
                return value
            }
        }
        return nil
    }

    static func bool(_ object: JSONValue, key: String) -> Bool {
        if case let .some(.bool(value)) = value(object, key: key) { return value }
        return false
    }

    static func isPresent(_ value: JSONValue?) -> Bool {
        guard let value else { return false }
        if case .null = value { return false }
        return true
    }

    static func title(_ object: JSONValue, fallback: String) -> String {
        string(object, keys: ["name", "title", "workout_name"]) ?? fallback
    }

    static func missedCount(_ workouts: [JSONValue]) -> Int {
        workouts.reduce(into: 0) { count, workout in
            if bool(workout, key: "missed") || bool(workout, key: "skipped") {
                count += 1
            }
        }
    }

    static func workoutStatus(_ workout: JSONValue) -> String {
        if isPresent(value(workout, key: "completed_activity_id")) {
            return "Completed"
        }
        if bool(workout, key: "missed") { return "Missed" }
        if bool(workout, key: "skipped") { return "Skipped" }
        if bool(workout, key: "adapted") { return "Adapted" }
        return "Planned"
    }

    static func statusColor(_ workout: JSONValue) -> Color {
        switch workoutStatus(workout) {
        case "Completed": return Palette.ok
        case "Missed", "Skipped": return Palette.alert
        case "Adapted": return Palette.accent
        default: return Palette.muted
        }
    }

    static func profile(_ workout: JSONValue) -> [CalendarWorkoutProfileBlock] {
        CalendarWorkoutProfileDecoder.blocks(from: workout)
    }

    static func duration(_ object: JSONValue) -> String? {
        number(object, keys: ["duration_s"]).map(durationString)
    }

    static func durationString(_ seconds: Double) -> String {
        guard seconds.isFinite, seconds >= 0 else { return "—" }
        let total = Int(seconds.rounded())
        let hours = total / 3600
        let minutes = (total % 3600) / 60
        if hours > 0 { return "\(hours)h \(minutes)m" }
        return "\(minutes)m"
    }

    static func distanceString(_ metres: Double) -> String {
        guard metres.isFinite, metres >= 0 else { return "—" }
        return "\(numberString(metres / 1000)) km"
    }

    static func numberString(_ value: Double) -> String {
        guard value.isFinite else { return "—" }
        let formatted = String(format: "%.1f", value)
        return formatted.hasSuffix(".0") ? String(formatted.dropLast(2)) : formatted
    }

    static func raceTitle(_ race: JSONValue) -> String {
        title(race, fallback: "Race")
    }

    static func racePriority(_ race: JSONValue) -> String? {
        string(race, keys: ["priority"])?.uppercased()
    }

    static func displayDate(_ value: String) -> String {
        let formatter = DateFormatter()
        formatter.locale = Locale.current
        formatter.calendar = Calendar(identifier: .gregorian)
        formatter.timeZone = TimeZone(secondsFromGMT: 0)
        formatter.dateFormat = "EEEE, MMM d, yyyy"
        return dateOnly(value).map(formatter.string(from:)) ?? value
    }

    static func displayDateTime(_ value: String) -> String {
        if let date = instant(value) {
            return date.formatted(date: .abbreviated, time: .shortened)
        }
        return displayDate(value)
    }

    private static func dateOnly(_ value: String) -> Date? {
        guard value.count == 10 else { return nil }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.calendar = Calendar(identifier: .gregorian)
        formatter.timeZone = TimeZone(secondsFromGMT: 0)
        formatter.dateFormat = "yyyy-MM-dd"
        return formatter.date(from: value)
    }

    private static func instant(_ value: String) -> Date? {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let date = formatter.date(from: value) { return date }
        formatter.formatOptions = [.withInternetDateTime]
        return formatter.date(from: value)
    }
}
