"""The iOS theme against the desktop stylesheet it is ported from.

``wattracker/web/static/style.css`` is the source of truth for both. Without
this check the two drift: the desktop was redesigned in December 2026 and the
phone went on showing the July palette until somebody noticed by eye.
"""

import plistlib
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
STYLE_CSS = ROOT / "wattracker/web/static/style.css"
APP = ROOT / "ios/WatTracker/WatTracker"
THEME = APP / "Theme"
PROJECT = ROOT / "ios/WatTracker/WatTracker.xcodeproj/project.pbxproj"

# CSS colour tokens iOS deliberately leaves out. Its charts take their
# gridlines from --chart-grid, and nothing on iOS uses the other two.
UNPORTED_COLOURS = {"grid", "grid-strong"}


def _root_tokens(css: str) -> dict[str, str]:
    """The custom properties of the first ``:root`` block, comments removed."""
    block = re.search(r":root\s*\{(.*?)\}", css, re.DOTALL).group(1)
    block = re.sub(r"/\*.*?\*/", "", block, flags=re.DOTALL)
    pairs = (part.split(":", 1) for part in block.split(";") if ":" in part)
    return {name.strip().removeprefix("--"): value.strip() for name, value in pairs}


def _swift_name(token: str) -> str:
    """``surface-2`` -> ``surface2``, ``s-hr`` -> ``sHR``, ``on-accent`` -> ``onAccent``."""
    head, *rest = token.split("-")
    return head + "".join("HR" if part == "hr" else part[:1].upper() + part[1:] for part in rest)


def _enum(source: str, name: str) -> str:
    return re.search(rf"enum {name}\b.*?\n\}}", source, re.DOTALL).group(0)


CSS = _root_tokens(STYLE_CSS.read_text(encoding="utf-8"))
PALETTE_SOURCE = (THEME / "Palette.swift").read_text(encoding="utf-8")
SWIFT_HEX = {
    name: f"#{value.lower()}"
    for name, value in re.findall(
        r"static let (\w+) = hex\(0x([0-9a-fA-F]{6})\)", _enum(PALETTE_SOURCE, "Palette")
    )
}
CSS_HEX = {
    name: value.lower() for name, value in CSS.items() if re.fullmatch(r"#[0-9a-fA-F]{6}", value)
}


def test_the_css_parser_found_the_tokens():
    assert len(CSS_HEX) >= 24
    assert CSS_HEX["accent"] == "#ffb13d"


@pytest.mark.parametrize("token", sorted(CSS_HEX))
def test_every_css_colour_has_the_same_value_on_ios(token):
    assert SWIFT_HEX.get(_swift_name(token)) == CSS_HEX[token]


def test_ios_has_no_palette_colour_the_desktop_lacks():
    assert set(SWIFT_HEX) == {_swift_name(token) for token in CSS_HEX}


def test_translucent_whites_match():
    """--axis is ported, and every other rgba() token is accounted for."""
    rgba = {name for name, value in CSS.items() if value.startswith("rgba(")}
    assert rgba == UNPORTED_COLOURS | {"axis"}
    alpha = float(re.fullmatch(r"rgba\(255, 255, 255, ([\d.]+)\)", CSS["axis"]).group(1))
    swift = float(re.search(r"axis = Color\.white\.opacity\(([\d.]+)\)", PALETTE_SOURCE).group(1))
    assert swift == alpha


def test_the_panel_shadow_matches():
    highlight, shadow = re.fullmatch(
        r"0 1px 0 rgba\(255, 255, 255, ([\d.]+)\) inset, 0 8px 24px rgba\(0, 0, 0, ([\d.]+)\)",
        CSS["shadow-1"],
    ).groups()
    swift = {
        name: float(value)
        for name, value in re.findall(
            r"static let (shadow|topHighlight) = Color\.\w+\.opacity\(([\d.]+)\)", PALETTE_SOURCE
        )
    }
    assert swift == {"topHighlight": float(highlight), "shadow": float(shadow)}
    # SwiftUI takes the blur's radius where CSS takes its full width.
    panel = (THEME / "Panel.swift").read_text(encoding="utf-8")
    assert ".shadow(color: Palette.shadow, radius: 12, y: 8)" in panel


def _points(value: str) -> float:
    number, unit = re.fullmatch(r"([\d.]+)(px|rem)", value).groups()
    return round(float(number) * (16 if unit == "rem" else 1), 4)


@pytest.mark.parametrize(("prefix", "enum"), [("r", "Radius"), ("sp", "Spacing")])
def test_radii_and_spacing_match(prefix, enum):
    css = {
        name if prefix == "sp" else name.removeprefix("r-"): _points(value)
        for name, value in CSS.items()
        if name.startswith(f"{prefix}-")
    }
    swift = {
        name: float(value)
        for name, value in re.findall(
            r"static let (\w+): CGFloat = ([\d.]+)", _enum(PALETTE_SOURCE, enum)
        )
    }
    swift.pop("touchTarget", None)  # A platform minimum, not a CSS token.
    assert swift == {name.replace("-", ""): value for name, value in css.items()}


def test_type_scale_matches():
    source = (THEME / "Typography.swift").read_text(encoding="utf-8")
    points = source.split("var points: CGFloat", 1)[1].split("var textStyle", 1)[0]
    swift = {name: float(value) for name, value in re.findall(r"case \.(\w+): ([\d.]+)", points)}
    assert swift.pop("tick") == 11  # Chart.js's tick size, which has no token.
    css = {
        name.removeprefix("fs-").replace("2xl", "xxl"): _points(value)
        for name, value in CSS.items()
        if name.startswith("fs-")
    }
    assert swift == css


def test_the_asset_catalogue_accent_is_the_palette_accent():
    source = (APP / "Assets.xcassets/AccentColor.colorset/Contents.json").read_text()
    channels = dict(re.findall(r'"(red|green|blue)" : "0x([0-9A-F]{2})"', source))
    assert "#{red}{green}{blue}".format(**channels).lower() == CSS_HEX["accent"]


def _contrast(first: str, second: str) -> float:
    def luminance(colour: str) -> float:
        linear = []
        for start in (1, 3, 5):
            channel = int(colour[start:start + 2], 16) / 255
            linear.append(
                channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
            )
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    light, dark = sorted((luminance(first), luminance(second)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


def _over(colour: str, base: str, alpha: float) -> str:
    mixed = (
        round(int(colour[i:i + 2], 16) * alpha + int(base[i:i + 2], 16) * (1 - alpha))
        for i in (1, 3, 5)
    )
    return "#" + "".join(f"{channel:02x}" for channel in mixed)


def test_every_ink_is_readable_on_what_it_sits_on():
    """WCAG 2.x AA, 4.5:1, for each ink and surface pairing the app uses."""
    c = SWIFT_HEX
    pairs = [
        (c[ink], c[surface])
        for ink in ("text", "textBright", "muted")
        for surface in ("bg", "panel", "surface2", "surfaceInset")
    ]
    pairs += [(c["text"], c["surface3"]), (c["muted"], c["surface3"])]
    pairs += [(c["accent"], c[surface]) for surface in ("bg", "panel", "surface2")]
    pairs += [(c["onAccent"], c[fill]) for fill in ("accent", "ok", "alert")]
    pairs.append(("#ffffff", c["dangerFill"]))
    # A status in its own 14% wash, and an alert title on the alert panel.
    pairs += [(c[s], _over(c[s], c["panel"], 0.14)) for s in ("ok", "alert", "accent", "muted")]
    # Calendar names on the strongest washes, alone and over a race day.
    pairs += [(c["text"], _over(c["ok"], _over(c["ok"], c["bg"], 0.14), 0.28))]
    failures = [(ink, on, round(_contrast(ink, on), 2)) for ink, on in pairs
                if _contrast(ink, on) < 4.5]
    assert failures == []


# ---- the typeface ----


def test_the_desktop_typeface_is_bundled_with_its_licence():
    fonts = THEME / "Fonts"
    # A TrueType file, which is what iOS loads, and not the web's woff2.
    assert (fonts / "Manrope.ttf").read_bytes()[:4] == b"\x00\x01\x00\x00"
    vendored = ROOT / "wattracker/web/static/vendor/fonts/OFL.txt"
    assert (fonts / "Manrope-OFL.txt").read_bytes() == vendored.read_bytes()
    project = PROJECT.read_text(encoding="utf-8")
    assert "/* Manrope.ttf in Resources */" in project
    assert "/* Manrope-OFL.txt in Resources */" in project


@pytest.mark.parametrize("plist", ["Info.plist", "Info-Debug.plist"])
def test_both_plists_register_the_typeface(plist):
    # Comments go first: Xcode accepts the ``--`` in their prose, expat does not.
    source = re.sub(rb"<!--.*?-->", b"", (APP / plist).read_bytes(), flags=re.DOTALL)
    assert plistlib.loads(source)["UIAppFonts"] == ["Manrope.ttf"]


# ---- screens take their styling from the theme ----


def test_no_colour_font_or_radius_is_hard_coded_outside_the_theme():
    forbidden = {
        "a colour literal": r"hex\(0x|Color\(red:|#colorLiteral|UIColor\((?:red|white):",
        "a system colour": (
            r"(?:Color|UIColor)?\.(?:black|white|red|orange|yellow|green|mint|teal|cyan|blue"
            r"|indigo|purple|pink|brown|gray|system\w+)\b(?!\()"
        ),
        "a system font": (
            r"\.font\(\.(?:system|largeTitle|title[23]?|headline|subheadline|body|callout"
            r"|footnote|caption2?)\b"
        ),
        "a literal radius": r"cornerRadius: \d",
    }
    found = [
        f"{path.relative_to(APP)}:{number}: {what}: {line.strip()}"
        for path in sorted(APP.rglob("*.swift"))
        if THEME not in path.parents
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        for what, pattern in forbidden.items()
        if re.search(pattern, line.split("//", 1)[0])
    ]
    assert found == []
