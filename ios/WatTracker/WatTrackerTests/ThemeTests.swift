import Accessibility
import CoreText
import SwiftUI
import UIKit
import XCTest

/// The bundled typeface, checked where it can actually fail: at runtime.
///
/// This target has no host app, so nothing reads `UIAppFonts` for it and the
/// font is registered by hand from the test bundle. That the app's own plists
/// name the file is checked in `tests/test_ios_theme.py`.
final class ThemeTests: XCTestCase {
    override class func setUp() {
        super.setUp()
        guard let url = Bundle(for: ThemeTests.self)
            .url(forResource: "Manrope", withExtension: "ttf") else { return }
        CTFontManagerRegisterFontsForURL(url as CFURL, .process, nil)
    }

    func testEveryWeightLoadsFromTheBundledFont() throws {
        for weight in Manrope.allCases {
            let font = try XCTUnwrap(UIFont(name: weight.rawValue, size: 40), weight.rawValue)
            XCTAssertTrue(font.familyName.hasPrefix("Manrope"), font.familyName)
        }
    }

    /// A variable font asked for the wrong way draws its default instance at
    /// every weight and reports no error, so count ink instead of trusting the
    /// font's own description.
    func testEachWeightDrawsMoreInkThanTheOneBefore() throws {
        let ink = try Manrope.allCases.map { weight in
            Self.ink(try XCTUnwrap(UIFont(name: weight.rawValue, size: 80)))
        }
        for (lighter, heavier) in zip(ink, ink.dropFirst()) {
            XCTAssertGreaterThan(heavier, lighter * 1.03, "\(ink)")
        }
        // The file's default instance is ExtraLight. Regular must not be it.
        let descriptor = UIFontDescriptor(fontAttributes: [.name: "Manrope-ExtraLight"])
        XCTAssertGreaterThan(ink[0], Self.ink(UIFont(descriptor: descriptor, size: 80)) * 1.1)
    }

    /// The font SwiftUI resolves, not only the one UIKit does.
    @MainActor
    func testSwiftUIDrawsTheWeightsApart() throws {
        let ink = try Manrope.allCases.map { weight -> Double in
            let renderer = ImageRenderer(
                content: Text("Hamburg 0123").font(.manrope(.xxl, weight)).foregroundStyle(.black)
            )
            renderer.scale = 3
            return Self.ink(try XCTUnwrap(renderer.uiImage))
        }
        for (lighter, heavier) in zip(ink, ink.dropFirst()) {
            XCTAssertGreaterThan(heavier, lighter * 1.03, "\(ink)")
        }
        // And each is the instance it names, not merely a different one.
        for (weight, drawn) in zip(Manrope.allCases, ink) {
            let font = try XCTUnwrap(UIFont(name: weight.rawValue, size: TypeSize.xxl.points))
            XCTAssertEqual(drawn, Self.ink(font), accuracy: drawn * 0.05, weight.rawValue)
        }
    }

    private static func ink(_ font: UIFont) -> Double {
        let text = NSAttributedString(string: "Hamburg 0123", attributes: [
            .font: font, .foregroundColor: UIColor.black,
        ])
        return ink(UIGraphicsImageRenderer(size: text.size()).image { _ in text.draw(at: .zero) })
    }

    /// Total alpha, in points squared.
    private static func ink(_ image: UIImage) -> Double {
        guard let source = image.cgImage else { return 0 }
        let width = source.width, height = source.height
        var pixels = [UInt8](repeating: 0, count: width * height)
        let context = CGContext(
            data: &pixels, width: width, height: height, bitsPerComponent: 8,
            bytesPerRow: width, space: CGColorSpaceCreateDeviceGray(),
            bitmapInfo: CGImageAlphaInfo.alphaOnly.rawValue
        )
        context?.draw(source, in: CGRect(x: 0, y: 0, width: width, height: height))
        return pixels.reduce(0) { $0 + Double($1) } / 255 / (image.scale * image.scale)
    }

    // MARK: - Date axis

    /// One load point a day over `span` days, ending 26 Dec 2026.
    private func days(spanning span: Int) -> [Date] {
        let last = DashboardData.date("2026-12-26")!
        return (0...span).map { last.addingTimeInterval(Double(-$0) * 86_400) }
    }

    private func ticks(
        spanning span: Int, plotWidth: CGFloat = 600, at size: DynamicTypeSize = .large
    ) -> [(value: Date, label: AxisLabels.Label)] {
        DateTicks.ticks(
            for: days(spanning: span), plotWidth: plotWidth,
            locale: Locale(identifier: "en_US"), measure: AxisLabels.measure(at: size)
        )
    }

    private func labels(
        spanning span: Int, plotWidth: CGFloat = 600, at size: DynamicTypeSize = .large
    ) -> [String] {
        ticks(spanning: span, plotWidth: plotWidth, at: size).map(\.label.text)
    }

    func testDateTicksFollowTheDaysDrawn() {
        XCTAssertEqual(labels(spanning: 0), ["Dec 26"])
        XCTAssertEqual(labels(spanning: 1), ["Dec 25", "Dec 26"])
        XCTAssertEqual(
            labels(spanning: 12),
            ["Dec 14", "Dec 16", "Dec 18", "Dec 20", "Dec 22", "Dec 24", "Dec 26"]
        )
        XCTAssertEqual(
            labels(spanning: 42),
            ["Nov 14", "Nov 21", "Nov 28", "Dec 5", "Dec 12", "Dec 19", "Dec 26"]
        )
        XCTAssertEqual(labels(spanning: 75), ["Nov 2026", "Dec"])
        XCTAssertEqual(
            labels(spanning: 183), ["Jul 2026", "Aug", "Sep", "Oct", "Nov", "Dec"]
        )
        XCTAssertEqual(
            labels(spanning: 365), ["Jan 2026", "Mar", "May", "Jul", "Sep", "Nov"]
        )
    }

    func testTheLabelBeforeTheLastMakesRoomForIt() {
        XCTAssertEqual(
            labels(spanning: 42, at: .xxxLarge),
            ["Nov 14", "Nov 21", "Nov 28", "Dec 5", "Dec 12", "Dec 26"]
        )
    }

    /// Every span a window can hold, at the plot widths of a narrow iPad
    /// window up to a large iPhone.
    func testDateLabelsNeverOverlapRepeatOrLeaveThePlot() {
        let sizes: [DynamicTypeSize] = [
            .large, .xLarge, .xxxLarge, .accessibility2, .accessibility5,
        ]
        let last = DashboardData.date("2026-12-26")!
        for size in sizes {
            // Kept, because a few hundred spans share a few hundred labels.
            let measureInFull = AxisLabels.measure(at: size)
            var widths: [String: CGFloat] = [:]
            func measure(_ text: String) -> CGFloat {
                if let width = widths[text] { return width }
                let width = measureInFull(text)
                widths[text] = width
                return width
            }
            for plotWidth: CGFloat in [280, 340, 560, 630] {
                for span in 0...365 {
                    // Only the ends of a span decide its labels.
                    let first = last.addingTimeInterval(Double(-span) * 86_400)
                    let ticks = DateTicks.ticks(
                        for: [first, last], plotWidth: plotWidth,
                        locale: Locale(identifier: "en_US"), measure: measure
                    )
                    var what: String {
                        "\(span) days, \(plotWidth)pt, \(size): \(ticks.map(\.label))"
                    }
                    XCTAssertTrue((1...7).contains(ticks.count), what)
                    XCTAssertEqual(Set(ticks.map(\.label.text)).count, ticks.count, what)
                    var previousEnd = -CGFloat.infinity
                    for (date, label) in ticks {
                        // Where the chart puts the tick, and so the label.
                        let tick = plotWidth * date.timeIntervalSince(first)
                            / (Double(span + 1) * 86_400)
                        XCTAssertEqual(label.position, tick, accuracy: 0.01, what)
                        let width = measure(label.text)
                        let start = label.endsAtTick ? tick - width : tick
                        XCTAssertGreaterThanOrEqual(start, 0, what)
                        XCTAssertLessThanOrEqual(start + width, plotWidth, what)
                        XCTAssertGreaterThanOrEqual(start, previousEnd + 8, what)
                        previousEnd = start + width
                    }
                }
            }
        }
    }

    private func assertFitted<Value>(
        _ ticks: [(value: Value, label: AxisLabels.Label)], in plotWidth: CGFloat, _ what: String
    ) {
        XCTAssertFalse(ticks.isEmpty, what)
        XCTAssertEqual(Set(ticks.map(\.label.text)).count, ticks.count, what)
        var previousEnd = -CGFloat.infinity
        for (_, label) in ticks {
            XCTAssertGreaterThanOrEqual(label.frame.lowerBound, max(0, previousEnd + 8), what)
            XCTAssertLessThanOrEqual(label.frame.upperBound, plotWidth, what)
            previousEnd = label.frame.upperBound
        }
    }

    /// The volume chart's weeks and the time axes of a ride and a workout.
    func testWeekAndTimeLabelsNeverOverlapRepeatOrLeaveThePlot() {
        let monday = DashboardData.date("2026-01-05")!
        for size in [DynamicTypeSize.large, .xLarge, .xxxLarge, .accessibility2, .accessibility5] {
            let measure = AxisLabels.measure(at: size)
            for plotWidth: CGFloat in [280, 340, 560, 630] {
                for count in 1...52 {
                    let weeks = (0..<count).map {
                        monday.addingTimeInterval(Double($0) * 7 * 86_400)
                    }
                    assertFitted(
                        DateTicks.weekTicks(
                            for: weeks, plotWidth: plotWidth,
                            locale: Locale(identifier: "en_US"), measure: measure
                        ),
                        in: plotWidth, "\(count) weeks, \(plotWidth)pt, \(size)"
                    )
                }
                for minutes in stride(from: 1.0, through: 600, by: 7) {
                    assertFitted(
                        AxisLabels.pick(
                            CalendarWorkoutFormatting.chartTimeTicks(upTo: minutes * 60),
                            strides: [1, 2, 3, 4], in: plotWidth, measure: measure,
                            position: { plotWidth * CGFloat($0 / (minutes * 60)) },
                            texts: { $0.map(CalendarWorkoutFormatting.chartTime) }
                        ),
                        in: plotWidth, "\(minutes) min, \(plotWidth)pt, \(size)"
                    )
                }
            }
        }
    }

    func testWeeksAreNamedByTheirOwnMonday() {
        let weeks = ["2026-12-07", "2026-12-14", "2026-12-21"].compactMap(DashboardData.date)
        XCTAssertEqual(
            DateTicks.weekTicks(
                for: weeks, plotWidth: 600, locale: Locale(identifier: "en_US"),
                measure: AxisLabels.measure(at: .large)
            ).map(\.label.text),
            ["Dec 7", "Dec 14", "Dec 21"]
        )
    }

    // MARK: - Date-only values in any zone (#585)

    /// Runs `check` with the device in each zone, for each first weekday.
    private func inEveryZone(_ check: (Calendar, Locale, String) throws -> Void) rethrows {
        let original = NSTimeZone.default
        defer { NSTimeZone.default = original }
        for zone in ["America/New_York", "UTC", "Asia/Tokyo"] {
            NSTimeZone.default = TimeZone(identifier: zone)!
            for (firstWeekday, name) in [(1, "sun"), (2, "mon")] {
                let locale = Locale(identifier: "en_US@fw=\(name)")
                var device = Calendar(identifier: .gregorian)
                device.timeZone = .current
                device.locale = locale
                device.firstWeekday = firstWeekday
                try check(device, locale, "\(zone), weeks from \(name)")
            }
        }
    }

    /// Two weeks over the end of daylight saving time in New York.
    private let loadPoints = (0..<14).map { index -> DatedLoadPoint in
        let day = index < 6 ? "2026-10-\(26 + index)" : String(format: "2026-11-%02d", index - 5)
        return DatedLoadPoint(
            point: LoadPoint(
                date: day, tss: Double(20 + index * 10), ctl: 40 + Double(index), atl: 50, tsb: -10
            ),
            date: DashboardData.date(day)
        )
    }

    private let volumeWeeks = ["2026-10-19", "2026-10-26", "2026-11-02"].enumerated().map {
        VolumeWeek(weekStart: $1, hours: Double($0 + 2), tss: 0, distanceKm: 0, calories: 0)
    }

    func testDatesAreBinnedAndNamedAsPublishedInEveryZone() {
        let measure = AxisLabels.measure(at: .large)
        inEveryZone { _, locale, what in
            for week in volumeWeeks {
                let date = DashboardData.date(week.weekStart)!
                XCTAssertEqual(DateTicks.calendar.dateInterval(of: .day, for: date)?.start, date, what)
                XCTAssertEqual(
                    DateTicks.calendar.dateInterval(of: .weekOfYear, for: date)?.start, date, what
                )
            }
            XCTAssertEqual(
                DateTicks.weekTicks(
                    for: volumeWeeks.compactMap { DashboardData.date($0.weekStart) },
                    plotWidth: 600, locale: locale, measure: measure
                ).map(\.label.text),
                ["Oct 19", "Oct 26", "Nov 2"], what
            )
            XCTAssertEqual(
                DateTicks.ticks(
                    for: loadPoints.compactMap(\.date), plotWidth: 500, locale: locale, measure: measure
                ).map(\.label.text),
                ["Oct 26", "Oct 28", "Oct 30", "Nov 1", "Nov 3", "Nov 5", "Nov 7"], what
            )
        }
    }

    /// The charts themselves, drawn: a bar in another day's or week's bin
    /// would move.
    @MainActor func testChartsDrawTheSameInEveryZone() throws {
        var drawn: [String: Data] = [:]
        try inEveryZone { device, locale, what in
            let charts: [(String, AnyView)] = [
                ("load", AnyView(LoadChart(points: loadPoints, window: .constant(.sixWeeks)))),
                ("volume", AnyView(VolumeChart(weeks: volumeWeeks, metric: .hours))),
            ]
            for (name, chart) in charts {
                let renderer = ImageRenderer(
                    content: chart
                        .environment(\.timeZone, device.timeZone)
                        .environment(\.calendar, device)
                        .environment(\.locale, locale)
                        .frame(width: 400, height: 420)
                )
                let image = try XCTUnwrap(renderer.uiImage?.pngData(), what)
                if let first = drawn[name] {
                    XCTAssertTrue(image == first, "\(name) differs: \(what)")
                } else {
                    drawn[name] = image
                }
            }
        }
        XCTAssertNotEqual(drawn["load"], drawn["volume"])
    }

    func testVoiceOverNamesThePublishedDaysInEveryZone() {
        inEveryZone { _, locale, what in
            let spans = DashboardData.spoken(loadPoints, locale: locale)
            XCTAssertEqual(spans.count, 7, what)
            XCTAssertEqual(spans.first?.label, "Oct 26, 2026 to Oct 27, 2026", what)
            XCTAssertEqual(
                spans.first?.value, "TSS 50 in total, CTL 40 to 41, ATL 50, TSB -10", what
            )
            XCTAssertEqual(spans.last?.label, "Nov 7, 2026 to Nov 8, 2026", what)
            let day = DashboardData.spoken(Array(loadPoints.prefix(1)), locale: locale)
            XCTAssertEqual(day.map(\.label), ["Oct 26, 2026"], what)
            XCTAssertEqual(day.map(\.value), ["TSS 20, CTL 40, ATL 50, TSB -10"], what)
            XCTAssertEqual(
                VolumeChart.spoken(volumeWeeks, metric: .hours, locale: locale).map(\.label),
                ["Week of Oct 19, 2026", "Week of Oct 26, 2026", "Week of Nov 2, 2026"], what
            )
        }
        XCTAssertEqual(DashboardData.spoken([]), [])
    }

    /// `count` Mondays from 5 January 2026, of 1, 2, 3... hours.
    private func weeks(_ count: Int) -> [VolumeWeek] {
        let monday = DashboardData.date("2026-01-05")!
        return (0..<count).map {
            let start = monday.addingTimeInterval(Double($0) * 7 * 86_400)
            return VolumeWeek(
                weekStart: start.formatted(.iso8601.year().month().day()),
                hours: Double($0 + 1), tss: 7, distanceKm: 0, calories: 0
            )
        }
    }

    func testALongVolumeRangeIsReadInRunsAndAShortOneWeekByWeek() {
        let locale = Locale(identifier: "en_US")
        func spoken(_ count: Int, _ metric: VolumeMetric = .hours) -> [SpokenSpan] {
            VolumeChart.spoken(weeks(count), metric: metric, locale: locale)
        }
        XCTAssertEqual(spoken(12).map(\.value), (1...12).map { "\($0).0 h" })
        XCTAssertEqual(spoken(13).count, 13)
        for count in 14...53 { XCTAssertTrue((7...13).contains(spoken(count).count), "\(count)") }
        XCTAssertEqual(spoken(52).count, 13)
        XCTAssertEqual(spoken(52).first?.label, "Weeks of Jan 5, 2026 to Jan 26, 2026")
        XCTAssertEqual(spoken(52).first?.value, "10.0 h in total, 1.0 h to 4.0 h a week")
        XCTAssertEqual(spoken(52, .tss).first?.value, "28 TSS in total, 7 TSS a week")
        // 53 weeks are read five at a time, which leaves three in the last run.
        XCTAssertEqual(spoken(53).last?.label, "Weeks of Dec 21, 2026 to Jan 4, 2027")
        XCTAssertEqual(spoken(0), [])
    }

    // MARK: - The spoken elements of the charts as drawn

    /// SwiftUI builds its accessibility tree only while an assistive technology
    /// is on. There is no public switch for that, so this uses the one UI tests
    /// rely on, and puts it back after the test.
    private func turnOnAccessibility() throws {
        let library = dlopen("/usr/lib/libAccessibility.dylib", RTLD_NOW)
        let set = try XCTUnwrap(dlsym(library, "_AXSApplicationAccessibilitySetEnabled"))
        let get = try XCTUnwrap(dlsym(library, "_AXSApplicationAccessibilityEnabled"))
        let setEnabled = unsafeBitCast(set, to: (@convention(c) (Int32) -> Void).self)
        let before = unsafeBitCast(get, to: (@convention(c) () -> Int32).self)()
        setEnabled(1)
        addTeardownBlock { setEnabled(before) }
    }

    private struct Spoken {
        let identifier: String?
        let label: String
        let value: String
        let frame: CGRect
        let children: [Spoken]

        /// This and everything in it.
        var all: [Spoken] { [self] + children.flatMap(\.all) }
    }

    /// The tree VoiceOver walks.
    @MainActor private func spoken(in root: NSObject) -> Spoken {
        var children = (root.accessibilityElements as? [NSObject]) ?? []
        if children.isEmpty, let view = root as? UIView { children = view.subviews }
        // SwiftUI's nodes answer this without declaring the protocol it is in.
        let key = "accessibilityIdentifier"
        return Spoken(
            identifier: root.responds(to: NSSelectorFromString(key))
                ? root.value(forKey: key) as? String : nil,
            label: root.accessibilityLabel ?? "", value: root.accessibilityValue ?? "",
            frame: root.accessibilityFrame, children: children.map(spoken(in:))
        )
    }

    /// The horizontal extent of each bar drawn in `window`, along a line just
    /// above `base`.
    @MainActor private func bars(
        in window: UIWindow, base: CGFloat, from start: CGFloat, to end: CGFloat
    ) throws -> [ClosedRange<CGFloat>] {
        let format = UIGraphicsImageRendererFormat()
        format.scale = 2
        let image = UIGraphicsImageRenderer(bounds: window.bounds, format: format).image {
            window.layer.render(in: $0.cgContext)
        }
        let cgImage = try XCTUnwrap(image.cgImage)
        let width = cgImage.width, row = Int((base - 3) * 2)
        var pixels = [UInt8](repeating: 0, count: width * 4)
        let context = try XCTUnwrap(CGContext(
            data: &pixels, width: width, height: 1, bitsPerComponent: 8, bytesPerRow: width * 4,
            space: CGColorSpaceCreateDeviceRGB(),
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ))
        context.draw(cgImage, in: CGRect(
            x: 0, y: row + 1 - cgImage.height, width: width, height: cgImage.height
        ))
        func colour(_ x: Int) -> [Int] { (0..<3).map { Int(pixels[x * 4 + $0]) } }
        let gap = colour(Int(start * 2) + 1)
        var runs: [ClosedRange<CGFloat>] = []
        var runStart: Int?
        for x in Int(start * 2)...Int(end * 2) {
            let isBar = x < Int(end * 2)
                && zip(colour(x), gap).contains { abs($0 - $1) > 8 }
            if isBar, runStart == nil { runStart = x }
            if !isBar, let from = runStart {
                runs.append(CGFloat(from) / 2...CGFloat(x) / 2)
                runStart = nil
            }
        }
        return runs
    }

    @MainActor private func settle() {
        RunLoop.main.run(until: Date().addingTimeInterval(0.4))
    }

    /// Hosts `chart`, and checks each of its spoken elements covers exactly the
    /// bars it speaks for.
    @MainActor private func assertSpoken(
        _ chart: some View, _ identifier: String, _ expected: [SpokenSpan], barsPerSpan: [Int],
        in window: UIWindow, _ what: String
    ) throws {
        window.rootViewController = UIHostingController(rootView: AnyView(
            chart.frame(width: 800, height: 420).background(Color.black)
        ))
        window.isHidden = false
        window.layoutIfNeeded()
        settle()
        let tree = spoken(in: window).all
        let elements = tree.first { $0.identifier == identifier }?.children ?? []
        // Nothing but these speaks a day: the marks' own text is gone.
        XCTAssertEqual(
            tree.filter { $0.label.contains(", 2026") }.map(\.label), expected.map(\.label), what
        )
        XCTAssertEqual(elements.map(\.label), expected.map(\.label), what)
        XCTAssertEqual(elements.map(\.value), expected.map(\.value), what)
        guard let first = elements.first, let last = elements.last else {
            return XCTFail("no spoken elements: \(what)")
        }
        let bars = try bars(
            in: window, base: first.frame.maxY, from: first.frame.minX, to: last.frame.maxX
        )
        XCTAssertEqual(bars.count, barsPerSpan.reduce(0, +), what)
        for (element, count) in zip(elements, barsPerSpan) {
            let under = bars.filter {
                element.frame.minX <= $0.lowerBound && $0.upperBound <= element.frame.maxX
            }
            XCTAssertEqual(under.count, count, "\(what): \(element)")
        }
    }

    @MainActor func testSpokenElementsLieOverTheBarsTheyDescribe() throws {
        try turnOnAccessibility()
        let window = UIWindow(frame: CGRect(x: 0, y: 0, width: 900, height: 500))
        defer { window.isHidden = true }
        for (count, perSpan) in [(1, [1]), (3, [1, 1, 1]), (15, [2, 2, 2, 2, 2, 2, 2, 1])] {
            try assertSpoken(
                VolumeChart(weeks: weeks(count), metric: .hours), "volume-chart",
                VolumeChart.spoken(weeks(count), metric: .hours), barsPerSpan: perSpan,
                in: window, "\(count) weeks"
            )
        }
        // Training stress only, so that bars are all there is to see.
        for (count, perSpan) in [(3, [1, 1, 1]), (13, [2, 2, 2, 2, 2, 2, 1])] {
            let points = loadPoints.prefix(count).map {
                DatedLoadPoint(
                    point: LoadPoint(date: $0.point.date, tss: $0.point.tss, ctl: nil, atl: nil, tsb: nil),
                    date: $0.date
                )
            }
            try assertSpoken(
                LoadChart(points: points, window: .constant(.sixWeeks)), "dashboard-load-chart",
                DashboardData.spoken(points), barsPerSpan: perSpan, in: window, "\(count) days"
            )
        }
    }

    @Observable final class Shown { var metric = VolumeMetric.hours }

    private struct MetricSwitcher: View {
        let shown: Shown
        let weeks: [VolumeWeek]
        var body: some View { VolumeChart(weeks: weeks, metric: shown.metric) }
    }

    @MainActor func testSpokenElementsFollowTheMetric() throws {
        try turnOnAccessibility()
        let window = UIWindow(frame: CGRect(x: 0, y: 0, width: 900, height: 500))
        defer { window.isHidden = true }
        let shown = Shown()
        window.rootViewController = UIHostingController(
            rootView: MetricSwitcher(shown: shown, weeks: weeks(2))
        )
        window.isHidden = false
        settle()
        func chart() -> Spoken? { spoken(in: window).all.first { $0.identifier == "volume-chart" } }
        XCTAssertEqual(chart()?.label, "Hours by week, average 1.5 h")
        XCTAssertEqual(chart()?.children.map(\.value), ["1.0 h", "2.0 h"])
        shown.metric = .tss
        settle()
        XCTAssertEqual(chart()?.label, "TSS by week, average 7 TSS")
        XCTAssertEqual(chart()?.children.map(\.value), ["7 TSS", "7 TSS"])
    }

    func testTheAudioGraphFollowsItsData() throws {
        func graph(_ points: [DatedLoadPoint]) -> DayAudioGraph {
            DayAudioGraph(title: "Load", unit: "TSS", series: [.init(
                name: "TSS", isContinuous: false,
                points: DashboardData.tssBars(points).map { (day: $0.date, value: $0.tss) }
            )])
        }
        let descriptor = graph(loadPoints).makeChartDescriptor()
        XCTAssertEqual(descriptor.series.first?.dataPoints.count, 14)
        graph(Array(loadPoints.prefix(2))).updateChartDescriptor(descriptor)
        XCTAssertEqual(descriptor.series.first?.dataPoints.count, 2)
        try inEveryZone { _, _, what in
            let axis = try XCTUnwrap(descriptor.xAxis as? AXNumericDataAxisDescriptor)
            XCTAssertEqual(
                axis.valueDescriptionProvider(axis.range.lowerBound),
                DateTicks.spoken(DashboardData.date("2026-10-26")!), what
            )
            XCTAssertTrue(axis.valueDescriptionProvider(axis.range.lowerBound).contains("26"), what)
        }
        XCTAssertEqual(graph([]).makeChartDescriptor().series.first?.dataPoints.count, 0)
    }

    func testNoDatesOrNoRoomDrawsNoLabel() {
        let measure = AxisLabels.measure(at: .large)
        XCTAssertTrue(DateTicks.ticks(for: [], plotWidth: 300, measure: measure).isEmpty)
        XCTAssertTrue(labels(spanning: 42, plotWidth: 0).isEmpty)
        XCTAssertTrue(labels(spanning: 42, plotWidth: 10).isEmpty)
    }

    /// Fitting is only as good as the measuring: it must agree with SwiftUI.
    @MainActor func testMeasuredTickWidthsMatchWhatSwiftUIDraws() throws {
        for size in [DynamicTypeSize.large, .xLarge, .xxxLarge, .accessibility2, .accessibility5] {
            for text in ["Dec 26", "Nov 2026", "120:00"] {
                let renderer = ImageRenderer(
                    content: Text(text).font(.manrope(.tick, .semibold)).fixedSize()
                        .environment(\.dynamicTypeSize, size)
                )
                let drawn = try XCTUnwrap(renderer.uiImage).size.width
                XCTAssertEqual(
                    AxisLabels.measure(at: size)(text), drawn, accuracy: 1.5, "\(text) \(size)"
                )
            }
        }
    }

    // MARK: - Segments

    @MainActor func testChoosingTheSelectedSegmentAgainDoesNothing() {
        var writes: [Int] = []
        let pills = SegmentedPills(
            label: "Test", options: [1, 2], title: String.init,
            selection: Binding(get: { 1 }, set: { writes.append($0) })
        )
        pills.choose(1)
        XCTAssertEqual(writes, [])
        pills.choose(2)
        XCTAssertEqual(writes, [2])
    }
}
