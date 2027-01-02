import SwiftUI
import XCTest

final class RideDisplayTests: XCTestCase {
    func testRideSummaryPreservesMissingHeartRateAndPower() {
        let summary = ActivitySummary(id: 7, startTime: nil, durationS: 3661,
                                      distanceM: 1234.5, avgPower: nil, avgHr: nil,
                                      np: nil, intensityFactor: nil, tss: nil, rpe: nil)
        let item = CloudItem(id: "activity-7", kind: .activity, revision: 1,
                             deleted: false, payload: .activity(summary))
        let ride = RideSummary(item: item)
        XCTAssertEqual(ride?.activityID, 7)
        XCTAssertNil(ride?.summary.avgHr)
        XCTAssertNil(ride?.summary.avgPower)
        XCTAssertEqual(ride?.startedAt, "")
    }

    func testFormattingMatchesDesktopDurationRoundingAndPadding() {
        // Desktop formats durations in wattracker/races.py:627-637.
        XCTAssertEqual(RideFormatting.duration(309), "05:09")
        XCTAssertEqual(RideFormatting.duration(3599.5), "1:00:00")
        XCTAssertEqual(RideFormatting.duration(3600.5), "1:00:00")
        XCTAssertEqual(RideFormatting.duration(3601), "1:00:01")
    }

    func testFormattingHandlesDistanceAndMissingValues() {
        // The desktop detail card divides meters by 1,000 and formats one
        // decimal place in wattracker/web/templates/activity_detail.html:13.
        XCTAssertEqual(RideFormatting.distance(12345), "12.3 km")
        XCTAssertEqual(RideFormatting.distance(nil), "—")
        XCTAssertEqual(RideFormatting.watts(0), "0 W")
        XCTAssertEqual(RideFormatting.watts(nil), "—")
    }

    func testZoneDurationUsesZoneFormatterNotRideCardPadding() {
        let row = ZoneRow(id: "power-1", label: "Z1", seconds: 309, percent: 100)
        // Desktop zone rows use wattracker/analysis/zones.py:55-59.
        XCTAssertEqual(ZoneFormatting.duration(row.seconds), "5:09")
        XCTAssertEqual(row.durationText, "5:09")
        XCTAssertEqual(RideFormatting.duration(row.seconds), "05:09")

        // Desktop rounds half to even: `int(round(seconds))` in Python 3.
        XCTAssertEqual(ZoneFormatting.duration(2.5), "0:02")
        XCTAssertEqual(ZoneFormatting.duration(0.5), "0:00")
        XCTAssertEqual(ZoneFormatting.duration(59.5), "1:00")
        XCTAssertEqual(ZoneFormatting.duration(3725), "1:02:05")
    }

    func testZoneDurationPrefersPayloadStringAndFallsBackWhenMissing() throws {
        let zones: JSONValue = .object([
            "power": .object(["zones": .array([
                .object([
                    "seconds": .number(2.5),
                    "duration": .string("0:03"),
                    "percent": .number(50)
                ]),
                .object(["seconds": .number(2.5), "percent": .number(50)])
            ])])
        ])

        let rows = try XCTUnwrap(ZoneGroup.extract(from: zones).first?.rows)
        // The server's duration comes from the unrounded sample; use it when
        // present, but keep the local half-to-even formatter as the fallback.
        XCTAssertEqual(rows.map(\.durationText), ["0:03", "0:02"])
        XCTAssertEqual(ZoneFormatting.duration(rows[0].seconds), "0:02")
    }

    func testAllZeroPowerZonesKeepEveryRow() throws {
        let values: [JSONValue] = (1...7).map { zone in
            .object(["label": .string("Z\(zone)"), "seconds": .number(0),
                     "percent": .number(0)])
        }
        let groups = ZoneGroup.extract(from: .object([
            "power": .object(["zones": .array(values)])
        ]))
        XCTAssertEqual(groups.count, 1)
        let rows = try XCTUnwrap(groups.first?.rows)
        XCTAssertEqual(rows.map(\.id), (0..<7).map { "power-\($0)" })
        XCTAssertEqual(rows.map(\.label), (1...7).map { "Z\($0)" })
        for row in rows {
            XCTAssertEqual(row.seconds, 0)
            XCTAssertEqual(row.durationText, "0:00")
            XCTAssertEqual(row.percent, 0)
            XCTAssertEqual(ZoneStyle.barFraction(percent: row.percent), 0)
        }
    }

    func testHeartRateKeepsFiveZonesWhenOnlyZoneTwoIsReached() throws {
        let values: [JSONValue] = (1...5).map { zone in
            .object(["label": .string("Z\(zone)"),
                     "seconds": .number(zone == 2 ? 60 : 0),
                     "percent": .number(zone == 2 ? 100 : 0)])
        }
        let groups = ZoneGroup.extract(from: .object([
            "heart_rate": .object(["zones": .array(values)])
        ]))
        let rows = try XCTUnwrap(groups.first?.rows)
        XCTAssertEqual(rows.map(\.label), (1...5).map { "Z\($0)" })
        XCTAssertEqual(rows.map(\.seconds), [0, 60, 0, 0, 0])
        XCTAssertEqual(rows.map(\.percent), [0, 100, 0, 0, 0])
    }

    func testEmptyZoneArraysDoNotInventGroups() {
        XCTAssertTrue(ZoneGroup.extract(from: .object([
            "power": .object(["zones": .array([])]),
            "heart_rate": .object(["zones": .array([])])
        ])).isEmpty)
    }

    func testZoneTimesDropMissingOrNonNumericAndClampInvalidToZero() throws {
        let values: [JSONValue] = [
            .object(["label": .string("missing")]),
            .object(["seconds": .string("0")]),
            .object(["seconds": .number(-1)]),
            .object(["seconds": .number(.nan)]),
            .object(["seconds": .number(.infinity)]),
            .object(["seconds": .number(-.infinity)])
        ]
        let groups = ZoneGroup.extract(from: .object([
            "power": .object(["zones": .array(values)])
        ]))
        let rows = try XCTUnwrap(groups.first?.rows)
        XCTAssertEqual(rows.map(\.id), ["power-2", "power-3", "power-4", "power-5"])
        XCTAssertEqual(rows.map(\.seconds), [0, 0, 0, 0])
        XCTAssertEqual(rows.map(\.durationText), ["0:00", "0:00", "0:00", "0:00"])
    }

    func testZoneBarFractionClampsAndTreatsMissingAsZero() {
        XCTAssertEqual(ZoneStyle.barFraction(percent: 45), 0.45, accuracy: 1e-9)
        XCTAssertEqual(ZoneStyle.barFraction(percent: 100), 1)
        XCTAssertEqual(ZoneStyle.barFraction(percent: 0), 0)
        XCTAssertEqual(ZoneStyle.barFraction(percent: 140), 1)
        XCTAssertEqual(ZoneStyle.barFraction(percent: -5), 0)
        XCTAssertEqual(ZoneStyle.barFraction(percent: nil), 0)
        XCTAssertEqual(ZoneStyle.barFraction(percent: .nan), 0)
        XCTAssertEqual(ZoneStyle.barFraction(percent: .infinity), 0)
    }

    func testStreamsDropGapsAndUseTimeChannelWhenPresent() {
        let channels = ActivityStreams.Channels(
            time: nil, power: [0, nil, .infinity],
            heartrate: [nil, nil], cadence: [nil, nil], altitude: nil
        )
        let series = StreamSeries.all(in: ActivityStreams(streams: channels))
        XCTAssertEqual(series.count, 1)
        XCTAssertEqual(series[0].id, "power")
        XCTAssertEqual(series[0].points.map(\.time), [0])
        XCTAssertEqual(series[0].points.map(\.value), [0])
        // Equivalent to the desktop `have` map in wattracker/analysis/pipeline.py:315-316:
        // a channel with no finite sample is not rendered.
        XCTAssertFalse(series.contains { $0.id == "heart-rate" })
        XCTAssertFalse(series.contains { $0.id == "cadence" })
        XCTAssertTrue(StreamSeries.all(in: ActivityStreams(streams: .init(
            time: nil, power: nil, heartrate: nil, cadence: nil, altitude: nil))).isEmpty)

        let timedChannels = ActivityStreams.Channels(
            time: [12.5, 18.25, 24.75], power: [100, nil, 300],
            heartrate: nil, cadence: nil, altitude: nil
        )
        let timedSeries = StreamSeries.all(in: ActivityStreams(streams: timedChannels))
        XCTAssertEqual(timedSeries[0].points.map(\.time), [12.5, 24.75])
        XCTAssertEqual(timedSeries[0].points.map(\.value), [100, 300])
    }

    func testStreamSeriesPreservesActivityChartOrderAndPalette() {
        let channels = ActivityStreams.Channels(
            time: [0, 1],
            power: [100, 101],
            heartrate: [140, 141],
            cadence: [88, 89],
            altitude: nil
        )
        let series = StreamSeries.all(in: ActivityStreams(streams: channels))

        XCTAssertEqual(series.map(\.id), ["power", "heart-rate", "cadence"])
        XCTAssertEqual(
            series.map(\.title),
            ["Power (W)", "Heart rate (bpm)", "Cadence (rpm)"]
        )
        XCTAssertEqual(series.map(\.color), [Palette.sPower, Palette.sHR, Palette.sCadence])
    }

    func testCombinedChartUsesSharedAxesAndLayersAltitudeBehind() {
        let channels = ActivityStreams.Channels(
            time: [0, 60, 120], power: [0, 100, 200], heartrate: [100, 150, 200],
            cadence: [50, 60, 70], altitude: [50, 60, 70]
        )
        let combined = CombinedChartSeries.build(from: ActivityStreams(streams: channels))
        XCTAssertEqual(combined.map(\.id), ["altitude", "power", "heart-rate", "cadence"])
        XCTAssertTrue(combined[0].isBackground)
        XCTAssertEqual(combined[0].points.map(\.scaled), [0, 0.5, 1])   // auto min...max
        XCTAssertEqual(combined[1].points.map(\.scaled), [0, 0.5, 1])   // power axis 0...200
        // HR and cadence share one 0...200 scale, so cadence stays low.
        XCTAssertEqual(combined[2].points.map(\.scaled), [0.5, 0.75, 1])
        XCTAssertEqual(combined[3].points.map(\.scaled), [0.25, 0.3, 0.35])
        XCTAssertEqual(combined[1].points.map(\.minutes), [0, 1, 2])
        let all = StreamSeries.all(in: ActivityStreams(streams: channels))
        XCTAssertEqual(CombinedChartSeries.axis(.power, in: all)?.title, "W")
        XCTAssertEqual(CombinedChartSeries.axis(.shared, in: all)?.title, "bpm / rpm")
        XCTAssertEqual(CombinedChartSeries.axis(.shared, in: all)?.upper, 200)
        XCTAssertEqual(CombinedChartSeries.axis(.shared, in: all)?.scaledTicks.last, 1)
    }

    /// Regression: the cloud time channel is all nil, so x fell back to the
    /// downsampled point index / 60 and an 86-minute ride read 0...25.
    func testEightySixMinuteRideSpansTrueMinutesWithoutTimeChannel() {
        let n = 1_500, duration = 86.0 * 60
        let ramp = (0..<n).map { Double($0 % 300) }
        let channels = ActivityStreams.Channels(
            time: Array(repeating: nil, count: n), power: ramp, heartrate: ramp,
            cadence: nil, altitude: nil)
        let payload = ActivityStreams(streams: channels)
        let series = CombinedChartSeries.build(from: payload, durationSeconds: duration)
        let xs = series[0].points.map(\.minutes)
        XCTAssertEqual(xs.first ?? -1, 0, accuracy: 1e-9)
        XCTAssertEqual(xs.last ?? -1, 86, accuracy: 1e-9)
        XCTAssertEqual(CombinedChartSeries.extent(series), 86, accuracy: 1e-9)
        XCTAssertEqual(ChartTicks.minutes(upTo: 86), [0, 15, 30, 45, 60, 75])
        // 1 Hz, un-downsampled samples agree with the 1 Hz fallback.
        let hz = ActivityStreams(streams: .init(
            time: nil, power: Array(repeating: 100, count: 5_161), heartrate: nil,
            cadence: nil, altitude: nil))
        XCTAssertEqual(CombinedChartSeries.extent(CombinedChartSeries.build(from: hz)), 5_160.0 / 60, accuracy: 1e-9)
        XCTAssertEqual(CombinedChartSeries.extent(CombinedChartSeries.build(from: hz, durationSeconds: 5_160)), 86, accuracy: 1e-9)
    }

    func testChartAxisEdgeCases() {
        XCTAssertEqual(ChartTicks.nice(lower: 0, upper: 312, target: 5).ticks, [0, 100, 200, 300, 400])
        XCTAssertGreaterThan(ChartTicks.nice(lower: 0, upper: 0, target: 5).upper, 0)
        let flat = ChartAxis.zeroBased(for: [0, 0], title: "W")
        XCTAssertGreaterThan(flat.upper, flat.lower)
        let neg = ChartAxis.zeroBased(for: [-20, 100], title: "W")
        XCTAssertLessThanOrEqual(neg.lower, -20)
        XCTAssertGreaterThanOrEqual(neg.upper, 100)
        // Single sample: no divide-by-zero, finite output.
        let one = ActivityStreams(streams: .init(
            time: nil, power: [150], heartrate: nil, cadence: nil, altitude: [10]))
        let built = CombinedChartSeries.build(from: one, durationSeconds: 3_600)
        XCTAssertTrue(built.flatMap(\.points).allSatisfy { $0.scaled.isFinite && $0.minutes.isFinite })
        XCTAssertEqual(ChartTicks.minutes(upTo: 0), [0])
    }

    func testZoneGroupsPreservePositiveRowsLabelsAndPercentages() {
        let zones: JSONValue = .object([
            "power": .object(["zones": .array([
                .object(["label": .string("Recovery"), "seconds": .number(61), "percent": .number(10.25)]),
                .object(["seconds": .number(539), "percent": .number(89.75)]),
                .object(["label": .string("empty"), "seconds": .number(0), "percent": .number(0)])
            ])]),
            "heart_rate": .object(["zones": .array([
                .object(["seconds": .number(600), "percent": .number(100)])
            ])])
        ])
        let groups = ZoneGroup.extract(from: zones)
        XCTAssertEqual(groups.map(\.id), ["power", "heart_rate"])
        XCTAssertEqual(groups[0].rows.map(\.seconds), [61, 539, 0])
        XCTAssertEqual(groups[0].rows.map(\.label), ["Recovery", "Z2", "empty"])
        XCTAssertEqual(groups[0].rows.map(\.percent), [10.25, 89.75, 0])
        XCTAssertEqual(groups[1].rows.map(\.seconds), [600])
        XCTAssertEqual(groups[1].rows.map(\.label), ["Z1"])
        XCTAssertEqual(groups[1].rows.map(\.percent), [100])
        XCTAssertTrue(ZoneGroup.extract(from: nil).isEmpty)
    }

    func testStreamSelectionNearestSample() {
        let xs = [0.0, 10, 20]
        XCTAssertEqual(StreamSelection.nearestIndex(xs: xs, at: 10), 1)
        XCTAssertEqual(StreamSelection.nearestIndex(xs: xs, at: 17), 2)
        XCTAssertEqual(StreamSelection.nearestIndex(xs: xs, at: 15), 1)
        XCTAssertEqual(StreamSelection.nearestIndex(xs: xs, at: -1), 0)
        XCTAssertEqual(StreamSelection.nearestIndex(xs: xs, at: 30), 2)
        XCTAssertEqual(StreamSelection.nearestIndex(xs: [4], at: 30), 0)
        XCTAssertNil(StreamSelection.nearestIndex(xs: [], at: 0))
    }

    func testStreamReadoutUsesRawValuesAndClock() throws {
        let payload = ActivityStreams(streams: .init(
            time: [1_825, 3_723], power: [245, 400], heartrate: [152, 160],
            cadence: [88, 90], altitude: [1_000, 1_100]))
        let series = CombinedChartSeries.build(from: payload)
        XCTAssertNotEqual(series.first { $0.id == "power" }?.points[0].scaled, 245)
        XCTAssertEqual(try XCTUnwrap(StreamReadout(series: series, index: 0, hidden: [])).text,
                       "30:25 · 245 W · 88 rpm · 152 bpm")
        XCTAssertEqual(try XCTUnwrap(StreamReadout(series: series, index: 1, hidden: [])).text,
                       "1:02:03 · 400 W · 90 rpm · 160 bpm")
        XCTAssertNil(StreamReadout(series: series, index: 2, hidden: []))
    }

    func testStreamReadoutGapsHiddenChannelsAndSharedFallbackClock() throws {
        let payload = ActivityStreams(streams: .init(
            time: [nil, nil, nil], power: [100, nil, 300], heartrate: [140, 150, 160],
            cadence: nil, altitude: [50, 60, 70]))
        let series = CombinedChartSeries.build(from: payload, durationSeconds: 3_600)
        let xs = StreamSelection.xs(in: series)
        XCTAssertEqual(xs, [0, 30, 60])
        let index = try XCTUnwrap(StreamSelection.nearestIndex(xs: xs, at: 30.1))
        let readout = try XCTUnwrap(StreamReadout(series: series, index: index, hidden: []))
        XCTAssertEqual(readout.minutes, series.first { $0.id == "heart-rate" }?.points[1].minutes)
        XCTAssertEqual(readout.text, "30:00 · — W · — rpm · 150 bpm")
        XCTAssertEqual(try XCTUnwrap(StreamReadout(series: series, index: 2, hidden: ["power", "cadence"])).text,
                       "1:00:00 · 160 bpm")
        XCTAssertEqual(try XCTUnwrap(StreamReadout(series: series, index: 0,
                                                 hidden: ["power", "cadence", "heart-rate", "altitude"])).text,
                       "0:00")
    }

    func testStreamDragClampsButOutsideTapClears() {
        let frame = CGRect(x: 20, y: 10, width: 100, height: 50)
        XCTAssertEqual(StreamSelection.plotX(at: CGPoint(x: 5, y: 30), frame: frame, dragging: true), 0)
        XCTAssertEqual(StreamSelection.plotX(at: CGPoint(x: 140, y: 30), frame: frame, dragging: true), 100)
        XCTAssertEqual(StreamSelection.plotX(at: CGPoint(x: 70, y: -50), frame: frame, dragging: true), 50)
        XCTAssertEqual(StreamSelection.plotX(at: CGPoint(x: 70, y: 100), frame: frame, dragging: true), 50)
        XCTAssertNil(StreamSelection.plotX(at: CGPoint(x: 5, y: 30), frame: frame, dragging: false))
        XCTAssertNil(StreamSelection.plotX(at: CGPoint(x: 70, y: 100), frame: frame, dragging: false))
        XCTAssertEqual(StreamSelection.plotX(at: CGPoint(x: 70, y: 30), frame: frame, dragging: false), 50)
    }

    func testStreamReadoutRoundsFallbackTimeAndRawValues() throws {
        let payload = ActivityStreams(streams: .init(
            time: [nil, nil, nil], power: [100, 245.6, 300], heartrate: nil,
            cadence: nil, altitude: nil))
        let series = CombinedChartSeries.build(from: payload, durationSeconds: 3_649.1)
        let readout = try XCTUnwrap(StreamReadout(series: series, index: 1, hidden: []))
        XCTAssertEqual(readout.minutes * 60, 1_824.55, accuracy: 1e-9)
        XCTAssertEqual(readout.text, "30:25 · 246 W · — rpm · — bpm")
    }

    func testStreamSelectionUnionsEverySeriesSample() throws {
        let payload = ActivityStreams(streams: .init(
            time: [0, 60, 120], power: [100, 245, 300], heartrate: nil,
            cadence: nil, altitude: [50, nil, 70]))
        let series = CombinedChartSeries.build(from: payload)
        XCTAssertEqual(series.first?.id, "altitude")
        XCTAssertEqual(series.first?.points.map(\.minutes), [0, 2])
        XCTAssertEqual(StreamSelection.xs(in: series), [0, 1, 2])
        let index = try XCTUnwrap(StreamSelection.nearestIndex(xs: StreamSelection.xs(in: series), at: 1))
        XCTAssertEqual(try XCTUnwrap(StreamReadout(series: series, index: index, hidden: [])).text,
                       "1:00 · 245 W · — rpm · — bpm")
    }

}

private extension StreamReadout {
    init?(series: [CombinedChartSeries], index: Int, hidden: Set<String>) {
        self.init(series: series, xs: StreamSelection.xs(in: series), index: index, hidden: hidden)
    }
}

/// The ride chart works its series out once per stream load, and selecting a
/// sample does not rebuild it (#582).
@MainActor
final class StreamChartDataTests: XCTestCase {
    private static func streams(_ count: Int, power: Double = 150) -> ActivityStreams {
        let ramp = (0..<count).map { Double($0 % 300) }
        return ActivityStreams(streams: .init(
            time: nil, power: ramp.map { $0 + power }, heartrate: ramp.map { 100 + $0 / 10 },
            cadence: nil, altitude: ramp.map { 300 - $0 }))
    }

    func testChartDataMatchesItsParts() throws {
        for (streams, duration) in [
            (Self.streams(1_500), 5_160.0 as Double?), (Self.streams(1), nil),
            (ActivityStreams(streams: .init(
                time: [0, 60, 180], power: nil, heartrate: nil, cadence: [nil, 80, 90], altitude: nil)), 200),
        ] {
            let data = StreamChartData(streams: streams, durationSeconds: duration)
            let series = CombinedChartSeries.build(from: streams, durationSeconds: duration)
            let all = StreamSeries.all(in: streams)
            XCTAssertEqual(data.series.map(\.id), series.map(\.id))
            XCTAssertEqual(data.series.map { $0.points.map(\.minutes) }, series.map { $0.points.map(\.minutes) })
            XCTAssertEqual(data.series.map { $0.points.map(\.scaled) }, series.map { $0.points.map(\.scaled) })
            XCTAssertEqual(data.powerAxis, CombinedChartSeries.axis(.power, in: all))
            XCTAssertEqual(data.sharedAxis, CombinedChartSeries.axis(.shared, in: all))
            XCTAssertEqual(data.xEnd, max(CombinedChartSeries.extent(series), 1.0 / 60))
            XCTAssertEqual(data.xTicks, ChartTicks.minutes(upTo: CombinedChartSeries.extent(series)))
            XCTAssertEqual(data.xs, StreamSelection.xs(in: series))
            XCTAssertNil(data.readout(at: nil, hidden: []))
            let last = data.xs.count - 1
            XCTAssertEqual(data.readout(at: data.xs[last] + 9, hidden: ["cadence"])?.text,
                           StreamReadout(series: series, index: last, hidden: ["cadence"])?.text)
        }
    }

    func testChartDataIsBuiltAgainOnlyForOtherStreamsOrDuration() {
        let cache = StreamChartCache()
        let first = cache.data(for: Self.streams(100), durationSeconds: 600)
        XCTAssertTrue(cache.data(for: Self.streams(100), durationSeconds: 600) === first)
        let longer = cache.data(for: Self.streams(100), durationSeconds: 900)
        XCTAssertFalse(longer === first)
        XCTAssertEqual(longer.xEnd, 15, accuracy: 1e-9)
        let other = cache.data(for: Self.streams(100, power: 200), durationSeconds: 900)
        XCTAssertFalse(other === longer)
        XCTAssertEqual(other.series.first { $0.id == "power" }?.points.first?.value, 200)
    }

    /// The chart asks the cache for its data each time it is built.
    private final class CountingCache: StreamChartCache {
        var builds = 0
        override func data(for streams: ActivityStreams, durationSeconds: Double?) -> StreamChartData {
            builds += 1
            return super.data(for: streams, durationSeconds: durationSeconds)
        }
    }

    func testSelectingASampleDoesNotRebuildTheChart() {
        let cache = CountingCache()
        let selection = StreamSelectionState()
        func chart(_ duration: Double) -> StreamCharts {
            StreamCharts(streams: Self.streams(300), durationSeconds: duration,
                         selection: selection, cache: cache)
        }
        let host = UIHostingController(rootView: chart(3_600))
        let window = UIWindow(frame: CGRect(x: 0, y: 0, width: 390, height: 600))
        window.rootViewController = host
        window.isHidden = false
        func settle() {
            window.layoutIfNeeded()
            RunLoop.main.run(until: Date().addingTimeInterval(0.2))
            window.layoutIfNeeded()
        }
        settle()
        XCTAssertGreaterThan(cache.builds, 0)

        cache.builds = 0
        for minutes in stride(from: 1.0, through: 50, by: 7) {
            selection.minutes = minutes
            settle()
        }
        XCTAssertEqual(cache.builds, 0)

        // The same host does rebuild, and drops the selection, for a new ride.
        host.rootView = chart(1_800)
        settle()
        XCTAssertGreaterThan(cache.builds, 0)
        XCTAssertNil(selection.minutes)
    }

    /// The other half: what does follow the selection is redrawn by it.
    func testTheReadoutFollowsTheSelection() {
        let data = StreamChartData(streams: Self.streams(300), durationSeconds: 3_600)
        let selection = StreamSelectionState()
        let changed = expectation(description: "the readout reads the selection")
        withObservationTracking {
            _ = StreamSelectionReadout(data: data, hidden: [], selection: selection, frame: .zero).body
        } onChange: {
            changed.fulfill()
        }
        selection.minutes = 12
        wait(for: [changed], timeout: 0)
    }
}

/// Ride start times as the server publishes them: naive strings meaning UTC,
/// with Python's microseconds when there are any (#585).
final class PublishedTimeTests: XCTestCase {
    private let newYork = TimeZone(identifier: "America/New_York")!
    private let tokyo = TimeZone(identifier: "Asia/Tokyo")!

    /// 2026-01-02 18:04:00 UTC.
    private let sixOhFour = Date(timeIntervalSince1970: 1_767_377_040)

    /// The text in `zone`, with the narrow no-break space before AM/PM as a
    /// plain one.
    private func text(_ value: String?, _ zone: TimeZone) -> String? {
        PublishedTime.text(
            value, timeZone: zone, calendar: Calendar(identifier: .gregorian),
            locale: Locale(identifier: "en_US")
        )?.replacingOccurrences(of: "\u{202F}", with: " ")
    }

    func testANaiveStampIsReadAsUTC() {
        XCTAssertEqual(PublishedTime.instant("2026-01-02T18:04:00"), sixOhFour)
        XCTAssertEqual(PublishedTime.instant("2026-01-02T18:04"), sixOhFour)
        XCTAssertEqual(text("2026-01-02T18:04:00", newYork), "Jan 2, 2026 at 1:04 PM")
        XCTAssertEqual(text("2026-01-02T18:04:00", .gmt), "Jan 2, 2026 at 6:04 PM")
        XCTAssertEqual(text("2026-01-02T18:04:00", tokyo), "Jan 3, 2026 at 3:04 AM")
    }

    func testAnEveningRideKeepsItsLocalDate() {
        for value in ["2026-01-03T01:30:00", "2026-01-03T01:30:00.123456", "2026-01-03T01:30:00Z"] {
            XCTAssertEqual(text(value, newYork), "Jan 2, 2026 at 8:30 PM", value)
        }
        XCTAssertEqual(text("2026-01-01T03:00:00", newYork), "Dec 31, 2025 at 10:00 PM")
    }

    func testEachSideOfADaylightSavingChangeHasItsOwnOffset() {
        XCTAssertEqual(text("2026-03-08T06:59:00", newYork), "Mar 8, 2026 at 1:59 AM")
        XCTAssertEqual(text("2026-03-08T07:00:00", newYork), "Mar 8, 2026 at 3:00 AM")
        XCTAssertEqual(text("2026-11-01T05:30:00", newYork), "Nov 1, 2026 at 1:30 AM")
        XCTAssertEqual(text("2026-11-01T06:30:00", newYork), "Nov 1, 2026 at 1:30 AM")
        XCTAssertEqual(text("2026-11-01T07:30:00", newYork), "Nov 1, 2026 at 2:30 AM")
    }

    func testAFractionOfAnyWidthIsAFractionOfASecond() throws {
        for (fraction, seconds) in [
            ("", 0), (".1", 0.1), (".123", 0.123), (".123456", 0.123456), (".999999999", 0.999999999),
        ] {
            for suffix in ["", "Z", "+00:00"] {
                let value = "2026-01-02T18:04:00" + fraction + suffix
                let instant = try XCTUnwrap(PublishedTime.instant(value), value)
                XCTAssertEqual(instant.timeIntervalSince(sixOhFour), seconds, accuracy: 1e-5, value)
            }
        }
    }

    func testAnOffsetIsReadAtItsOffset() {
        for value in [
            "2026-01-02T18:04:00Z", "2026-01-02T13:04:00-05:00", "2026-01-03T03:04:00+09:00",
            "2026-01-02T23:34:00+05:30",
        ] {
            XCTAssertEqual(PublishedTime.instant(value), sixOhFour, value)
        }
    }

    /// The same strings `PublishedTimeTest.kt` refuses, and a few more.
    func testNothingIsGuessedAt() {
        for value in [
            "", "   ", "2026-01-02", "2024-05-10T18:04:00+0200", "2024-05-10T18:04:00Garbage",
            "10/05/2024 18:04", "2024-13-45", "2026-02-30T10:00:00", "2026-01-02T24:00:00",
            "2026-01-02T18:60:00", "2026-01-02T18:04:60", "2026-01-02T18:04:00+19:00",
            "2026-01-02T18:04:00+01:60", "2026-01-02 18:04:00", "2026-01-02T18:04:00\n",
            "2026-01-02T18:04:00.1234567890", "٢٠٢٦-٠١-٠٢T18:04:00",
        ] {
            XCTAssertNil(PublishedTime.instant(value), "\"\(value)\"")
        }
        XCTAssertNil(PublishedTime.instant(nil))
    }

    /// The Activities list and detail, the dashboard's Recent rides and the
    /// calendar all show the same local time.
    func testEveryScreenShowsTheSameLocalTime() throws {
        let value = "2026-01-03T01:30:00.123456"
        for zone in [newYork, .gmt, tokyo] {
            let shown = try XCTUnwrap(PublishedTime.text(value, timeZone: zone))
            let summary = ActivitySummary(
                id: 1, startTime: value, durationS: nil, distanceM: nil, avgPower: nil,
                avgHr: nil, np: nil, intensityFactor: nil, tss: nil, rpe: nil
            )
            XCTAssertEqual(RideFormatting.date(value, timeZone: zone), shown)
            XCTAssertEqual(RecentRideLine(summary, timeZone: zone).date, shown)
            XCTAssertEqual(CalendarJSON.displayDateTime(value, timeZone: zone), shown)
        }
        XCTAssertNotEqual(
            RideFormatting.date(value, timeZone: newYork), RideFormatting.date(value, timeZone: tokyo)
        )
    }

    /// What is not a timestamp is shown as it always was, and a bare date is
    /// never moved by the zone.
    func testFallbacksAreUnchanged() {
        for zone in [newYork, .gmt, tokyo] {
            XCTAssertEqual(RideFormatting.date(nil, timeZone: zone), "Unknown date")
            XCTAssertEqual(RideFormatting.date("not aTime", timeZone: zone), "not a ime")
            XCTAssertEqual(RideFormatting.date("2026-01-05", timeZone: zone), "2026-01-05")
            XCTAssertEqual(CalendarJSON.displayDateTime("someTime", timeZone: zone), "someTime")
            XCTAssertEqual(
                CalendarJSON.displayDateTime("2026-01-05", timeZone: zone),
                CalendarJSON.displayDate("2026-01-05")
            )
        }
    }
}
