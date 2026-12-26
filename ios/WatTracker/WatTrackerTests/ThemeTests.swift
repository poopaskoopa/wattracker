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

    /// Labels for one load point a day over `span` days, ending 26 Dec 2026.
    private func labels(spanning span: Int) -> [String] {
        let last = DashboardData.date("2026-12-26")!
        let dates = (0...span).map { last.addingTimeInterval(Double(-$0) * 86_400) }
        return DateTicks.ticks(for: dates, locale: Locale(identifier: "en_US")).map(\.label)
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

    func testNoSpanRepeatsADateLabelOrOverfillsTheAxis() {
        for span in 0...365 {
            let labels = labels(spanning: span)
            XCTAssertEqual(Set(labels).count, labels.count, "\(span) days: \(labels)")
            XCTAssertTrue((1...7).contains(labels.count), "\(span) days: \(labels)")
        }
        XCTAssertTrue(DateTicks.ticks(for: []).isEmpty)
    }

    func testOnlyALabelThatWouldRunOffTheChartEndsAtItsTick() {
        let last = DashboardData.date("2026-12-26")!
        func endsAxis(spanning span: Int) -> Bool {
            DateTicks.endsAxis(last, dates: [last.addingTimeInterval(Double(-span) * 86_400), last])
        }
        XCTAssertFalse(endsAxis(spanning: 0))
        XCTAssertFalse(endsAxis(spanning: 12))
        XCTAssertTrue(endsAxis(spanning: 42))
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
