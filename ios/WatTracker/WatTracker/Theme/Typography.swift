import SwiftUI
import UIKit

/// The weights of Manrope this app uses.
///
/// `Fonts/Manrope.ttf` is the desktop's own `manrope-latin-variable.woff2`
/// unpacked to TrueType, because iOS cannot load woff2 as an app font. It is a
/// variable font, and asking for one by family name and then applying
/// `.weight()` can silently render its default instance -- ExtraLight, here --
/// at every weight. So each weight is requested by the PostScript name of its
/// named instance instead. `ThemeTests` checks that the instances load and
/// that they really draw at different weights.
enum Manrope: String, CaseIterable {
    case regular = "Manrope-Regular"
    case medium = "Manrope-Medium"
    case semibold = "Manrope-SemiBold"
    case bold = "Manrope-Bold"
    case extrabold = "Manrope-ExtraBold"

    /// For UIKit chrome that only takes a `UIFont`. Falls back to the system
    /// font if the bundled one failed to register.
    func uiFont(_ size: TypeSize) -> UIFont {
        let font = UIFont(name: rawValue, size: size.points)
            ?? .systemFont(ofSize: size.points)
        return UIFontMetrics(forTextStyle: size.uiTextStyle).scaledFont(for: font)
    }

    /// The font `Font.manrope` draws with at one Dynamic Type size, tabular
    /// digits included, for measuring text before it is laid out.
    func uiFont(_ size: TypeSize, at dynamicTypeSize: DynamicTypeSize) -> UIFont {
        let font = UIFont(name: rawValue, size: size.points)
            ?? .systemFont(ofSize: size.points)
        let scaled = UIFontMetrics(forTextStyle: size.uiTextStyle).scaledFont(
            for: font,
            compatibleWith: UITraitCollection(
                preferredContentSizeCategory: UIContentSizeCategory(dynamicTypeSize)
            )
        )
        let tabular = scaled.fontDescriptor.addingAttributes([.featureSettings: [[
            UIFontDescriptor.FeatureKey.type: kNumberSpacingType,
            UIFontDescriptor.FeatureKey.selector: kMonospacedNumbersSelector,
        ]]])
        return UIFont(descriptor: tabular, size: scaled.pointSize)
    }
}

/// The desktop type scale (`--fs-*`, at the web's 16px root size).
///
/// Each step names the system text style it scales with, so every size here
/// follows Dynamic Type.
enum TypeSize: CaseIterable {
    /// Chart ticks. The one step with no CSS token: Chart.js sets it to 11px.
    case tick
    case xs, sm, base, md, lg, xl, xxl

    var points: CGFloat {
        switch self {
        case .tick: 11
        case .xs: 11.52
        case .sm: 12.8
        case .base: 15
        case .md: 16.8
        case .lg: 20.8
        case .xl: 25.6
        case .xxl: 32
        }
    }

    var textStyle: Font.TextStyle {
        switch self {
        case .tick: .caption2
        case .xs: .caption
        case .sm: .footnote
        case .base: .subheadline
        case .md: .body
        case .lg: .title3
        case .xl: .title
        case .xxl: .largeTitle
        }
    }

    var uiTextStyle: UIFont.TextStyle {
        switch self {
        case .tick: .caption2
        case .xs: .caption1
        case .sm: .footnote
        case .base: .subheadline
        case .md: .body
        case .lg: .title3
        case .xl: .title1
        case .xxl: .largeTitle
        }
    }
}

extension Font {
    /// Manrope with tabular digits, scaling with Dynamic Type.
    ///
    /// The bundled file is a Latin subset. A character outside it, such as the
    /// prime in W′, is drawn in the system font by CoreText's normal fallback.
    static func manrope(_ size: TypeSize, _ weight: Manrope = .regular) -> Font {
        .custom(weight.rawValue, size: size.points, relativeTo: size.textStyle)
            .monospacedDigit()
    }

    /// Identifiers and codes, which the desktop also sets in a monospace face.
    static func code(_ size: TypeSize) -> Font {
        .system(size.textStyle, design: .monospaced)
    }
}

extension View {
    /// A heading: bright, tightly tracked, and announced as a header.
    func heading(_ size: TypeSize, _ weight: Manrope = .bold) -> some View {
        font(.manrope(size, weight))
            .tracking(size.points * -0.015)
            .foregroundStyle(Palette.textBright)
            .accessibilityAddTraits(.isHeader)
    }

    /// A small uppercase column or field label.
    func fieldLabel() -> some View {
        font(.manrope(.xs, .bold))
            .textCase(.uppercase)
            .tracking(TypeSize.xs.points * 0.04)
            .foregroundStyle(Palette.muted)
    }
}
