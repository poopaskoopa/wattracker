import SwiftUI

// The controls and small surfaces every screen shares. Each is the SwiftUI
// form of a component in `wattracker/web/static/style.css`; a screen should
// reach for one of these before styling anything itself.

// MARK: - Buttons

/// A pill button. Primary is the accent, secondary a raised surface,
/// destructive the danger fill.
struct PillButtonStyle: ButtonStyle {
    enum Kind { case primary, secondary, destructive }

    var kind: Kind = .primary

    func makeBody(configuration: Configuration) -> some View {
        PillButton(kind: kind, configuration: configuration)
    }

    private struct PillButton: View {
        let kind: Kind
        let configuration: Configuration
        @Environment(\.isEnabled) private var isEnabled

        var body: some View {
            configuration.label
                .font(.manrope(.base, .bold))
                .foregroundStyle(ink)
                .padding(.horizontal, 18)
                .padding(.vertical, Spacing.sp2)
                .frame(minWidth: Spacing.touchTarget, minHeight: Spacing.touchTarget)
                .background(fill, in: .capsule)
                .contentShape(.capsule)
                .brightness(configuration.isPressed ? -0.05 : 0)
                .opacity(isEnabled ? 1 : 0.45)
        }

        private var fill: Color {
            switch kind {
            case .primary: Palette.accent
            case .secondary: Palette.surface3
            case .destructive: Palette.dangerFill
            }
        }

        private var ink: Color {
            switch kind {
            case .primary: Palette.onAccent
            case .secondary: Palette.text
            case .destructive: Palette.onDanger
            }
        }
    }
}

extension ButtonStyle where Self == PillButtonStyle {
    static var pill: PillButtonStyle { .init() }
    static var pillSecondary: PillButtonStyle { .init(kind: .secondary) }
    static var pillDestructive: PillButtonStyle { .init(kind: .destructive) }
}

// MARK: - Segmented control

/// The desktop's range buttons: an inset track with the active choice filled
/// in the accent.
///
/// The control is drawn 34pt tall inside a 44pt row, so it looks like the
/// desktop's and is still a full touch target.
struct SegmentedPills<Value: Hashable>: View {
    let label: String
    let options: [Value]
    let title: (Value) -> String
    @Binding var selection: Value

    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        ViewThatFits(in: .horizontal) {
            row
            // Large accessibility sizes, or a narrow window.
            ScrollView(.horizontal, showsIndicators: false) { row }
        }
        .accessibilityElement(children: .contain)
        .accessibilityLabel(label)
    }

    private var row: some View {
        HStack(spacing: 2) {
            ForEach(options, id: \.self) { option in
                let isSelected = option == selection
                Button {
                    choose(option)
                } label: {
                    Text(title(option))
                        .font(.manrope(.sm, .semibold))
                        .lineLimit(1)
                        .fixedSize()
                        .foregroundStyle(isSelected ? Palette.onAccent : Palette.muted)
                        .padding(.horizontal, 14)
                        .padding(.vertical, 6)
                        .background(isSelected ? Palette.accent : .clear, in: .capsule)
                        .padding(3)
                        .frame(minHeight: Spacing.touchTarget)
                        .contentShape(.rect)
                }
                .buttonStyle(.plain)
                .accessibilityAddTraits(isSelected ? .isSelected : [])
            }
        }
        .background {
            Capsule().fill(Palette.surfaceInset).padding(.vertical, 5)
        }
        .animation(reduceMotion ? nil : .easeOut(duration: 0.14), value: selection)
    }

    /// Like a system picker, says nothing when the choice has not changed: a
    /// binding's setter may reload a whole backend.
    func choose(_ option: Value) {
        guard option != selection else { return }
        selection = option
    }
}

// MARK: - Chips and badges

/// One entry of a chart legend: a colour bar, a name and, where the chart has
/// one, the current value.
struct LegendChip: View {
    let title: String
    let color: Color
    var value: String?

    var body: some View {
        HStack(spacing: 7) {
            Capsule()
                .fill(color)
                .frame(width: 14, height: 3)
            Text(title)
                .font(.manrope(.xs, .semibold))
                .foregroundStyle(Palette.text)
            if let value {
                Text(value)
                    .font(.manrope(.xs, .bold))
                    .foregroundStyle(Palette.textBright)
            }
        }
        .lineLimit(1)
        .padding(.horizontal, Spacing.sp3)
        .padding(.vertical, 5)
        .background(Palette.surface2, in: .capsule)
        .accessibilityElement(children: .combine)
    }
}

/// A row of legend chips that wraps.
struct LegendRow<Content: View>: View {
    @ViewBuilder let content: Content

    var body: some View {
        WrappingRow(spacing: 6) { content }
    }
}

/// Lays children out left to right and starts a new line when one is full.
struct WrappingRow: Layout {
    var spacing: CGFloat = Spacing.sp2
    var lineSpacing: CGFloat?

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        arrange(subviews, width: proposal.width ?? .infinity).size
    }

    func placeSubviews(
        in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()
    ) {
        let origins = arrange(subviews, width: bounds.width).origins
        for (subview, origin) in zip(subviews, origins) {
            subview.place(
                at: CGPoint(x: bounds.minX + origin.x, y: bounds.minY + origin.y),
                proposal: ProposedViewSize(width: bounds.width, height: nil)
            )
        }
    }

    private func arrange(_ subviews: Subviews, width: CGFloat) -> (origins: [CGPoint], size: CGSize) {
        var origins: [CGPoint] = []
        var cursor = CGPoint.zero
        var lineHeight: CGFloat = 0
        var used: CGFloat = 0
        for subview in subviews {
            let size = subview.sizeThatFits(ProposedViewSize(width: width, height: nil))
            if cursor.x > 0, cursor.x + size.width > width {
                cursor = CGPoint(x: 0, y: cursor.y + lineHeight + (lineSpacing ?? spacing))
                lineHeight = 0
            }
            origins.append(cursor)
            cursor.x += size.width + spacing
            lineHeight = max(lineHeight, size.height)
            used = max(used, cursor.x - spacing)
        }
        return (origins, CGSize(width: used, height: cursor.y + lineHeight))
    }
}

/// A solid tag, such as a race priority or a status.
struct Badge: View {
    let text: String
    /// Small enough to sit beside a calendar day's number.
    var isCompact = false
    /// For free text, such as a race's name, that must be readable in full.
    var wraps = false
    var fill: Color = Palette.accent
    var ink: Color = Palette.onAccent

    var body: some View {
        Text(text)
            .font(.manrope(isCompact ? .tick : .xs, .bold))
            .foregroundStyle(ink)
            .lineLimit(wraps ? nil : 1)
            .multilineTextAlignment(.leading)
            .padding(.horizontal, isCompact ? 5 : Spacing.sp2)
            .padding(.vertical, isCompact ? 0 : 2)
            // A pill on one line; over several, a capsule would cut the corners.
            .background(fill, in: .rect(cornerRadius: Radius.md))
    }
}

/// The quiet accent pill that names a period next to a heading.
struct PeriodPill: View {
    let text: String

    var body: some View {
        Text(text)
            .font(.manrope(.xs, .semibold))
            .textCase(.uppercase)
            .tracking(TypeSize.xs.points * 0.04)
            .foregroundStyle(Palette.accent)
            .padding(.horizontal, 10)
            .padding(.vertical, 4)
            .background(Palette.surface2, in: .capsule)
    }
}

// MARK: - Tiles

/// A label over a large number.
struct StatTile: View {
    let title: String
    let value: String
    var detail: String?
    var valueColor: Color = Palette.textBright

    var body: some View {
        Panel {
            StatText(title: title, value: value, detail: detail, valueColor: valueColor)
        }
        .accessibilityElement(children: .combine)
    }
}

/// The text of a stat tile, for a tile that adds something of its own.
struct StatText: View {
    let title: String
    let value: String
    var detail: String?
    var valueColor: Color = Palette.textBright
    /// Held constant so a value that had to shrink does not shorten its tile.
    @ScaledMetric(relativeTo: .title) private var valueHeight: CGFloat = 34

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(title)
                .font(.manrope(.xs, .semibold))
                .foregroundStyle(Palette.muted)
                .lineLimit(1)
                .minimumScaleFactor(0.8)
            Text(value)
                .font(.manrope(.xl, .extrabold))
                .tracking(TypeSize.xl.points * -0.03)
                .foregroundStyle(valueColor)
                .lineLimit(1)
                .minimumScaleFactor(0.6)
                .frame(height: valueHeight)
            if let detail {
                Text(detail)
                    .font(.manrope(.xs, .medium))
                    .foregroundStyle(Palette.muted)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

/// The grid stat tiles sit in: as many equal columns as fit.
struct TileGrid<Content: View>: View {
    /// The narrowest a tile may be. It grows with the text, so a large size
    /// gets fewer, wider tiles rather than truncated ones.
    @ScaledMetric private var minimum: CGFloat
    private let content: Content

    init(minimum: CGFloat = 132, @ViewBuilder content: () -> Content) {
        _minimum = ScaledMetric(wrappedValue: minimum, relativeTo: .title)
        self.content = content()
    }

    var body: some View {
        LazyVGrid(
            columns: [GridItem(.adaptive(minimum: minimum), spacing: Spacing.sp3, alignment: .top)],
            alignment: .leading,
            spacing: Spacing.sp3
        ) { content }
    }
}

// MARK: - Fields

extension Optional where Wrapped == Text {
    /// Placeholder text. The system's own is too faint to read on an inset.
    static func fieldPrompt(_ text: String) -> Text? {
        Text(text).foregroundStyle(Palette.muted)
    }
}

extension View {
    /// An inset text field with the desktop's accent focus ring.
    func inputField() -> some View { modifier(InputField()) }
}

private struct InputField: ViewModifier {
    @FocusState private var isFocused: Bool

    func body(content: Content) -> some View {
        content
            .textFieldStyle(.plain)
            .font(.manrope(.md))
            .foregroundStyle(Palette.text)
            .focused($isFocused)
            .padding(.horizontal, Spacing.sp3)
            .padding(.vertical, Spacing.sp2)
            .frame(minHeight: Spacing.touchTarget)
            .background(Palette.surfaceInset, in: .rect(cornerRadius: Radius.md))
            .overlay {
                RoundedRectangle(cornerRadius: Radius.md)
                    .strokeBorder(isFocused ? Palette.accent : Palette.surfaceBorder, lineWidth: 1)
            }
            .overlay {
                if isFocused {
                    RoundedRectangle(cornerRadius: Radius.md + 3)
                        .strokeBorder(Palette.accent.opacity(0.22), lineWidth: 3)
                        .padding(-3)
                        .allowsHitTesting(false)
                }
            }
    }
}

// MARK: - Status

/// A state worth a sentence: loading, empty, failed, waking.
///
/// The icon in a tinted circle and the bold line beside it are the desktop's
/// status banner. An alert is tinted as well and carries the banner's left
/// bar; the quieter kinds are plain panels.
struct StatusPanel<Actions: View>: View {
    enum Level { case neutral, alert }

    let symbol: String
    let title: String
    var message: String?
    var level: Level = .neutral
    var showsProgress = false
    @ViewBuilder var actions: Actions

    private var color: Color { level == .alert ? Palette.alert : Palette.accent }

    var body: some View {
        Panel(tint: level == .alert ? color : nil) {
            HStack(alignment: message == nil ? .center : .top, spacing: Spacing.sp3) {
                Group {
                    if showsProgress {
                        ProgressView().tint(color)
                    } else {
                        Image(systemName: symbol)
                            .font(.manrope(.md, .semibold))
                            .foregroundStyle(color)
                    }
                }
                .frame(width: 40, height: 40)
                .background(color.opacity(0.14), in: .circle)
                .accessibilityHidden(true)

                VStack(alignment: .leading, spacing: 4) {
                    Text(title)
                        .font(.manrope(.md, .bold))
                        .foregroundStyle(level == .alert ? color : Palette.textBright)
                    if let message {
                        Text(message)
                            .font(.manrope(.base))
                            .foregroundStyle(level == .alert ? Palette.text : Palette.muted)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    actions
                }
            }
        }
        .accessibilityElement(children: .contain)
    }
}

extension StatusPanel where Actions == EmptyView {
    init(
        symbol: String, title: String, message: String? = nil,
        level: Level = .neutral, showsProgress: Bool = false
    ) {
        self.init(
            symbol: symbol, title: title, message: message,
            level: level, showsProgress: showsProgress
        ) { EmptyView() }
    }
}

/// Says that what is on screen came from the cache, and how old it is.
struct CacheBanner: View {
    let asOf: Date
    /// What is cached, for VoiceOver: "dashboard", "volume".
    let subject: String

    private var synced: String {
        asOf.formatted(date: .abbreviated, time: .shortened)
    }

    var body: some View {
        Label("Cached data · last synced \(synced)", systemImage: "arrow.clockwise.circle")
            .font(.manrope(.xs, .semibold))
            .foregroundStyle(Palette.accent)
            .padding(.horizontal, Spacing.sp3)
            .padding(.vertical, 6)
            .background(Palette.surface2, in: .capsule)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("Showing cached \(subject) data. Last synced \(synced)")
    }
}

/// The one-line form of `CloudWakingPanel`, for a header.
struct WakingLabel: View {
    var body: some View {
        Label("Waking up the cloud…", systemImage: "cloud")
            .font(.manrope(.sm, .medium))
            .foregroundStyle(Palette.muted)
    }
}
