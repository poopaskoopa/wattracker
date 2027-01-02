import SwiftUI

/// The desktop palette, ported.
///
/// Every value here is copied from the `:root` block of
/// `wattracker/web/static/style.css`, which is the single source of truth for
/// what this product looks like. The names are the CSS custom properties in
/// camel case (`--surface-2` is `surface2`, `--s-hr` is `sHR`), and
/// `tests/test_ios_theme.py` compares the two token by token, so a change on
/// one side fails the suite until the other follows. There is deliberately no
/// second, iOS-only palette: the rider looks at the web app on a laptop and
/// this app on a phone, often in the same session, and two palettes that drift
/// apart read as two products.
///
/// This app is dark-only. `WatTrackerApp` forces `.preferredColorScheme(.dark)`
/// rather than defining a light variant, because the screens are read next to a
/// trainer in a room that is usually dim, and a half-finished light theme is
/// worse than none.
enum Palette {
    // ---- surfaces ----
    /// The window background. Everything sits on this.
    static let bg = hex(0x0b0d12)
    /// A panel: the standard raised container. It has no border; the lift
    /// comes from the fill, the shadow and a faint highlight on its top edge.
    static let panel = hex(0x151922)
    /// Raised one step off `panel`: legend chips, pressed tiles, readouts.
    static let surface2 = hex(0x1e2330)
    /// Raised two steps: the active nav item and secondary buttons.
    static let surface3 = hex(0x262c38)
    /// Recessed below `panel`: inputs, segmented tracks, inset boxes.
    static let surfaceInset = hex(0x0f1218)
    /// Hairlines: input edges, calendar cells and row dividers. Never a panel
    /// edge.
    static let surfaceBorder = hex(0x222836)

    // ---- ink ----
    static let text = hex(0xeef1f6)
    /// Brighter than body text, for headings and numbers that get read at a
    /// glance from the bike.
    static let textBright = hex(0xf8fafc)
    static let muted = hex(0x9aa3b2)

    // ---- brand / status ----
    /// UI chrome only, never a data-series colour.
    static let accent = hex(0xffb13d)
    /// Ink for anything sitting on an accent, ok or alert fill, where white
    /// would be unreadable.
    static let onAccent = hex(0x1a1306)
    static let ok = hex(0x4ade80)
    static let alert = hex(0xff5a5f)
    /// The fill of a destructive button. Darker than `alert` so that white ink
    /// reads on it.
    static let dangerFill = hex(0xd93a40)
    /// Ink on `dangerFill`.
    static let onDanger = Color.white

    // ---- data series ----
    /// CTL, hours.
    static let s1 = hex(0x1baf7a)
    /// ATL, TSS.
    static let s2 = hex(0xc98500)
    /// TSB, distance, time in zones.
    static let s3 = hex(0x3987e5)
    /// FTP, calories.
    static let s4 = hex(0xe05a5a)
    static let sHR = hex(0xff4d4d)
    static let sPower = hex(0xf4f6fa)
    static let sCadence = hex(0x5cc8ff)
    /// Context behind the series, such as the elevation band.
    static let sContext = hex(0x8a94a0)

    // ---- chart chrome ----
    /// Horizontal gridlines. Charts here have no vertical ones.
    static let chartGrid = hex(0x222836)
    static let chartBlock = hex(0x232834)
    static let chartBlockPast = hex(0x3a4150)
    /// The zero line, the one axis line a chart may draw.
    static let axis = Color.white.opacity(0.20)

    // ---- elevation (`--shadow-1`) ----
    static let shadow = Color.black.opacity(0.28)
    static let topHighlight = Color.white.opacity(0.03)

    /// Behind the camera preview, which letterboxes against it.
    static let cameraBackdrop = Color.black

    /// 0xRRGGBB, because the CSS this came from is written that way and a
    /// transcription is easier to check against the source than three
    /// floating-point components would be.
    static func hex(_ value: UInt32) -> Color {
        Color(
            red: Double((value >> 16) & 0xff) / 255,
            green: Double((value >> 8) & 0xff) / 255,
            blue: Double(value & 0xff) / 255
        )
    }
}

/// Corner radii (`--r-*`).
enum Radius {
    static let sm: CGFloat = 6
    static let md: CGFloat = 12
    static let lg: CGFloat = 18
    static let xl: CGFloat = 24
    static let pill: CGFloat = 999
}

/// Spacing steps (`--sp-*`, at the web's 16px root size).
enum Spacing {
    static let sp1: CGFloat = 4
    static let sp2: CGFloat = 8
    static let sp3: CGFloat = 12
    static let sp4: CGFloat = 16
    static let sp5: CGFloat = 24
    static let sp6: CGFloat = 32

    /// The smallest side of anything tappable.
    static let touchTarget: CGFloat = 44
}
