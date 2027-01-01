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
