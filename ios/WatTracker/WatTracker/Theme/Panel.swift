import Observation
import SwiftUI

/// The panel: a borderless raised container on the app background.
///
/// The SwiftUI equivalent of the web app's `.card` rule, and the only place
/// its radius, padding and shadow are specified. The edge comes from the fill,
/// a soft shadow and a one-point highlight along the top, not from a border.
struct Panel<Content: View>: View {
    private let tint: Color?
    private let content: Content

    /// `tint` turns the panel into a status banner: a wash of the colour and a
    /// bar down the leading edge.
    init(tint: Color? = nil, @ViewBuilder content: () -> Content) {
        self.tint = tint
        self.content = content()
    }

    var body: some View {
        content
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(Spacing.sp4)
            .background {
                PanelSurface(tint: tint)
            }
    }
}

/// The fill, highlight and shadow behind a `Panel`.
struct PanelSurface: View {
    var tint: Color?
    var fill: Color = Palette.panel

    private let shape = RoundedRectangle(cornerRadius: Radius.xl)

    var body: some View {
        shape
            .fill(fill)
            .overlay {
                if let tint {
                    shape
                        .fill(tint.opacity(0.12))
                        .overlay(alignment: .leading) {
                            Rectangle().fill(tint).frame(width: 4)
                        }
                        .clipShape(shape)
                }
            }
            .overlay {
                shape.strokeBorder(
                    LinearGradient(
                        colors: [Palette.topHighlight, .clear],
                        startPoint: .top, endPoint: .center
                    ),
                    lineWidth: 1
                )
            }
            // CSS gives the blur's full width, SwiftUI its radius.
            .shadow(color: Palette.shadow, radius: 12, y: 8)
    }
}

/// The common frame every screen sits in: a title, then content, on `bg`.
///
/// The title is rendered here rather than with `.navigationTitle` because only
/// the iPad path has a navigation bar to put it in. On the iPhone rail path
/// there is no bar at all -- deliberately, since a navigation bar would cost
/// another ~44pt of the scarce vertical axis for a string the rail already
/// shows as the selected item. Rendering it in the content keeps both idioms
/// showing the same thing without a bar.
struct ScreenScaffold<Content: View>: View {
    @Environment(SessionGate.self) private var gate
    let title: String
    let subtitle: String
    private let content: Content

    init(title: String, subtitle: String, @ViewBuilder content: () -> Content) {
        self.title = title
        self.subtitle = subtitle
        self.content = content()
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: Spacing.sp4) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(title)
                        .heading(.xl, .extrabold)
                    HStack(alignment: .firstTextBaseline) {
                        Text(subtitle)
                            .font(.manrope(.base))
                            .foregroundStyle(Palette.muted)
                        Spacer(minLength: 8)
                        if gate.phase == .paired {
                            Label(gate.backend.title, systemImage: "arrow.triangle.2.circlepath")
                                .font(.manrope(.xs, .semibold))
                                .foregroundStyle(Palette.muted)
                        }
                    }
                }
                content
            }
            .padding(Spacing.sp4)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .background(Palette.bg)
    }
}

/// Whether a read has been in flight long enough to be the cloud waking up.
///
/// The cloud read app scales to zero, so the first read after an idle spell
/// can take most of a minute. Past `threshold` a screen says so, calmly,
/// rather than leaving a spinner that looks stuck -- and keeps whatever cached
/// data it already has on screen underneath. Only for a session that can be
/// asleep (`ReadSession.mayBeWaking`); the desktop is never "waking".
@MainActor
@Observable
final class CloudWakeNotice {
    static let threshold: Duration = .seconds(5)

    private(set) var isShowing = false
    @ObservationIgnored private var active = 0
    @ObservationIgnored private var timer: Task<Void, Never>?

    /// Run `read`, showing the notice if it is still running after
    /// `threshold`. Overlapping reads keep it up until the last one ends.
    func during<T>(
        _ session: any ReadSession, _ read: () async throws -> T
    ) async rethrows -> T {
        guard session.mayBeWaking else { return try await read() }
        active += 1
        if timer == nil {
            timer = Task { [weak self] in
                try? await Task.sleep(for: Self.threshold)
                guard !Task.isCancelled, let self, self.active > 0 else { return }
                self.isShowing = true
            }
        }
        defer {
            active -= 1
            if active == 0 {
                timer?.cancel()
                timer = nil
                isShowing = false
            }
        }
        return try await read()
    }
}

/// What a screen shows while `CloudWakeNotice` is up.
struct CloudWakingPanel: View {
    /// Whether cached data is on screen below this.
    let showingCache: Bool

    var body: some View {
        StatusPanel(
            symbol: "cloud",
            title: "Waking up the cloud…",
            message: showingCache
                ? "It sleeps when idle and can take up to a minute. "
                    + "Showing your last sync meanwhile."
                : "It sleeps when idle and can take up to a minute.",
            showsProgress: true
        )
        .accessibilityElement(children: .combine)
    }
}
