"""Real-browser (DOM-level) smoke tests.

The rest of the suite checks JS by grepping the *source* of the .js files for
substrings. That cannot see a chart that throws on render, an SVG that comes
out empty, or a modal that never opens -- three bugs of exactly that shape
shipped past a green suite. These tests drive the actual app in Chromium and
assert on rendered geometry plus a clean JS console.

Requires the optional `playwright` package AND its chromium binary
(`playwright install chromium`, a ~150MB download outside pip). Both are
checked below; when either is missing the whole module SKIPS, so local
machines without the browser still go green. CI installs Chromium explicitly.

Run just these:      pytest -m browser
Skip them:           pytest -m "not browser"
"""
import datetime as dt
import json
import re
import socket
import sqlite3
import threading
import time

import pytest

pytest.importorskip("httpx")
playwright_api = pytest.importorskip("playwright.sync_api")

import httpx  # noqa: E402
import uvicorn  # noqa: E402

from wattracker import config as wt_config  # noqa: E402
from wattracker import db  # noqa: E402
from wattracker.prescribe.planner import VARIANTS, WORKOUT_TYPE_KEYS  # noqa: E402
from wattracker.server import DEFAULT_AUDIO_CUE_VOLUME, create_app  # noqa: E402
from wattracker.timeutil import utc_now  # noqa: E402

pytestmark = pytest.mark.browser

sync_playwright = playwright_api.sync_playwright

PASSWORD = "password123"
USERNAME = "domtester"

# Top-level nav destinations (matches the <nav> in web/templates/base.html).
NAV_PAGES = [
    "/",
    "/activities",
    "/volume",
    "/plan",
    "/calendar",
    "/races",
    "/profile",
    "/settings",
]


# --------------------------------------------------------------- browser
@pytest.fixture(scope="module")
def browser():
    """One Chromium shared by every test in this module. Skips if absent.

    Deliberately module-scoped, NOT session-scoped: playwright's sync API
    keeps an asyncio loop marked *running* in the main thread for as long as
    its context manager is open, which makes every later `asyncio.run()` in
    the suite (tests/test_ride_routes.py) blow up with "cannot be called from
    a running event loop". Session scope would hold that context manager open
    across the whole test run and leak into every other module; module scope
    still closes it -- once, when this module's last test finishes -- which
    contains the leak exactly the way function scope did, it just amortizes
    one Chromium launch across all of this module's tests instead of paying
    for it 36 times.
    """
    with sync_playwright() as pw:
        try:
            launched = pw.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - any launch failure = skip
            pytest.skip(f"chromium unavailable for playwright: {exc}")
        try:
            yield launched
        finally:
            launched.close()


@pytest.fixture()
def console_errors(page):
    """Everything the browser complained about while the test ran."""
    return page._wt_errors


@pytest.fixture()
def page(browser, live_server):
    """A logged-in page that records console errors and uncaught exceptions.

    Signed in by injecting the session cookie `live_server` already captured
    from its httpx registration call, not by driving the login form -- that
    real-browser login path has exactly one owner now:
    test_login_through_the_real_form_signs_the_rider_in.
    """
    context = browser.new_context(viewport={"width": 1400, "height": 1000})
    context.add_cookies([{
        "name": "wattracker_session",
        "value": live_server.session_cookie,
        "url": live_server.base,
    }])
    pg = context.new_page()
    errors = []
    pg._wt_errors = errors
    pg.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}")
          if m.type == "error" else None)
    pg.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    pg.on("requestfailed",
          lambda r: errors.append(f"requestfailed: {r.url} {r.failure}"))
    try:
        yield pg
    finally:
        context.close()


# ----------------------------------------------------------- app + data
def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _seed_activities(uid, today):
    """A few weeks of rides so the dashboard/volume charts have real series."""
    for i in range(1, 25):
        day = today - dt.timedelta(days=i)
        watts = 180.0 + (i % 7) * 15
        secs = 1800 + (i % 5) * 300
        db.insert_activity(
            uid,
            {
                "dedup_hash": f"dom-{i}",
                "filename": f"dom-{i}.fit",
                "start_time": f"{day.isoformat()}T09:00:00",
                "duration_s": secs,
                "distance_m": secs * 8.0,
                "avg_power": watts,
                "avg_hr": 140.0,
                "np": watts + 10,
                "if_": 0.75,
                "tss": 60.0 + (i % 4) * 10,
                "calories": secs // 4,
                "streams": {"power": [watts] * secs},
            },
        )


@pytest.fixture()
def live_server(tmp_path):
    """The real FastAPI app on uvicorn, background thread, ephemeral port.

    Seeded through the app's own HTTP endpoints wherever one exists, so the
    fixture exercises the same paths a user would.
    """
    db.init_db()
    app = create_app()
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 20
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.05)

    today = dt.date.today()
    with httpx.Client(base_url=base, follow_redirects=True, timeout=30) as c:
        r = c.post("/register", data={"username": USERNAME, "password": PASSWORD})
        assert r.status_code == 200, r.text
        session_cookie = c.cookies["wattracker_session"]
        uid = db.get_user_by_username(USERNAME)["id"]
        _seed_activities(uid, today)
        # A training FTP to build the plan below against (#540 revision 8:
        # no FTP, no plan). An old history row rather than the override, so
        # tests of the setup prefill and the confirm prompt still start from
        # a rider who never typed one.
        db.add_ftp_entry(uid, (today - dt.timedelta(days=400)).isoformat(),
                         250.0, "manual")
        detail_activity_id = db.insert_activity(
            uid,
            {
                "dedup_hash": "dom-detail-series",
                "filename": "dom-detail-series.fit",
                "start_time": f"{today.isoformat()}T12:00:00",
                "duration_s": 120,
                "distance_m": 1000.0,
                "avg_power": 205.0,
                "avg_hr": 145.0,
                "np": 210.0,
                "if_": 0.8,
                "tss": 10.0,
                "streams": {
                    "power": [200.0 + i % 20 for i in range(120)],
                    "heartrate": [140.0 + i % 10 for i in range(120)],
                    "cadence": [85.0 + i % 8 for i in range(120)],
                    "altitude": [100.0 + i % 15 for i in range(120)],
                },
            },
        )
        # Start on the next Monday so the plan always has a future workout,
        # including when today is after the eighth or at a month boundary. The
        # calendar request below follows the plan into its month explicitly.
        start = today + dt.timedelta(days=7 - today.weekday())
        r = c.post(
            "/generate/plan",
            data={
                "name": "DOM Plan",
                "weeks": "4",
                "hours_per_week": "8",
                "hit_days_per_week": "2",
                "start_date": start.isoformat(),
                "days": ["0", "2", "4", "5"],
            },
        )
        assert r.status_code == 200, r.text
    plan_id = db.list_plans(uid)[0]["id"]

    try:
        yield type("Server", (), {"__str__": lambda self: base,
                                  "base": base, "plan_id": plan_id,
                                  "plan_year": start.year,
                                  "plan_month": start.month,
                                  "uid": uid,
                                  "detail_activity_id": detail_activity_id,
                                  "session_cookie": session_cookie})()
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _assert_clean(errors, where):
    assert not errors, f"JS errors on {where}:\n" + "\n".join(errors)


def _svg_has_geometry(page, selector):
    """An <svg></svg> with no drawn geometry must NOT pass."""
    return page.evaluate(
        """(sel) => {
            const svg = document.querySelector(sel);
            if (!svg) return {ok: false, why: 'no svg matched ' + sel};
            const paths = svg.querySelectorAll('path');
            const lines = svg.querySelectorAll('line');
            let dLen = 0;
            paths.forEach(p => { dLen = Math.max(dLen, (p.getAttribute('d') || '').length); });
            const box = svg.getBoundingClientRect();
            return {
                ok: paths.length > 0 && dLen > 20 && lines.length > 0
                    && box.width > 10 && box.height > 10,
                paths: paths.length, lines: lines.length,
                dLen: dLen, w: box.width, h: box.height,
            };
        }""",
        selector,
    )


def _wait_for_charts(page, *canvas_ids):
    """Block until Chart.js has instantiated and painted each canvas."""
    page.wait_for_load_state("networkidle")
    page.wait_for_function(
        """(ids) => ids.every(id => {
            const c = document.getElementById(id);
            return c && window.Chart && window.Chart.getChart(c);
        })""",
        arg=list(canvas_ids),
        timeout=10_000,
    )
    # One frame past instantiation so the first paint has landed.
    page.wait_for_timeout(150)


def _canvas_is_painted(page, canvas_id):
    """True only if the canvas has real, non-blank pixels drawn on it."""
    return page.evaluate(
        """(id) => {
            const c = document.getElementById(id);
            if (!c) return {ok: false, why: 'no canvas #' + id};
            const box = c.getBoundingClientRect();
            const ctx = c.getContext('2d');
            const px = ctx.getImageData(0, 0, c.width, c.height).data;
            let painted = 0;
            for (let i = 3; i < px.length; i += 4) if (px[i] > 0) painted++;
            const chart = window.Chart && window.Chart.getChart(c);
            return {
                ok: box.width > 50 && box.height > 20 && painted > 500
                    && !!chart && chart.data.datasets.length > 0,
                painted: painted, w: box.width, h: box.height,
                datasets: chart ? chart.data.datasets.length : null,
            };
        }""",
        canvas_id,
    )


# ------------------------------------------------------------------ tests
def test_login_through_the_real_form_signs_the_rider_in(browser, live_server):
    """Sole owner of real-browser login-form coverage.

    Every other test's `page` fixture signs in by injecting the session
    cookie `live_server` captured over HTTP, not by driving the form. This
    is the one test left that actually fills in and submits the login form
    in a real browser and asserts it lands the rider off /login.
    """
    context = browser.new_context(viewport={"width": 1400, "height": 1000})
    try:
        pg = context.new_page()
        pg.goto(f"{live_server.base}/login")
        pg.fill("input[name=username]", USERNAME)
        pg.fill("input[name=password]", PASSWORD)
        pg.click("button[type=submit]")
        pg.wait_for_load_state("networkidle")
        assert "/login" not in pg.url, "login through the real form failed"
    finally:
        context.close()


def test_activity_detail_combines_and_independently_toggles_series(
        page, live_server, console_errors):
    page.goto(f"{live_server.base}/activity/{live_server.detail_activity_id}")
    _wait_for_charts(page, "detailChart")

    before = page.evaluate(
        """() => {
            const chart = Chart.getChart(document.getElementById("detailChart"));
            return {
                labels: chart.data.datasets.map(dataset => dataset.label),
                visible: chart.data.datasets.map((_, i) => chart.isDatasetVisible(i)),
            };
        }"""
    )
    assert before["labels"] == [
        "Elevation (m)", "Power (W)", "Heart rate (bpm)", "Cadence (rpm)",
    ]
    assert before["visible"] == [True, True, True, True]

    page.get_by_text("Heart rate (bpm)", exact=True).click()
    after = page.evaluate(
        """() => {
            const chart = Chart.getChart(document.getElementById("detailChart"));
            return chart.data.datasets.map((_, i) => chart.isDatasetVisible(i));
        }"""
    )
    assert after == [True, True, False, True]
    _assert_clean(console_errors, "/activity/{id}")


def test_calendar_workout_click_opens_modal_with_drawn_profile(page, live_server,
                                                               console_errors):
    """Calendar renders clickable workout cells; the modal draws a real SVG."""
    page.goto(
        f"{live_server.base}/calendar?year={live_server.plan_year}"
        f"&month={live_server.plan_month}"
    )
    page.wait_for_load_state("networkidle")

    cells = page.locator(".cal-workout[data-workout-id]")
    assert cells.count() > 0, "calendar rendered no clickable workout cells"

    cells.first.click()
    page.wait_for_selector("#workoutModal:not([hidden])", timeout=10_000)
    page.wait_for_selector("#wmProfile svg.profile-svg", timeout=10_000)

    assert page.locator("#wmError").is_hidden(), page.locator("#wmError").inner_text()
    assert page.locator("#wmSegments tr").count() > 0, "modal listed no segments"

    geom = _svg_has_geometry(page, "#wmProfile svg.profile-svg")
    assert geom["ok"], f"modal power profile has no drawn geometry: {geom}"
    _assert_clean(console_errors, "/calendar + workout modal")


def test_plan_workout_preview_hides_just_ride_controls(page, live_server,
                                                        console_errors):
    """Plan mode previews its selected workout without exposing Just Ride inputs."""
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")

    assert page.locator("#justRideMode").is_hidden()
    assert page.locator("#rideTypeSelect").is_hidden()
    assert page.locator("#rideDurationSelect").is_hidden()

    options = page.locator('#workoutSelect option[value]:not([value=""])')
    assert options.count() > 0, "live plan rendered no selectable workouts"
    workout_id = options.first.get_attribute("value")
    page.select_option("#workoutSelect", workout_id)
    page.wait_for_selector("#planPreview:not([hidden])", timeout=10_000)
    page.wait_for_selector("#planPreview svg.profile-svg", timeout=10_000)

    geom = _svg_has_geometry(page, "#planPreview svg.profile-svg")
    assert geom["ok"], f"planned workout preview has no drawn geometry: {geom}"
    preview_text = page.locator("#planPreview").inner_text()
    assert "Duration" in preview_text
    assert "Intensity" in preview_text
    assert "TSS" in preview_text

    page.get_by_role("button", name="Just ride", exact=True).click()
    page.wait_for_selector("#justRideMode:not([hidden])", timeout=10_000)
    assert page.locator("#rideTypeSelect").is_visible()
    assert page.locator("#rideDurationSelect").is_visible()
    assert page.locator("#planPreview").is_hidden()
    _assert_clean(console_errors, "/ride Plan workout preview")


def test_plan_workout_preview_for_a_rider_with_no_ftp_says_so(
        page, live_server, console_errors):
    """It printed "FTP \u2014 W"."""
    conn = sqlite3.connect(wt_config.db_path())
    conn.execute("DELETE FROM ftp_history WHERE user_id=?", (live_server.uid,))
    conn.commit()
    conn.close()
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    options = page.locator('#workoutSelect option[value]:not([value=""])')
    assert options.count() > 0
    page.select_option("#workoutSelect", options.first.get_attribute("value"))
    page.wait_for_selector("#planPreview:not([hidden])", timeout=10_000)
    meta = page.locator("#planPreview .ride-preview-meta").inner_text()
    assert "no FTP yet, so no watt targets" in meta
    assert "FTP \u2014" not in meta and " W" not in meta
    _assert_clean(console_errors, "/ride Plan preview with no FTP")


@pytest.mark.parametrize("kind", WORKOUT_TYPE_KEYS)
def test_just_ride_variant_cards_render_and_select(page, live_server,
                                                   console_errors, kind):
    """Every Just Ride focus renders all of its accessible, drawn variants."""
    page.goto(f"{live_server.base}/ride")
    page.get_by_role("button", name="Just ride", exact=True).click()
    page.wait_for_selector("#rideVariantPicker:not([hidden])", timeout=10_000)

    # The reported failure was a 60-minute preview, so exercise that exact
    # duration across every focus rather than only the long-ride boundary.
    page.select_option("#rideDurationSelect", "60")
    expected = VARIANTS[kind]
    page.select_option("#rideTypeSelect", kind)
    page.wait_for_function(
        """(expected) => {
            const grid = document.querySelector('#rideVariantGrid');
            if (!grid || grid.closest('[hidden]')) return false;
            const actual = Array.from(grid.querySelectorAll(
                '.ride-variant-card')).map(card => card.dataset.variant);
            return JSON.stringify(actual) === JSON.stringify(expected);
        }""",
        arg=expected, timeout=10_000,
    )

    cards = page.locator("#rideVariantGrid .ride-variant-card")
    variants = [cards.nth(i).get_attribute("data-variant")
                for i in range(cards.count())]
    assert variants == expected, f"{kind}: unexpected variant cards {variants}"
    assert len(set(variants)) == len(expected), f"{kind}: duplicate variants"
    assert page.locator("#rideVariantPicker").is_visible()
    assert page.locator("#rideVariantGrid").is_visible()

    states = page.evaluate(
        """() => Array.from(document.querySelectorAll(
            '#rideVariantGrid .ride-variant-card')).map(card => {
            const svg = card.querySelector('svg.profile-svg');
            const paths = svg ? svg.querySelectorAll('path') : [];
            const lines = svg ? svg.querySelectorAll('line') : [];
            let dLen = 0;
            paths.forEach(path => {
                dLen = Math.max(dLen, (path.getAttribute('d') || '').length);
            });
            const box = svg ? svg.getBoundingClientRect() : {width: 0, height: 0};
            return {
                visible: !!(svg && card.getBoundingClientRect().width > 0 &&
                    svg.getBoundingClientRect().width > 0),
                label: card.getAttribute('aria-label') || '',
                content: (card.innerText || '').trim(),
                geometry: !!(svg && paths.length && dLen > 20 && lines.length &&
                    box.width > 10 && box.height > 10),
            };
        })"""
    )
    assert all(state["visible"] for state in states), f"{kind}: hidden card"
    assert all(state["label"].strip() and state["content"]
               for state in states), f"{kind}: unreadable card"
    assert all(state["geometry"] for state in states), f"{kind}: undrawn card"
    selected_cards = page.locator(
        '#rideVariantGrid .ride-variant-card[aria-selected="true"]'
    )
    assert selected_cards.count() == 1

    for index, variant in enumerate(variants):
        card = page.locator(
            f'#rideVariantGrid .ride-variant-card[data-variant="{variant}"]'
        )
        card.click()
        page.wait_for_selector(
            f'#rideVariantGrid .ride-variant-card[data-variant="{variant}"]'
            '[aria-selected="true"]', timeout=10_000,
        )
        next_variant = variants[(index + 1) % len(variants)]
        card.press("ArrowRight")
        page.wait_for_selector(
            f'#rideVariantGrid .ride-variant-card[data-variant="{next_variant}"]'
            '[aria-selected="true"]', timeout=10_000,
        )
    _assert_clean(console_errors, f"/ride Just Ride variants ({kind})")


def test_just_ride_incomplete_variant_payload_does_not_make_a_card(
    page, live_server, console_errors
):
    """A stale/partial preview never becomes one card of flattened payload text.

    A server predating the variant payload fields can still return a valid
    selected workout. The safe result is its normal preview with no shape
    picker, not a fabricated card whose text is the SVG's concatenated labels.
    """
    def strip_variant_fields(route):
        response = route.fetch()
        payload = response.json()
        payload.pop("variant_options", None)
        payload.pop("variant_profiles", None)
        route.fulfill(response=response, json=payload)

    page.route("**/ride/workout/preview*", strip_variant_fields)
    page.goto(f"{live_server.base}/ride")
    page.get_by_role("button", name="Just ride", exact=True).click()
    page.wait_for_selector("#ridePreview:not([hidden])", timeout=10_000)

    assert page.locator("#rideVariantPicker").is_hidden()
    assert page.locator("#rideVariantGrid .ride-variant-card").count() == 0
    geom = _svg_has_geometry(page, "#ridePreview svg.profile-svg")
    assert geom["ok"], f"selected preview lost its curve: {geom}"
    _assert_clean(console_errors, "/ride incomplete variant payload")


def test_dashboard_charts_render_without_console_errors(page, live_server,
                                                        console_errors):
    """Both dashboard Chart.js canvases actually paint, and the console is clean."""
    page.goto(f"{live_server.base}/")
    _wait_for_charts(page, "mainChart", "curveChart")

    for canvas_id in ("mainChart", "curveChart"):
        state = _canvas_is_painted(page, canvas_id)
        assert state["ok"], f"#{canvas_id} did not render: {state}"

    _assert_clean(console_errors, "dashboard")


def test_dashboard_shows_weekly_ftp_check_banner_badge_and_chart_markers(
        page, live_server, console_errors):
    """#539: a weekly FTP check is visible three ways - the banner (even when
    the result is "unchanged"), the FTP tile badge, and a marker per check on
    the FTP chart pointing the way it went."""
    now = utc_now().replace(microsecond=0)
    for checked, direction, proposed in (
        (now - dt.timedelta(days=7), "up", 205.0),
        (now, "unchanged", 200.0),
    ):
        db.record_ftp_check(
            live_server.uid, expected_latest_id=db.latest_ftp_check_id(live_server.uid),
            current_ftp=200.0, estimate_ftp=proposed,
            proposed_ftp=proposed, direction=direction, confidence=0.5,
            low_confidence=False, reasons=["Effort ratings: as predicted."],
            signals=[], rides=4, checked=checked,
        )
    page.goto(f"{live_server.base}/")
    _wait_for_charts(page, "mainChart", "ftpChart")

    banner = page.locator("section.ftp-check")
    assert banner.is_visible()
    assert "Unchanged at 200 W" in banner.inner_text()
    assert banner.get_attribute("data-direction") == "unchanged"
    assert "unchanged" in page.locator(".dash-tile-ftp .ftp-check-badge").inner_text()

    labels = page.evaluate(
        "() => Chart.getChart('ftpChart').data.datasets.map((d) => d.label)")
    # The stored training FTP history and the check markers only: the live
    # estimate from rides is not the rider's FTP and is not drawn (#540 r9).
    assert labels == ["Training FTP", "FTP check"], labels

    markers = page.evaluate("""() => {
        const c = Chart.getChart('ftpChart');
        const ds = c.data.datasets[1];
        return ds.data.map((v, i) => v == null ? null
            : [v, ds.pointStyle[i], ds.rotation[i]]).filter(Boolean);
    }""")
    assert markers == [[205, "triangle", 0], [200, "circle", 0]], markers
    _assert_clean(console_errors, "dashboard FTP check")


def test_dashboard_hero_shows_readiness_once_as_a_ring_beside_the_banner(
        page, live_server, console_errors):
    """Readiness moved out of the tiles into the hero ring, so the ring must
    carry the real score - in its accessible name and in the arc length - and
    the tiles must not repeat it. The banner keeps its level class, and the
    charts below still paint."""
    want = httpx.get(
        f"{live_server.base}/api/state",
        cookies={"wattracker_session": live_server.session_cookie},
    ).json()["readiness"]
    page.goto(f"{live_server.base}/")
    _wait_for_charts(page, "mainChart", "curveChart")

    ring = page.evaluate("""() => {
        const svg = document.querySelector('.dash-hero #readinessRing');
        if (!svg) return null;
        const arc = svg.querySelector('.readiness-arc');
        const r = Number(arc.getAttribute('r'));
        const dash = (arc.getAttribute('stroke-dasharray') || '').split(/[ ,]+/).map(Number);
        const box = svg.getBoundingClientRect();
        return {role: svg.getAttribute('role'), label: svg.getAttribute('aria-label'),
                dash: dash, circ: 2 * Math.PI * r, w: box.width,
                text: document.querySelector('.dash-readiness .readiness-value').innerText};
    }""")
    assert ring, "no readiness ring in the dashboard hero"
    assert ring["role"] == "img"
    assert ring["label"] == f"Readiness {want} out of 100", ring
    assert ring["dash"][0] == pytest.approx(want / 100 * ring["circ"], abs=0.05), ring
    assert ring["dash"][1] == pytest.approx(ring["circ"], abs=0.05), ring
    assert ring["w"] > 60, ring
    assert ring["text"].replace("\n", "") == f"{want}/100", ring

    tile_labels = page.locator(".dash-tiles .card .label").all_inner_texts()
    assert "Training FTP" in tile_labels and "TSB (Form)" in tile_labels
    assert not any("Readiness" in t for t in tile_labels), tile_labels
    assert page.locator("text=/100").count() == 1

    level = page.evaluate("""() => {
        const b = document.querySelector('.dash-hero .status-banner');
        return b ? [...b.classList].filter((c) => /^status-(ok|warn|danger)$/.test(c)) : [];
    }""")
    assert len(level) == 1, level

    for canvas_id in ("mainChart", "curveChart"):
        state = _canvas_is_painted(page, canvas_id)
        assert state["ok"], f"#{canvas_id} did not render: {state}"
    _assert_clean(console_errors, "dashboard hero")


def test_dashboard_curve_series_toggle_independently(page, live_server,
                                                     console_errors):
    page.goto(f"{live_server.base}/")
    _wait_for_charts(page, "mainChart", "curveChart")

    state = page.evaluate("""() => {
        const chart = Chart.getChart(document.getElementById('curveChart'));
        return {
            labels: chart.data.datasets.map((dataset) => dataset.label),
            visible: chart.data.datasets.map((_, index) => chart.isDatasetVisible(index)),
            tick_values: chart.scales.x.ticks.map((tick) => Number(tick.value)),
        };
    }""")
    assert state["labels"] == [
        "Last 90 days MMP", "All-time MMP", "Last ride MMP", "CP/W' model",
    ]
    assert state["visible"] == [True, True, True, True]
    assert len(state["tick_values"]) == len(set(state["tick_values"])), \
        f"curve x-axis ticks contain duplicates: {state['tick_values']}"
    assert all(
        earlier < later
        for earlier, later in zip(state["tick_values"], state["tick_values"][1:])
    ), f"curve x-axis ticks are not strictly increasing: {state['tick_values']}"

    page.get_by_role("button", name=re.compile("Last 90 days MMP")).click()
    state = page.evaluate("""() => {
        const chart = Chart.getChart(document.getElementById('curveChart'));
        return {
            visible: chart.data.datasets.map((_, index) => chart.isDatasetVisible(index)),
            pressed: [...document.querySelectorAll('#curveLegend .legend-item')]
                .map((item) => item.getAttribute('aria-pressed')),
        };
    }""")
    assert state["visible"] == [False, True, True, True]
    assert state["pressed"] == ["false", "true", "true", "true"]

    page.get_by_role("button", name=re.compile("All-time MMP")).click()
    state = page.evaluate("""() => {
        const chart = Chart.getChart(document.getElementById('curveChart'));
        return chart.data.datasets.map((_, index) => chart.isDatasetVisible(index));
    }""")
    assert state == [False, False, True, True]

    page.get_by_role("button", name=re.compile("Last ride MMP")).click()
    state = page.evaluate("""() => {
        const chart = Chart.getChart(document.getElementById('curveChart'));
        return chart.data.datasets.map((_, index) => chart.isDatasetVisible(index));
    }""")
    assert state == [False, False, False, True]

    page.get_by_role("button", name="CP/W' model", exact=True).click()
    state = page.evaluate("""() => {
        const chart = Chart.getChart(document.getElementById('curveChart'));
        return chart.data.datasets.map((_, index) => chart.isDatasetVisible(index));
    }""")
    assert state == [False, False, False, False]
    _assert_clean(console_errors, "dashboard curve series toggle")


def test_plan_graph_button_expands_row_with_drawn_svg(page, live_server,
                                                      console_errors):
    """The per-workout 'graph' toggle expands its row and draws a real SVG."""
    page.goto(f"{live_server.base}/plan?plan_id={live_server.plan_id}")
    page.wait_for_load_state("networkidle")

    buttons = page.locator(".wk-graph-btn")
    assert buttons.count() > 0, "plan page listed no workouts with a graph button"
    workout_id = buttons.first.get_attribute("data-workout-id")
    buttons.first.click()

    row = page.locator(f"#wk-graph-{workout_id}")
    page.wait_for_selector(f"#wk-graph-{workout_id}:not([hidden])", timeout=10_000)
    page.wait_for_selector(f"#wk-graph-{workout_id} svg.profile-svg", timeout=10_000)
    assert buttons.first.get_attribute("aria-expanded") == "true"
    assert row.locator(".wk-graph-title").inner_text().strip(), "graph row has no title"

    geom = _svg_has_geometry(page, f"#wk-graph-{workout_id} svg.profile-svg")
    assert geom["ok"], f"plan workout graph has no drawn geometry: {geom}"
    _assert_clean(console_errors, "/plan graph toggle")


def test_volume_tiles_select_the_metric_the_hero_chart_plots(
        page, live_server, console_errors):
    """The tile row is the selector and the one chart follows it.

    The page used to stack four full-width bar panels that all drew the same
    shape. Now the four metrics live as sparkline tiles and exactly one of them
    is plotted below, so the test that matters is no longer "four canvases
    painted" but "the tiles are real toggles and pressing one repaints the one
    chart with the metric it names".
    """
    page.goto(f"{live_server.base}/volume")
    _wait_for_charts(page, "volumeChart")

    state = _canvas_is_painted(page, "volumeChart")
    assert state["ok"], f"#volumeChart did not render: {state}"
    # Weekly bars plus the trailing mean, on one y axis.
    assert state["datasets"] == 2, f"expected bars + mean line, got {state}"
    axes = page.evaluate(
        """() => Object.keys(
            Chart.getChart(document.getElementById('volumeChart')).scales)"""
    )
    assert sorted(axes) == ["x", "y"], f"hero chart must be single-y-axis: {axes}"

    # The head above the row: it names the period the tiles quote and says the
    # tiles are the chart's selector. Rendering the tiles must not eat it --
    # renderSummary clears the inner container, never the section.
    assert page.locator("#volumeSummary .summary-head h3").is_visible()
    # .lower(): the pill is uppercased in CSS, like every other .label.
    assert page.locator(
        "#volumeSummary .summary-period"
    ).inner_text().strip().lower() == "latest 4 weeks"
    note = page.locator("#volumeSummary .summary-note").inner_text().lower()
    # The half that is true whatever the history holds. (The comparison half is
    # conditional -- this fixture only seeds ~4 weeks, so there is no preceding
    # window to compare against; see the 12-week test below.)
    assert "totals sum the latest four weekly buckets" in note, note
    assert "plot that metric in the chart below" in note, (
        f"note does not say the tiles are the selector: {note}"
    )

    tiles = page.locator("#volumeSummary .metric-tile")
    assert tiles.count() == 4, f"expected four metric tiles, got {tiles.count()}"
    # And they live inside the cards container, not loose in the section.
    assert page.locator("#volumeSummaryTiles .metric-tile").count() == 4
    pressed = page.locator('#volumeSummary .metric-tile[aria-pressed="true"]')
    assert pressed.count() == 1, "exactly one tile must be pressed at a time"

    # Every tile carries a drawn sparkline, not an empty <svg></svg>.
    sparks = page.evaluate(
        """() => Array.from(
            document.querySelectorAll('#volumeSummary .metric-tile')
        ).map(tile => {
            const svg = tile.querySelector('svg.sparkline');
            if (!svg) return {ok: false, why: 'tile has no sparkline'};
            const poly = svg.querySelector('polyline');
            const path = svg.querySelector('path');
            const box = svg.getBoundingClientRect();
            const pts = poly ? (poly.getAttribute('points') || '') : '';
            const d = path ? (path.getAttribute('d') || '') : '';
            return {
                ok: pts.split(' ').length > 1 && d.length > 20
                    && box.width > 10 && box.height > 5,
                key: tile.dataset.key, points: pts.length, d: d.length,
                w: box.width, h: box.height,
            };
        })"""
    )
    for spark in sparks:
        assert spark["ok"], f"tile sparkline not drawn: {spark}"

    # Pressing an unpressed tile moves the selection AND repaints the chart.
    before = page.evaluate(
        """() => Chart.getChart(
            document.getElementById('volumeChart')).options.scales.y.title.text"""
    )
    # Resolve the target by key before clicking: a locator on
    # [aria-pressed="false"] re-queries after the click and would silently
    # point at a different tile.
    other_key = page.locator(
        '#volumeSummary .metric-tile[aria-pressed="false"]'
    ).first.get_attribute("data-key")
    other = page.locator(f'#volumeSummary .metric-tile[data-key="{other_key}"]')
    other.click()
    page.wait_for_timeout(150)

    assert other.get_attribute("aria-pressed") == "true"
    assert page.locator(
        '#volumeSummary .metric-tile[aria-pressed="true"]'
    ).count() == 1
    after = page.evaluate(
        """() => Chart.getChart(
            document.getElementById('volumeChart')).options.scales.y.title.text"""
    )
    assert after != before, (
        f"clicking the {other_key} tile left the chart on {before}"
    )
    state = _canvas_is_painted(page, "volumeChart")
    assert state["ok"], f"#volumeChart blank after switching metric: {state}"

    _assert_clean(console_errors, "/volume")


def test_volume_hero_chart_ignores_a_near_zero_drag(
        page, live_server, console_errors):
    """A ~0px drag on the chart is a click, not a range selection.

    Below the 2-bucket floor `onDragZoom` must leave winStart/winEnd (and the
    preset highlight) untouched AND cancel the zoom plugin's own transform --
    otherwise the chart sits visually zoomed to a state the module's window
    disagrees with, recoverable only via Reset zoom or a preset.
    """
    page.goto(f"{live_server.base}/volume")
    _wait_for_charts(page, "volumeChart")

    canvas = page.locator("#volumeChart")
    box = canvas.bounding_box()
    mid_y = box["y"] + box["height"] / 2
    start_x = box["x"] + box["width"] / 2

    before = page.evaluate(
        """() => Chart.getChart(document.getElementById('volumeChart'))
            .data.labels.slice()"""
    )
    active_before = page.locator(
        '#volumeControls .range-btn.active'
    ).count()

    # A near-0px drag: down, move 1px, up.
    page.mouse.move(start_x, mid_y)
    page.mouse.down()
    page.mouse.move(start_x + 1, mid_y)
    page.mouse.up()
    page.wait_for_timeout(150)

    after = page.evaluate(
        """() => Chart.getChart(document.getElementById('volumeChart'))
            .data.labels.slice()"""
    )
    assert after == before, "a near-0px drag re-windowed the chart"
    # Not left in a visually-zoomed state either: the x scale should still
    # span the whole label set, not a sliver of it.
    scale_span = page.evaluate(
        """() => {
            const s = Chart.getChart(document.getElementById('volumeChart'))
                .scales.x;
            return s.max - s.min;
        }"""
    )
    assert scale_span >= before.__len__() - 1.5, (
        f"chart left visually zoomed after a near-0px drag: span={scale_span}"
    )
    assert page.locator('#volumeControls .range-btn.active').count() == \
        active_before

    # A genuine drag still re-windows as before.
    page.mouse.move(start_x, mid_y)
    page.mouse.down()
    page.mouse.move(start_x + box["width"] / 3, mid_y)
    page.mouse.up()
    page.wait_for_timeout(150)

    zoomed = page.evaluate(
        """() => Chart.getChart(document.getElementById('volumeChart'))
            .data.labels.slice()"""
    )
    assert len(zoomed) < len(before), (
        f"a genuine drag did not re-window: before={len(before)} "
        f"after={len(zoomed)}"
    )

    _assert_clean(console_errors, "/volume drag-zoom")


def _stub_volume_weeks(page, weeks):
    page.route(
        "**/api/volume",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"weeks": weeks}),
        ),
    )


def test_volume_summary_note_states_the_comparison_when_one_was_made(
        page, live_server, console_errors):
    """With a full preceding window the note owns the comparison the tiles make.

    The tiles quote a period ("vs prev 4") the page otherwise never names, so
    the head has to name it -- but only when it is true.
    """
    weeks = []
    monday = dt.date(2026, 1, 5)
    for i in range(12):
        d = monday + dt.timedelta(weeks=i)
        weeks.append({
            "week_start": d.isoformat(),
            "hours": 5 + i, "tss": 300 + i * 10,
            "distance_km": 120 + i * 5, "calories": 2000 + i * 50,
        })
    _stub_volume_weeks(page, weeks)
    page.goto(f"{live_server.base}/volume")
    _wait_for_charts(page, "volumeChart")

    note = page.locator("#volumeSummary .summary-note").inner_text().lower()
    assert "preceding four" in note, f"note does not state the baseline: {note}"
    assert "plot that metric in the chart below" in note, note
    # ...and the tiles really are quoting that comparison.
    assert "vs prev 4" in page.locator(
        "#volumeSummary .metric-tile"
    ).first.inner_text().lower()

    _assert_clean(console_errors, "/volume 12-week history")


def test_volume_tile_reports_no_baseline_for_all_zero_history(
        page, live_server, console_errors):
    """An all-zero history must not claim '0% vs prev 4' -- that percentage
    (0/0) is undefined, not zero.
    """
    weeks = []
    monday = dt.date(2026, 1, 5)
    for i in range(8):
        d = monday + dt.timedelta(weeks=i)
        weeks.append({
            "week_start": d.isoformat(),
            "hours": 0, "tss": 0, "distance_km": 0, "calories": 0,
        })
    page.route(
        "**/api/volume",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"weeks": weeks}),
        ),
    )
    page.goto(f"{live_server.base}/volume")
    _wait_for_charts(page, "volumeChart")

    tiles = page.locator("#volumeSummary .metric-tile")
    assert tiles.count() == 4
    for i in range(tiles.count()):
        text = tiles.nth(i).inner_text().lower()
        assert "0%" not in text, f"all-zero history reported a percentage: {text}"
        assert "vs prev 4" not in text, (
            f"all-zero history still compared against a zero baseline: {text}"
        )
        assert "no baseline" in text, f"tile did not explain the zero baseline: {text}"

    # ...and the note must not assert the comparison the tiles just denied,
    # while still saying what a tile does.
    note = page.locator("#volumeSummary .summary-note").inner_text().lower()
    assert "preceding four" not in note, (
        f"note claimed a comparison no tile could make: {note}"
    )
    assert "totals sum the latest four weekly buckets." in note, (
        f"suppressing the comparison left an ungrammatical note: {note}"
    )
    assert "plot that metric in the chart below" in note

    _assert_clean(console_errors, "/volume all-zero history")



def test_volume_empty_history_keeps_the_summary_head_hidden(
        page, live_server, console_errors):
    """No weeks at all: the empty hint shows and the summary stays down.

    The section is no longer empty markup -- it now ships a heading, a period
    pill and a note -- so "renderSummary never ran" has to mean an invisible
    section, not a head floating above no tiles.
    """
    _stub_volume_weeks(page, [])
    page.goto(f"{live_server.base}/volume")
    page.wait_for_timeout(800)
    assert page.locator("#volumeEmpty").is_visible()
    assert not page.locator("#volumeSummary").is_visible()
    assert not page.locator("#volumeBlock").is_visible()
    _assert_clean(console_errors, "/volume empty history")


def test_volume_hero_chart_y_axis_floors_at_zero_and_keeps_top_headroom(
        page, live_server, console_errors):
    """No metric may render a sub-zero band, and every metric keeps headroom.

    Hours, TSS, distance and calories are all non-negative, so plot area below
    zero is area every bar is shortened by. It went missing for real: on a
    290-week history the axis drew -5..10 for hours and -100..300 for distance,
    while calories looked fine. The three that broke are the three the API
    reports with decimals; rollingMean's running sum leaves a float residue
    (-1.1e-16) where those decimals cancel across a stretch of zero weeks, and
    a data minimum a hair below zero slips past both `beginAtZero` (which only
    clamps a strictly positive minimum) and `_addGrace` (which only spares a
    minimum of exactly 0). `grace` then takes 6% of the range off it and
    `bounds: "ticks"` rounds that down a whole tick step. Calories was never
    correct-by-design - it is reported as a whole number, so its sums cancel
    exactly and it never grew the residue.

    The series below reproduce that shape: decimals for the three, integers for
    calories, each with a run of zero weeks after real ones. The floor is
    asserted on all four, calories included - it is the one nothing else
    watches.

    The headroom half is not decoration: LATEST_LABEL_PLUGIN writes the latest
    week's value above its own bar and clamps it into the space `grace` leaves.
    Flooring the axis by deleting the grace would pass the first assertion and
    put that label on top of the tallest bar, so the top margin is pinned here
    too. Each series peaks on a value that is already a whole tick step (10 /
    500 / 200 / 5000), so tick rounding alone cannot manufacture that headroom.
    """
    series = {
        "hours": [7.86, 7.78, 7.14, 4.34, 7.77, 2.11, 7.33, 4.54, 5.72,
                  0.0, 0.0, 0.0, 0.0, 0.0, 10.0],
        "tss": [0.0, 0.0, 90.5, 180.5, 89.0, 398.1, 348.2, 68.0, 472.3,
                0.0, 0.0, 0.0, 0.0, 0.0, 500.0],
        "distance_km": [75.5, 120.5, 53.2, 59.7, 70.0, 20.8, 34.4, 131.3, 89.2,
                        0.0, 0.0, 0.0, 0.0, 0.0, 200.0],
        "calories": [0, 3200, 1800, 4100, 900, 2600, 3900, 4400, 2100,
                     0, 0, 0, 0, 0, 5000],
    }
    monday = dt.date(2025, 1, 6)
    weeks = [
        dict({"week_start": (monday + dt.timedelta(weeks=i)).isoformat()},
             **{key: values[i] for key, values in series.items()})
        for i in range(len(series["hours"]))
    ]
    _stub_volume_weeks(page, weeks)
    page.goto(f"{live_server.base}/volume")
    _wait_for_charts(page, "volumeChart")

    # The trailing mean is a mean of non-negative weeks, so it cannot be
    # negative -- and "-0.0" in a tooltip is the visible half of the same bug.
    worst_mean = page.evaluate(
        """() => Math.min.apply(null, Object.values(means).flat())"""
    )
    assert worst_mean >= 0, (
        f"rolling mean went negative (float residue): {worst_mean!r}"
    )

    for key in ["hours", "tss", "distance_km", "calories"]:
        page.locator(f'#volumeSummary .metric-tile[data-key="{key}"]').click()
        page.wait_for_timeout(150)
        axis = page.evaluate(
            """() => {
                const c = Chart.getChart(document.getElementById('volumeChart'));
                const y = c.scales.y;
                const values = c.data.datasets
                    .flatMap(d => d.data).filter(v => v != null);
                return {
                    min: y.min, max: y.max,
                    firstTick: y.ticks.length ? y.ticks[0].value : null,
                    dataMax: Math.max.apply(null, values),
                };
            }"""
        )
        assert axis["min"] == 0, f"{key} y axis dips below zero: {axis}"
        assert axis["firstTick"] >= 0, (
            f"{key} y axis draws a negative tick: {axis}"
        )
        assert axis["max"] >= axis["dataMax"] * 1.05, (
            f"{key} y axis left no headroom for the latest-value label: {axis}"
        )

    # ...and the floor must not depend on the data being pristine. Feed the
    # live chart the residue rollingMean no longer produces: the axis is the
    # last line of defence and has to hold on its own.
    forced = page.evaluate(
        """() => {
            const c = Chart.getChart(document.getElementById('volumeChart'));
            c.data.datasets[1].data[0] = -1.1e-16;
            c.update('none');
            const y = c.scales.y;
            return {min: y.min, firstTick: y.ticks[0].value};
        }"""
    )
    assert forced["min"] == 0 and forced["firstTick"] >= 0, (
        f"a -1.1e-16 data point reopened the sub-zero band: {forced}"
    )

    _assert_clean(console_errors, "/volume y-axis floor")


def test_every_nav_page_loads_clean(page, live_server, console_errors):
    """Every top-level nav page: HTTP 200, expected heading, zero JS errors."""
    failures = []
    for path in NAV_PAGES:
        del console_errors[:]
        response = page.goto(f"{live_server.base}{path}")
        page.wait_for_load_state("networkidle")
        if response.status >= 400:
            failures.append(f"{path}: HTTP {response.status}")
        if page.locator("main h2").count() == 0:
            failures.append(f"{path}: page rendered no <h2> heading")
        for err in console_errors:
            failures.append(f"{path}: {err}")
    assert not failures, "nav pages reported problems:\n" + "\n".join(failures)


def test_ride_stop_ends_the_ride_through_an_in_page_dialog(
    page, live_server, console_errors
):
    """A rider must always be able to end a ride from the page.

    Both Stop buttons used to be gated on ``window.confirm()``. Browsers
    suppress that dialog routinely -- most often once "Prevent this page from
    creating additional dialogs" has been ticked on an earlier one -- and a
    suppressed confirm() returns false, which the handler could not tell from
    the rider pressing Cancel. It returned silently, so both buttons were
    indistinguishable from dead while the ride stayed live and the trainer kept
    holding its target.

    Playwright dismisses browser dialogs, so this test runs in exactly that
    environment: against the old confirm()-gated code the ride never ends here.
    """
    browser_dialogs = []
    page.on(
        "dialog",
        lambda d: (browser_dialogs.append(d.type), d.dismiss()),
    )

    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#simBtn")
    page.wait_for_selector("#stopBtn:not([disabled])", timeout=15_000)

    # Cancelling leaves the ride alone.
    page.click("#stopBtn")
    page.wait_for_selector("#endRideDialog[open]", timeout=10_000)
    assert page.locator("#endRideCancelBtn").is_visible()
    page.click("#endRideCancelBtn")
    page.wait_for_selector(
        "#endRideDialog:not([open])", state="attached", timeout=10_000
    )
    assert page.locator("#stopBtn").is_enabled(), "cancel ended the ride"

    # Confirming actually ends it: back to idle, which is what re-disables the
    # button. No browser-level dialog was involved at any point.
    page.click("#stopBtn")
    page.wait_for_selector("#endRideDialog[open]", timeout=10_000)
    page.click("#endRideConfirmBtn")
    page.wait_for_selector(
        "#endRideDialog:not([open])", state="attached", timeout=10_000
    )
    page.wait_for_selector("#stopBtn[disabled]", timeout=15_000)

    assert browser_dialogs == [], f"a browser dialog was used: {browser_dialogs}"
    _assert_clean(console_errors, "/ride stop")


def test_ride_ramp_test_accept_dismisses_the_result_dialog(
    page, live_server, console_errors
):
    """Accepting a valid result saves it and dismisses the modal."""
    page.add_init_script(
        """
        (() => {
            const NativeWebSocket = window.WebSocket;
            function Tracked(url, protocols) {
                const socket = protocols === undefined
                    ? new NativeWebSocket(url) : new NativeWebSocket(url, protocols);
                let handler = null;
                Object.defineProperty(socket, 'onmessage', {
                    configurable: true,
                    get() { return handler; },
                    set(fn) { handler = fn; },
                });
                socket.__deliver = (frame) => {
                    if (handler) handler({data: JSON.stringify(frame)});
                };
                window.__rampSocket = socket;
                return socket;
            }
            Tracked.prototype = NativeWebSocket.prototype;
            ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'].forEach(
                (key) => { Tracked[key] = NativeWebSocket[key]; });
            window.WebSocket = Tracked;

            const nativeFetch = window.fetch;
            window.__rampAcceptRequests = [];
            window.fetch = (input, init) => {
                if (input === '/api/ftp/ramp-test/accept') {
                    window.__rampAcceptRequests.push(JSON.parse(init.body));
                    return Promise.resolve(new Response(JSON.stringify({
                        ftp: 211.5, date: '2026-08-29',
                    }), {status: 200, headers: {'Content-Type': 'application/json'}}));
                }
                return nativeFetch(input, init);
            };
        })();
        """
    )
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#simBtn")
    page.wait_for_function("() => window.__rampSocket && window.__rampSocket.__deliver")
    page.evaluate(
        """() => window.__rampSocket.__deliver({
            status: 'finished', elapsed: 120, power: 0, target_watts: 0,
            cadence: null, hr: null, progress: 1, segment_index: 0,
            segment_count: 1,
            ramp_test: {offer: true, ftp: 211.5, activity_id: 42,
                        completed_ramp: true, disagreement: false,
                        message: 'Ramp test complete.'}
        })"""
    )
    page.wait_for_selector("#rampTestDialog[open]")
    page.click("#rampTestAcceptBtn")
    page.wait_for_selector("#rampTestDialog:not([open])", state="attached")
    assert page.evaluate("window.__rampAcceptRequests") == [{"activity_id": 42}]
    assert page.locator("#rampTestStatus").inner_text() == "FTP set to 212 W on 2026-08-29."
    assert page.locator("#rampTestAcceptBtn").is_hidden()
    # The dialog is gone, so the outcome stays on the page.
    notice = page.locator("#rampTestNotice")
    assert notice.is_visible()
    assert notice.inner_text() == "FTP set to 212 W on 2026-08-29."
    _assert_clean(console_errors, "/ride ramp test accept")


_RAMP_REPLIES_INIT = """
(() => {
    const NativeWebSocket = window.WebSocket;
    function Tracked(url, protocols) {
        const socket = protocols === undefined
            ? new NativeWebSocket(url) : new NativeWebSocket(url, protocols);
        let handler = null;
        Object.defineProperty(socket, 'onmessage', {
            configurable: true,
            get() { return handler; },
            set(fn) { handler = fn; },
        });
        socket.__deliver = (frame) => {
            if (handler) handler({data: JSON.stringify(frame)});
        };
        window.__rampSocket = socket;
        return socket;
    }
    Tracked.prototype = NativeWebSocket.prototype;
    ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'].forEach(
        (key) => { Tracked[key] = NativeWebSocket[key]; });
    window.WebSocket = Tracked;

    const nativeFetch = window.fetch;
    window.__rampAcceptRequests = [];
    window.__rampReplies = [];
    window.fetch = (input, init) => {
        if (input === '/api/ftp/ramp-test/accept') {
            window.__rampAcceptRequests.push(JSON.parse(init.body));
            const reply = window.__rampReplies.shift();
            return Promise.resolve(new Response(JSON.stringify(reply.body), {
                status: reply.status,
                headers: {'Content-Type': 'application/json'}}));
        }
        return nativeFetch(input, init);
    };
})();
"""


def _finish_ramp(page, live_server, replies):
    page.add_init_script(_RAMP_REPLIES_INIT)
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.evaluate("(r) => { window.__rampReplies = r; }", replies)
    page.click("#simBtn")
    page.wait_for_function("() => window.__rampSocket && window.__rampSocket.__deliver")
    page.evaluate(
        """() => window.__rampSocket.__deliver({
            status: 'finished', elapsed: 120, power: 0, target_watts: 0,
            cadence: null, hr: null, progress: 1, segment_index: 0,
            segment_count: 1,
            ramp_test: {offer: true, ftp: 211.5, activity_id: 42,
                        completed_ramp: true, disagreement: false,
                        message: 'Ramp test complete.'}
        })"""
    )
    page.wait_for_selector("#rampTestDialog[open]")


def test_ride_ramp_test_accept_disclosure_stays_after_the_dialog_closes(
    page, live_server, console_errors
):
    """The "dated today" and "cleared" disclosures used to be written into the
    dialog that closed the same moment."""
    _finish_ramp(page, live_server, [{"status": 200, "body": {
        "ftp": 211.5, "date": "2026-08-29", "ride_date": "2026-08-27",
        "cleared_override": 245, "replaced": None}}])
    page.click("#rampTestAcceptBtn")
    page.wait_for_selector("#rampTestDialog:not([open])", state="attached")
    notice = page.locator("#rampTestNotice")
    assert notice.is_visible()
    text = notice.inner_text()
    assert text.startswith("FTP set to 212 W on 2026-08-29.")
    assert "dated today, not the test's 2026-08-27" in text
    assert "typed Settings FTP of 245 W was cleared" in text
    _assert_clean(console_errors, "/ride ramp test disclosure")


def test_ride_ramp_test_older_than_the_current_ftp_asks_before_using_it(
    page, live_server, console_errors
):
    _finish_ramp(page, live_server, [
        {"status": 409, "body": {
            "error": "x", "needs_confirmation": True,
            "ride_date": "2026-07-01", "current_ftp": 280,
            "current_date": "2026-08-29"}},
        {"status": 200, "body": {
            "ftp": 211.5, "date": "2026-08-29", "ride_date": "2026-07-01"}},
    ])
    page.click("#rampTestAcceptBtn")
    status = page.locator("#rampTestStatus")
    status.filter(has_text="Use the older result anyway?").wait_for()
    assert status.inner_text() == (
        "This test is from 2026-07-01; your FTP was set to 280 W since. "
        "Use the older result anyway?")
    # Nothing saved yet: the dialog stays, and the page says nothing.
    assert page.locator("#rampTestDialog[open]").count() == 1
    assert page.locator("#rampTestNotice").is_hidden()
    accept = page.locator("#rampTestAcceptBtn")
    assert accept.inner_text() == "Use the older result"
    accept.click()
    page.wait_for_selector("#rampTestDialog:not([open])", state="attached")
    assert page.evaluate("window.__rampAcceptRequests") == [
        {"activity_id": 42}, {"activity_id": 42, "confirm_older": True}]
    assert page.locator("#rampTestNotice").inner_text().startswith(
        "FTP set to 212 W on 2026-08-29.")
    _assert_clean(console_errors, "/ride ramp test older confirm")


# The post-ride prompt. The socket is wrapped as in the ramp test so a real
# ride's finished frame (not a simulation's) can be delivered; the RPE route is
# answered from a queue so the working state, the outcome and a failure can
# each be observed.
_RIDE_DONE_INIT = """
(() => {
    const NativeWebSocket = window.WebSocket;
    function Tracked(url, protocols) {
        const socket = protocols === undefined
            ? new NativeWebSocket(url) : new NativeWebSocket(url, protocols);
        let handler = null;
        Object.defineProperty(socket, 'onmessage', {
            configurable: true,
            get() { return handler; },
            set(fn) { handler = fn; },
        });
        socket.__deliver = (frame) => {
            if (handler) handler({data: JSON.stringify(frame)});
        };
        // The real simulation behind this socket ends and closes within a
        // second; keep that close from the page so frames delivered after a
        // realistic tick gap are still read, as they are on a live ride.
        let closeHandler = null;
        Object.defineProperty(socket, 'onclose', {
            configurable: true,
            get() { return closeHandler; },
            set(fn) { closeHandler = fn; },
        });
        window.__rideSocket = socket;
        return socket;
    }
    Tracked.prototype = NativeWebSocket.prototype;
    ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'].forEach(
        (key) => { Tracked[key] = NativeWebSocket[key]; });
    window.WebSocket = Tracked;

    const nativeFetch = window.fetch;
    window.__rpeRequests = [];
    window.__rpeReplies = [];
    window.__releaseRpe = null;
    window.fetch = (input, init) => {
        if (typeof input === 'string' && /^\\/api\\/activity\\/\\d+\\/rpe$/.test(input)) {
            window.__rpeRequests.push({url: input, body: JSON.parse(init.body)});
            const reply = window.__rpeReplies.shift() || {status: 200, body: {}};
            return new Promise((resolve) => {
                window.__releaseRpe = () => resolve(new Response(
                    typeof reply.body === 'string' ? reply.body : JSON.stringify(reply.body),
                    {status: reply.status, headers: {
                        'Content-Type': reply.contentType || 'application/json'}}));
            });
        }
        return nativeFetch(input, init);
    };
})();
"""

_FINISHED_FRAME = {
    "status": "finished", "elapsed": 2712, "power": 0, "target_watts": 0,
    "cadence": None, "hr": None, "progress": 1, "segment_index": 0,
    "segment_count": 1, "name": "Threshold 3x10", "activity_id": 42,
    "workout_id": 7, "started": True,
}

_FTP_MOVED = {
    "id": 42, "rpe": 6, "rated": "plan", "tunes_ftp": True,
    "ftp_feedback_applied": True, "ftp_before": 200.0, "ftp_after": 210.0,
    "ftp_changed": True, "ftp_suggestion": None,
}


def _open_ride_for_finish(page, live_server):
    page.add_init_script(_RIDE_DONE_INIT)
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#simBtn")
    page.wait_for_function("() => window.__rideSocket && window.__rideSocket.__deliver")


def _deliver(page, frame):
    page.evaluate("(f) => window.__rideSocket.__deliver(f)", frame)


def test_ride_finish_prompts_for_rpe_and_shows_the_recalculation(
    page, live_server, console_errors
):
    """A finished ride opens "Ride complete"; an RPE saves and recalculates."""
    _open_ride_for_finish(page, live_server)
    page.evaluate("(r) => window.__rpeReplies.push({status: 200, body: r})", _FTP_MOVED)
    # The loop's own finished frame, then the closing one: one prompt.
    _deliver(page, _FINISHED_FRAME)
    _deliver(page, _FINISHED_FRAME)
    page.wait_for_selector("#rideDoneDialog[open]")
    assert page.locator("#rideDoneTitle").inner_text() == "Ride complete"
    assert "Threshold 3x10" in page.locator("#rideDoneSummary").inner_text()
    assert page.locator("#rideDoneRpeButtons .rpe-btn").count() == 10
    assert page.locator("#rideDoneCloseBtn").is_visible()
    assert page.locator("#rideDoneRetryBtn").is_hidden()
    assert page.locator("#rideDoneWorking").is_hidden()

    page.click('#rideDoneRpeButtons .rpe-btn[data-rpe="6"]')
    # Held in flight: the working state with its animation is on screen.
    page.wait_for_selector("#rideDoneWorking:not([hidden])")
    assert "saving your rating" in page.locator("#rideDoneWorking").inner_text().lower()
    assert page.evaluate(
        "getComputedStyle(document.querySelector('.ride-done-pulse .spinner'))"
        ".animationName") == "ride-spin"
    assert page.locator('#rideDoneRpeButtons .rpe-btn[data-rpe="1"]').is_disabled()
    page.evaluate("window.__releaseRpe()")
    page.wait_for_selector("#rideDoneWorking[hidden]", state="attached")
    status = page.locator("#rideDoneStatus").inner_text()
    assert "RPE 6/10 saved." in status
    # No rating changes FTP, so the prompt never says one did, even if a
    # reply claims it (#540 revision 9 removed that branch).
    assert "FTP updated" not in status and "210 W" not in status
    assert page.locator('#rideDoneRpeButtons .rpe-btn[data-rpe="6"]').get_attribute(
        "aria-pressed") == "true"
    assert page.evaluate("window.__rpeRequests") == [
        {"url": "/api/activity/42/rpe", "body": {"rpe": 6}}]
    assert page.locator("#rideDoneDialog").evaluate("d => d.open") is True
    page.click("#rideDoneSkipBtn")
    page.wait_for_selector("#rideDoneDialog:not([open])", state="attached")
    _assert_clean(console_errors, "/ride finish rpe")


def test_ride_finish_prompt_closes_from_the_corner_x_without_rating(
    page, live_server, console_errors
):
    _open_ride_for_finish(page, live_server)
    _deliver(page, _FINISHED_FRAME)
    page.wait_for_selector("#rideDoneDialog[open]")
    page.click("#rideDoneCloseBtn")
    page.wait_for_selector("#rideDoneDialog:not([open])", state="attached")
    _deliver(page, _FINISHED_FRAME)  # a late duplicate must not reopen it
    page.wait_for_timeout(800)
    assert page.locator("#rideDoneDialog").evaluate("d => d.open") is False
    assert page.evaluate("window.__rpeRequests") == []
    _assert_clean(console_errors, "/ride finish close")


def test_ride_finish_rpe_failure_offers_a_retry(page, live_server, console_errors):
    _open_ride_for_finish(page, live_server)
    page.evaluate(
        "(r) => { window.__rpeReplies.push({status: 500, body: {error: 'boom'}});"
        " window.__rpeReplies.push({status: 200, body: r}); }", _FTP_MOVED)
    _deliver(page, _FINISHED_FRAME)
    page.wait_for_selector("#rideDoneDialog[open]")
    page.click('#rideDoneRpeButtons .rpe-btn[data-rpe="6"]')
    page.wait_for_function("() => window.__rpeRequests.length === 1")
    page.evaluate("window.__releaseRpe()")
    page.wait_for_selector("#rideDoneRetryBtn:not([hidden])")
    assert page.locator("#rideDoneStatus").inner_text() == "boom"
    page.click("#rideDoneRetryBtn")
    page.wait_for_function("() => window.__rpeRequests.length === 2")
    page.evaluate("window.__releaseRpe()")
    page.wait_for_function(
        "() => document.getElementById('rideDoneStatus').textContent"
        ".includes('RPE 6/10 saved.')")
    assert page.locator("#rideDoneRetryBtn").is_hidden()
    assert [r["body"] for r in page.evaluate("window.__rpeRequests")] == [
        {"rpe": 6}, {"rpe": 6}]
    _assert_clean(console_errors, "/ride finish retry")


def test_ride_finish_prompt_follows_the_ramp_test_result(
    page, live_server, console_errors
):
    _open_ride_for_finish(page, live_server)
    frame = dict(_FINISHED_FRAME, ramp_test={
        "offer": True, "ftp": 211.5, "activity_id": 42, "completed_ramp": True,
        "disagreement": False, "message": "Ramp test complete."})
    _deliver(page, _FINISHED_FRAME)
    _deliver(page, frame)  # only the closing frame carries the result
    page.wait_for_selector("#rampTestDialog[open]")
    assert page.locator("#rideDoneDialog").evaluate("d => d.open") is False
    page.click("#rampTestDismissBtn")
    page.wait_for_selector("#rideDoneDialog[open]")
    assert page.locator("#rideDoneRpeButtons .rpe-btn").count() == 10
    _assert_clean(console_errors, "/ride ramp then rpe")


_RAMP_RESULT = {
    "offer": True, "ftp": 211.5, "activity_id": 42, "completed_ramp": True,
    "disagreement": False, "message": "Ramp test complete."}


def test_ride_finish_late_ramp_result_still_shows_and_defers_the_prompt(
    page, live_server, console_errors
):
    """A ramp test that ends on a stop sends a plain finished frame from the
    tick, then the closing frame about a second later. If the result only
    rides on the second, the prompt is already up: the ramp-test offer must
    still appear, and the unanswered RPE prompt must come back after it."""
    _open_ride_for_finish(page, live_server)
    _deliver(page, _FINISHED_FRAME)
    page.wait_for_selector("#rideDoneDialog[open]")
    page.wait_for_timeout(1000)  # the server's tick gap, past the settle window
    _deliver(page, dict(_FINISHED_FRAME, ramp_test=_RAMP_RESULT))
    page.wait_for_selector("#rampTestDialog[open]")
    assert page.locator("#rideDoneDialog").evaluate("d => d.open") is False
    page.click("#rampTestDismissBtn")
    page.wait_for_selector("#rideDoneDialog[open]")
    assert page.locator("#rideDoneRpeButtons .rpe-btn").count() == 10
    _assert_clean(console_errors, "/ride late ramp before rating")


def test_ride_finish_late_ramp_result_after_rating_keeps_the_outcome(
    page, live_server, console_errors
):
    _open_ride_for_finish(page, live_server)
    page.evaluate("(r) => window.__rpeReplies.push({status: 200, body: r})", _FTP_MOVED)
    _deliver(page, _FINISHED_FRAME)
    page.wait_for_selector("#rideDoneDialog[open]")
    page.click('#rideDoneRpeButtons .rpe-btn[data-rpe="6"]')
    page.wait_for_function("() => window.__rpeRequests.length === 1")
    page.evaluate("window.__releaseRpe()")
    page.wait_for_function(
        "() => document.getElementById('rideDoneStatus').textContent"
        ".includes('RPE 6/10 saved.')")
    page.wait_for_timeout(1000)
    _deliver(page, dict(_FINISHED_FRAME, ramp_test=_RAMP_RESULT))
    page.wait_for_selector("#rampTestDialog[open]")
    # The rated prompt stays, under the ramp-test dialog, with its outcome.
    assert page.locator("#rideDoneDialog").evaluate("d => d.open") is True
    page.click("#rampTestDismissBtn")
    page.wait_for_selector("#rampTestDialog:not([open])", state="attached")
    assert "RPE 6/10 saved." in page.locator("#rideDoneStatus").inner_text()
    _assert_clean(console_errors, "/ride late ramp after rating")


def test_ride_finish_rating_on_rider_owned_ftp_points_to_weekly_check(
    page, live_server, console_errors
):
    """A typed or ramp-tested FTP: the rating feeds wattracker's suggestion."""
    _open_ride_for_finish(page, live_server)
    page.evaluate("(r) => window.__rpeReplies.push({status: 200, body: r})", dict(
        _FTP_MOVED, ftp_after=200.0, ftp_changed=False, ftp_weekly=True,
        ftp_evidence_banked=True))
    _deliver(page, _FINISHED_FRAME)
    page.wait_for_selector("#rideDoneDialog[open]")
    page.click('#rideDoneRpeButtons .rpe-btn[data-rpe="6"]')
    page.wait_for_function("() => window.__rpeRequests.length === 1")
    page.evaluate("window.__releaseRpe()")
    page.wait_for_function(
        "() => document.getElementById('rideDoneStatus').textContent"
        ".includes(\"wattracker's suggestion\")")
    status = page.locator("#rideDoneStatus").inner_text()
    assert "weekly FTP check" in status
    assert "counts toward FTP" not in status
    _assert_clean(console_errors, "/ride weekly-check copy")


def test_ride_finish_rating_on_an_unmatched_ride_points_to_weekly_check(
    page, live_server, console_errors
):
    """#540 revision 7: a ride not matched to a workout used to say "FTP is
    unchanged", but its rating still feeds the weekly check's RPE signal."""
    _open_ride_for_finish(page, live_server)
    page.evaluate("(r) => window.__rpeReplies.push({status: 200, body: r})", dict(
        _FTP_MOVED, rated="activity", tunes_ftp=False, ftp_after=200.0,
        ftp_changed=False, ftp_feedback_applied=False, ftp_weekly=True))
    _deliver(page, _FINISHED_FRAME)
    page.wait_for_selector("#rideDoneDialog[open]")
    page.click('#rideDoneRpeButtons .rpe-btn[data-rpe="6"]')
    page.wait_for_function("() => window.__rpeRequests.length === 1")
    page.evaluate("window.__releaseRpe()")
    page.wait_for_function(
        "() => document.getElementById('rideDoneStatus').textContent"
        ".includes('RPE 6/10 saved.')")
    status = page.locator("#rideDoneStatus").inner_text()
    assert ("feeds wattracker's suggestion at your next weekly FTP check"
            in status)
    assert "not matched to a planned workout" not in status
    assert "FTP is unchanged" not in status
    _assert_clean(console_errors, "/ride unmatched weekly-check copy")


def test_ride_finish_login_page_reply_is_not_reported_as_saved(
    page, live_server, console_errors
):
    """An expired session is redirected to the login page: a 200 of HTML.
    That is not a saved rating, and must offer Retry rather than claim one."""
    _open_ride_for_finish(page, live_server)
    page.evaluate("""() => window.__rpeReplies.push({status: 200,
        contentType: 'text/html; charset=utf-8',
        body: '<!DOCTYPE html><title>Sign in</title>'})""")
    _deliver(page, _FINISHED_FRAME)
    page.wait_for_selector("#rideDoneDialog[open]")
    page.click('#rideDoneRpeButtons .rpe-btn[data-rpe="6"]')
    page.wait_for_function("() => window.__rpeRequests.length === 1")
    page.evaluate("window.__releaseRpe()")
    page.wait_for_selector("#rideDoneRetryBtn:not([hidden])")
    status = page.locator("#rideDoneStatus").inner_text()
    assert "saved" not in status
    assert "undefined" not in status
    _assert_clean(console_errors, "/ride rpe login reply")


def test_ride_finish_reply_for_another_value_is_not_reported_as_saved(
    page, live_server, console_errors
):
    _open_ride_for_finish(page, live_server)
    page.evaluate("(r) => window.__rpeReplies.push({status: 200, body: r})",
                  dict(_FTP_MOVED, rpe=3))
    _deliver(page, _FINISHED_FRAME)
    page.wait_for_selector("#rideDoneDialog[open]")
    page.click('#rideDoneRpeButtons .rpe-btn[data-rpe="6"]')
    page.wait_for_function("() => window.__rpeRequests.length === 1")
    page.evaluate("window.__releaseRpe()")
    page.wait_for_selector("#rideDoneRetryBtn:not([hidden])")
    assert "saved" not in page.locator("#rideDoneStatus").inner_text()
    _assert_clean(console_errors, "/ride rpe mismatched reply")


def test_ride_finish_late_failure_from_a_previous_ride_cannot_retry_it(
    page, live_server, console_errors
):
    """Rider rates, closes the dialog and starts another ride while that
    request is still out. Its late failure must not put a Retry for the old
    activity into the new ride's dialog."""
    _open_ride_for_finish(page, live_server)
    page.evaluate(
        "() => window.__rpeReplies.push({status: 500, body: {error: 'boom'}})")
    _deliver(page, _FINISHED_FRAME)
    page.wait_for_selector("#rideDoneDialog[open]")
    page.click('#rideDoneRpeButtons .rpe-btn[data-rpe="6"]')
    page.wait_for_function("() => window.__rpeRequests.length === 1")
    page.click("#rideDoneCloseBtn")
    page.wait_for_selector("#rideDoneDialog:not([open])", state="attached")

    # The first ride's socket closed as rides do; hand the page that close
    # (the wrapper holds it back) so Simulate opens a fresh ride.
    page.evaluate("() => { const s = window.__rideSocket;"
                  " window.__firstSocket = s; if (s.onclose) s.onclose({}); }")
    page.wait_for_selector("#simBtn:not([disabled])")
    page.click("#simBtn")
    page.wait_for_function("() => window.__rideSocket !== window.__firstSocket")
    _deliver(page, dict(_FINISHED_FRAME, activity_id=43, name="Second ride"))
    page.wait_for_selector("#rideDoneDialog[open]")
    page.evaluate("window.__releaseRpe()")  # the first ride's failure lands
    page.wait_for_timeout(1000)
    assert page.locator("#rideDoneRetryBtn").is_hidden()
    assert "boom" not in page.locator("#rideDoneStatus").inner_text()
    assert page.locator('#rideDoneRpeButtons .rpe-btn[data-rpe="1"]').is_enabled()
    assert page.evaluate("window.__rpeRequests.length") == 1
    _assert_clean(console_errors, "/ride stale retry")


@pytest.mark.parametrize("banked", [False, True])
def test_ride_finish_never_says_a_rating_counts_toward_ftp(
    page, live_server, console_errors, banked
):
    """#538 review P3: no rating changes FTP directly, so even a server still
    sending the old ``ftp_evidence_banked`` flag gets no "counts toward FTP"."""
    _open_ride_for_finish(page, live_server)
    page.evaluate("(r) => window.__rpeReplies.push({status: 200, body: r})", dict(
        _FTP_MOVED, ftp_feedback_applied=False, ftp_after=200.0,
        ftp_changed=False, ftp_weekly=False, ftp_evidence_banked=banked))
    _deliver(page, _FINISHED_FRAME)
    page.wait_for_selector("#rideDoneDialog[open]")
    page.click('#rideDoneRpeButtons .rpe-btn[data-rpe="6"]')
    page.wait_for_function("() => window.__rpeRequests.length === 1")
    page.evaluate("window.__releaseRpe()")
    page.wait_for_function(
        "() => document.getElementById('rideDoneStatus').textContent"
        ".includes('RPE 6/10 saved.')")
    status = page.locator("#rideDoneStatus").inner_text()
    assert "counts toward" not in status
    assert "tunes" not in status
    assert "weekly FTP check" not in status
    assert "FTP is unchanged." in status
    _assert_clean(console_errors, "/ride no counts-toward copy")


@pytest.mark.parametrize("feeds", [False, True])
def test_ride_finish_hint_claims_the_weekly_check_only_when_it_will(
    page, live_server, console_errors, feeds
):
    """#538 review P3: the hint used to say "A rating on a verified planned
    workout tunes your FTP." for every saved ride with a workout_id, an
    endurance ride included. It now follows the server's ``rating_feeds_ftp``.
    """
    _open_ride_for_finish(page, live_server)
    _deliver(page, dict(_FINISHED_FRAME, rating_feeds_ftp=feeds))
    page.wait_for_selector("#rideDoneDialog[open]")
    hint = page.locator("#rideDoneRateHint").inner_text()
    assert "tunes" not in hint
    assert ("feeds wattracker's suggestion at your next weekly FTP check"
            in hint) is feeds
    _assert_clean(console_errors, "/ride rating hint")


def test_simulated_ride_finish_says_complete_without_asking_for_rpe(
    page, live_server, console_errors
):
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#simBtn")
    page.wait_for_selector("#rideDoneDialog[open]", timeout=20_000)
    assert page.locator("#rideDoneRate").is_hidden()
    assert "Simulated" in page.locator("#rideDoneStatus").inner_text()
    assert "nothing was saved" in page.locator("#rideDoneStatus").inner_text()
    summary = page.locator("#rideDoneSummary").inner_text()
    assert "simulated" in summary
    assert "ridden" not in summary and "saved" not in summary
    assert page.locator("#rideDoneActivityLink").is_hidden()
    page.keyboard.press("Escape")
    page.wait_for_selector("#rideDoneDialog:not([open])", state="attached")
    _assert_clean(console_errors, "/ride sim finish")


# A ride socket with no server behind it, so a simulation and a real ride can
# each be held open, stopped and closed in turn on the same page.
_FAKE_RIDE_SOCKET_JS = """
(() => {
    const Native = window.WebSocket;
    window.__rideSockets = [];
    function Fake(url) {
        this.url = url;
        this.readyState = Native.OPEN;
        this.sent = [];
        window.__rideSockets.push(this);
    }
    Fake.prototype.send = function (data) { this.sent.push(data); };
    Fake.prototype.close = function () {
        if (this.readyState === Native.CLOSED) return;
        this.readyState = Native.CLOSED;
        if (this.onclose) this.onclose({});
    };
    ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'].forEach(
        (k) => { Fake[k] = Native[k]; });
    window.WebSocket = Fake;
})();
"""

_REAL_STOP_WORDING = (
    "End the ride now?",
    "The rest of the workout is discarded and the ride is saved.",
    "Finishing the ride and saving...",
)
_SIM_STOP_WORDING = (
    "End the simulation now?",
    "The simulation ends here. Nothing is saved.",
    "Ending the simulation...",
)


_CONNECTED = {"status": "connected", "devices": {}, "erg_available": False,
              "erg_enabled": False, "warnings": []}


def _tell_ride_page(page, frame):
    page.evaluate(
        "(f) => window.__rideSockets.at(-1).onmessage({data: JSON.stringify(f)})",
        frame)


@pytest.mark.parametrize("answered", [True, False])
def test_stopping_a_ride_before_it_begins_does_not_look_like_a_saved_one(
    page, live_server, console_errors, monkeypatch, answered
):
    from wattracker.ble import devices as bledevices

    monkeypatch.setattr(bledevices, "bluetooth_available", lambda: (True, "ok"))
    page.add_init_script(_FAKE_RIDE_SOCKET_JS)
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#connectBtn")
    page.click("#stopBtn")
    page.wait_for_selector("#endRideDialog[open]")
    assert "nothing to save" in page.locator("#endRideDialogText").inner_text()
    page.click("#endRideConfirmBtn")
    page.wait_for_function("() => window.__rideSockets.at(-1).sent.length")
    status = page.locator("#connectionStatus")
    assert status.inner_text() == "Stopping before the ride begins..."
    said = "Stopped before the ride began. Nothing was saved."
    if answered:
        _tell_ride_page(page, {"status": "not_started", "message": said})
        assert status.inner_text() == said
        page.evaluate("window.__rideSockets.at(-1).close()")
    else:
        # A connect under way can outlast the page's patience.
        page.wait_for_function(
            "() => window.__rideSockets.at(-1).readyState === 3", timeout=15_000)
    assert status.inner_text() == said
    assert page.locator("#rStatus").inner_text() == "idle"
    assert page.locator("#stopBtn").is_disabled()
    assert page.locator("#connectBtn").is_enabled()
    assert page.locator("#connectBtn").get_attribute("aria-busy") == "false"
    assert page.locator("#rideDoneDialog[open]").count() == 0

    # And the next ride's stop is a real one again.
    page.click("#connectBtn")
    _tell_ride_page(page, _CONNECTED)
    page.click("#stopBtn")
    page.click("#endRideConfirmBtn")
    page.wait_for_function("() => window.__rideSockets.at(-1).sent.length")
    assert status.inner_text() == "Finishing the ride and saving..."
    _assert_clean(console_errors, "/ride stopped before it began")


@pytest.mark.parametrize("native_dialog", [True, False])
def test_ride_stop_wording_says_whether_the_ride_is_saved(
    page, live_server, console_errors, monkeypatch, native_dialog
):
    """Stopping a simulation must not promise a save, and a real ride started
    afterwards on the same page must get its own wording back."""
    from wattracker.ble import devices as bledevices

    monkeypatch.setattr(bledevices, "bluetooth_available", lambda: (True, "ok"))
    page.add_init_script(_FAKE_RIDE_SOCKET_JS)
    confirms = []
    page.on("dialog", lambda d: (confirms.append(d.message), d.accept()))
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    if not native_dialog:
        page.evaluate(
            "document.getElementById('endRideDialog').showModal = undefined")

    rides = [
        ("#simBtn", True, _SIM_STOP_WORDING),
        ("#connectBtn", False, _REAL_STOP_WORDING),
        ("#simBtn", True, _SIM_STOP_WORDING),
    ]
    for start, simulated, (title, text, status) in rides:
        page.click(start)
        page.wait_for_selector("#stopBtn:not([disabled])")
        assert page.evaluate(
            "window.__rideSockets.at(-1).url.includes('sim=1')") is simulated
        if not simulated:
            _tell_ride_page(page, _CONNECTED)
        page.click("#stopBtn")
        if native_dialog:
            page.wait_for_selector("#endRideDialog[open]")
            assert page.locator("#endRideDialogTitle").inner_text() == title
            assert page.locator("#endRideDialogText").inner_text() == text
            page.click("#endRideConfirmBtn")
        page.wait_for_function("() => window.__rideSockets.at(-1).sent.length")
        assert page.locator("#connectionStatus").inner_text() == status
        page.evaluate("window.__rideSockets.at(-1).close()")
        page.wait_for_selector("#stopBtn[disabled]")
    expected = [] if native_dialog else [
        f"{title} {text}" for _start, _sim, (title, text, _status) in rides]
    assert confirms == expected
    _assert_clean(console_errors, "/ride stop wording")


def test_ride_page_says_what_a_starting_ride_is_waiting_for(
    page, live_server, console_errors, monkeypatch
):
    from wattracker.ble import devices as bledevices

    monkeypatch.setattr(bledevices, "bluetooth_available", lambda: (True, "ok"))
    page.add_init_script(_FAKE_RIDE_SOCKET_JS)
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#connectBtn")
    page.evaluate(
        "(f) => window.__rideSockets.at(-1).onmessage({data: JSON.stringify(f)})",
        {"status": "waiting", "message": "Waiting for an upload"})
    assert page.locator(
        "#connectionStatus").inner_text() == "Waiting for an upload"
    assert page.locator("#rStatus").inner_text() == "connecting"
    _assert_clean(console_errors, "/ride waiting")


@pytest.mark.parametrize("first, wording", [
    ("#simBtn", _SIM_STOP_WORDING),
    ("#connectBtn", _REAL_STOP_WORDING),
])
def test_ride_stop_dialog_does_not_outlive_the_ride_it_asked_about(
    page, live_server, console_errors, monkeypatch, first, wording
):
    """A stop dialog left open while a queued connection takes over must close
    without ending the new ride, so its answer and wording cannot carry over."""
    from wattracker.ble import devices as bledevices

    monkeypatch.setattr(bledevices, "bluetooth_available", lambda: (True, "ok"))
    page.add_init_script(_FAKE_RIDE_SOCKET_JS)
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")

    def deliver(frame):
        page.evaluate(
            "(f) => window.__rideSockets.at(-1).onmessage({data: JSON.stringify(f)})",
            frame)

    connected = {"status": "connected", "devices": {"power": "FakePM"},
                 "erg_available": False, "erg_enabled": False, "warnings": []}
    running = {"status": "running", "elapsed": 5, "power": 180,
               "target_watts": 100, "segment_index": 0, "segment_count": 3,
               "progress": 0.1, "intensity_bias": 1}

    page.click(first)
    if first == "#connectBtn":
        deliver(connected)
    deliver(running)
    page.click("#connectBtn")
    page.click("#stopBtn")
    page.wait_for_selector("#endRideDialog[open]")
    assert page.locator("#endRideDialogText").inner_text() == wording[1]

    # The first ride's socket closes and the queued connection opens.
    page.evaluate("window.__rideSockets.at(-1).close()")
    page.wait_for_function("() => window.__rideSockets.length === 2")
    deliver(connected)
    deliver(running)
    page.wait_for_selector("#endRideDialog:not([open])", state="attached")
    assert page.evaluate("window.__rideSockets[1].sent") == []
    assert page.evaluate("window.__rideSockets[1].readyState") == 1
    assert page.locator("#rStatus").inner_text() == "running"

    # Asking again is about the real ride, and does end it.
    page.click("#stopBtn")
    page.wait_for_selector("#endRideDialog[open]")
    assert page.locator("#endRideDialogTitle").inner_text() == _REAL_STOP_WORDING[0]
    assert page.locator("#endRideDialogText").inner_text() == _REAL_STOP_WORDING[1]
    page.click("#endRideConfirmBtn")
    page.wait_for_function("() => window.__rideSockets[1].sent.length === 1")
    assert json.loads(page.evaluate("window.__rideSockets[1].sent[0]")) == {
        "action": "stop"}
    _assert_clean(console_errors, "/ride stop dialog across a handover")


# The ride socket is the only way a "connected" frame reaches the page, and a
# simulated ride never produces one. This wraps the real WebSocket so the real
# ride handler receives a real "connected" frame -- carrying the real workout
# the server just sent -- with the warnings list under test. Injection is
# scheduled from the workout frame rather than driven from the test, so it can
# never land after the simulated ride has closed the socket.
def _inject_connected_frame(page, warnings):
    page.add_init_script(
        """
        (() => {
            const WARNINGS = %s;
            const Native = window.WebSocket;
            function Tracked(url, protocols) {
                const socket = protocols === undefined
                    ? new Native(url) : new Native(url, protocols);
                // The simulation is over in about a second. Hold back what
                // follows the injected frame, so that on a slow machine the
                // ride does not end while the test is still looking at it.
                socket.addEventListener('close', (event) => {
                    if (window.__injected) event.stopImmediatePropagation();
                });
                socket.addEventListener('message', (event) => {
                    if (window.__injected) {
                        event.stopImmediatePropagation();
                        return;
                    }
                    let frame;
                    try { frame = JSON.parse(event.data); } catch (e) { return; }
                    if (frame.status !== 'workout') return;
                    window.__injected = true;
                    window.setTimeout(() => {
                        socket.onmessage({data: JSON.stringify({
                            status: 'connected',
                            devices: {power: 'KICKR CORE', hr: 'TICKR'},
                            erg: false,
                            erg_available: false,
                            erg_enabled: false,
                            prepared: false,
                            warnings: WARNINGS,
                            workout: frame.workout,
                        })});
                    }, 0);
                });
                return socket;
            }
            Tracked.prototype = Native.prototype;
            ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'].forEach(
                (k) => { Tracked[k] = Native[k]; });
            window.WebSocket = Tracked;
        })();
        """
        % json.dumps(warnings)
    )


# How the notice actually looks to the eye, asked of the rendered page rather
# than of the stylesheet. Playwright's is_visible() answers a layout question
# (display / visibility / a box with area) and says nothing about whether a
# rider could see anything: an element at opacity 0, or one whose styling was
# dropped so it renders as bare text merged into the page, passes it happily.
# Both have shipped here before, so this measures perceptibility instead -
# effective opacity down the ancestor chain, the composited colour behind the
# element versus the colour behind its parent, its border, and the contrast of
# its own text. Deliberately no exact colours or lengths: a palette or padding
# change must not fail, an invisible notice must.
_PERCEPTIBILITY_JS = """(selector) => {
    const el = document.querySelector(selector);
    if (!el) return null;
    // Computed colours come back as rgb()/rgba(), and - for anything that went
    // through color-mix() - as "color(srgb r g b / a)" with 0..1 channels.
    // Reading only the first form silently scores every mixed colour as fully
    // transparent, which is how an element with a real background can look
    // like it has none.
    const parse = (value) => {
        const text = value || '';
        let m = text.match(/rgba?\\(([^)]+)\\)/);
        if (m) {
            const p = m[1].split(/[\\s,\\/]+/).filter((s) => s !== '')
                .map((v) => parseFloat(v));
            return [p[0], p[1], p[2], p.length > 3 ? p[3] : 1];
        }
        m = text.match(/color\\(srgb ([^)]+)\\)/);
        if (m) {
            const p = m[1].split(/[\\s\\/]+/).filter((s) => s !== '')
                .map((v) => parseFloat(v));
            return [p[0] * 255, p[1] * 255, p[2] * 255,
                    p.length > 3 ? p[3] : 1];
        }
        return [0, 0, 0, 0];
    };
    const over = (top, bottom) => {
        const a = top[3];
        return [
            top[0] * a + bottom[0] * (1 - a),
            top[1] * a + bottom[1] * (1 - a),
            top[2] * a + bottom[2] * (1 - a),
            1,
        ];
    };
    // Everything painted behind (and including) an element, composited onto
    // the page's own backdrop - the colour an eye actually receives.
    const painted = (start) => {
        const chain = [];
        for (let e = start; e; e = e.parentElement) chain.push(e);
        chain.reverse();
        let acc = parse(getComputedStyle(document.documentElement).backgroundColor);
        if (acc[3] < 1) acc = over(acc, [255, 255, 255, 1]);
        for (const e of chain) acc = over(parse(getComputedStyle(e).backgroundColor), acc);
        return acc;
    };
    const luminance = (c) => {
        const channel = (v) => {
            const s = v / 255;
            return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
        };
        return 0.2126 * channel(c[0]) + 0.7152 * channel(c[1]) + 0.0722 * channel(c[2]);
    };
    const contrast = (a, b) => {
        const la = luminance(a), lb = luminance(b);
        return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05);
    };
    const style = getComputedStyle(el);
    let opacity = 1;
    for (let e = el; e; e = e.parentElement) {
        opacity *= parseFloat(getComputedStyle(e).opacity || '1');
    }
    const behind = painted(el.parentElement);
    const own = painted(el);
    const border = ['Top', 'Right', 'Bottom', 'Left'].reduce((best, side) => {
        const width = parseFloat(style['border' + side + 'Width']) || 0;
        const colour = parse(style['border' + side + 'Color']);
        const strength = width >= 2 ? colour[3] * contrast(
            over(colour, behind), behind) : 0;
        return Math.max(best, strength);
    }, 0);
    const box = el.getBoundingClientRect();
    return {
        opacity: opacity,
        area: [box.width, box.height],
        // How far the element's own surface separates it from the page behind
        // it, and how strong its most visible border is. Either one is enough
        // to set a notice apart; neither means it is not there to look at.
        // The surface is measured as a plain channel distance rather than a
        // luminance ratio: an alert tint over a dark panel is obvious to the
        // eye at almost the same luminance.
        surfaceDelta: Math.max(
            Math.abs(own[0] - behind[0]),
            Math.abs(own[1] - behind[1]),
            Math.abs(own[2] - behind[2])),
        borderStrength: border,
        textContrast: contrast(parse(style.color), own),
    };
}"""


def _perceptibility(page, selector):
    measured = page.evaluate(_PERCEPTIBILITY_JS, selector)
    assert measured is not None, f"{selector} is not in the DOM"
    return measured


def _assert_perceptible(measured, what):
    assert measured["opacity"] > 0.9, f"{what} is painted see-through: {measured}"
    assert measured["area"][0] > 50 and measured["area"][1] > 20, (
        f"{what} has no rendered box: {measured}")
    assert measured["textContrast"] >= 4.5, (
        f"{what}'s text is unreadable on its own background: {measured}")
    assert (
        measured["surfaceDelta"] >= 8 or measured["borderStrength"] >= 1.5
    ), f"{what} is not set apart from the page behind it: {measured}"


def test_ride_sensor_setup_failures_render_a_dismissible_notice(
    page, live_server, console_errors
):
    """A sensor that fails to bind has to be visible ON THE RIDE PAGE.

    The incident: a KICKR selected in the cadence role failed to set up. The
    reason went to the server log only; the page showed an empty cadence field
    and no explanation, so the ride was retried six times. The notice must
    appear next to the readouts, in rider language, and must not take the ride
    away -- the roles that did bind keep running behind it.
    """
    warning = ("Cadence sensor KICKR CORE couldn't be used — it doesn't report "
               "cadence in a way wattracker can read.")
    _inject_connected_frame(page, [warning])

    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#simBtn")
    page.wait_for_selector("#sensorNotice", timeout=15_000)

    notice = page.locator("#sensorNotice")
    assert notice.is_visible()
    assert warning in notice.inner_text()

    # Visible to the eye, not merely present in the layout.
    _assert_perceptible(
        _perceptibility(page, "#sensorNotice"), "the sensor notice"
    )

    # Rendered, next to the readouts, and covering none of them.
    geometry = page.evaluate(
        """() => {
            const notice = document.getElementById('sensorNotice');
            const cards = document.getElementById('rideReadouts');
            // Hit-testing only answers for points inside the viewport.
            notice.scrollIntoView({block: 'center'});
            const n = notice.getBoundingClientRect();
            const c = cards.getBoundingClientRect();
            const readouts = ['rPower', 'rCad', 'rHr'].map((id) => {
                const el = document.getElementById(id);
                const box = el.getBoundingClientRect();
                // Whatever the browser hit-tests at the middle of the number
                // must be the number or something containing it -- never the
                // notice sitting on top of it.
                const hit = document.elementFromPoint(
                    box.left + box.width / 2, box.top + box.height / 2);
                return {
                    id: id,
                    visible: box.width > 0 && box.height > 0,
                    hit: hit ? (hit.id || hit.className || hit.tagName) : null,
                    covered: !hit || !(hit === el || hit.contains(el)),
                };
            });
            return {
                drawn: n.width > 50 && n.height > 20,
                above: n.bottom <= c.top + 1,
                gap: Math.round(c.top - n.bottom),
                readouts: readouts,
            };
        }"""
    )
    assert geometry["drawn"], f"notice has no rendered box: {geometry}"
    assert geometry["above"], f"notice is not beside the readouts: {geometry}"
    assert geometry["gap"] < 60, f"notice is nowhere near the readouts: {geometry}"
    for readout in geometry["readouts"]:
        assert readout["visible"] and not readout["covered"], geometry

    # The ride is live behind the notice: it is a notice, not a blocker.
    assert page.locator("#stopBtn").is_enabled()

    # Dismissible, and dismissing leaves nothing behind.
    page.click("#sensorNoticeDismiss")
    page.wait_for_selector("#sensorNotice", state="detached", timeout=10_000)
    assert page.locator(".sensor-notice").count() == 0
    assert page.locator("#rCad").is_visible()
    assert page.locator("#stopBtn").is_enabled()
    _assert_clean(console_errors, "/ride sensor failure notice")


def test_ride_without_sensor_failures_renders_no_notice_at_all(
    page, live_server, console_errors
):
    """No failures must leave no container: an empty box above the readouts
    reads as "something is wrong" every ride."""
    _inject_connected_frame(page, [])

    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#simBtn")
    page.wait_for_function(
        """() => (document.getElementById('connectionStatus').textContent || '')
                 .indexOf('Connected') !== -1""",
        timeout=15_000,
    )

    leftovers = page.evaluate(
        """() => Array.from(
            document.querySelectorAll('#sensorNotice, .sensor-notice, #sensorNoticeDismiss')
        ).map((el) => el.outerHTML)"""
    )
    assert leftovers == [], f"an empty notice was left in the DOM: {leftovers}"
    assert page.locator("#rCad").is_visible()
    _assert_clean(console_errors, "/ride without sensor failures")


def test_workout_graphs_are_real_svg_elements(page, live_server, console_errors):
    """The graph markup must parse into SVG, not namespace-less unknown nodes.

    profileSvg's output is handed to DOMParser as "image/svg+xml", and XML
    parsing does NOT infer namespaces the way the HTML parser does. Without an
    explicit xmlns the root parses with a null namespace, so the browser builds
    plain Elements instead of SVGSVGElement: nothing renders as a graph, no
    .profile-svg CSS applies, and the <text>/<title> contents are laid out as
    ordinary inline HTML. That is what made a Just Ride card read as one run of
    digits and words at assorted sizes (#72).

    The suite stayed green throughout, because a null-namespace element still
    has a bounding box and still holds path `d` attributes - so every existing
    geometry check passed while nothing was drawn. Identity is the assertion
    that would have caught it.
    """
    page.goto(f"{live_server.base}/ride")
    page.get_by_role("button", name="Just ride", exact=True).click()
    page.wait_for_selector("#rideVariantGrid .ride-variant-card", timeout=10_000)

    report = page.evaluate(
        """() => Array.from(document.querySelectorAll('svg.profile-svg')).map(el => ({
            isSVG: el instanceof SVGSVGElement,
            ns: el.namespaceURI,
            drawn: el.getBoundingClientRect().width > 0
                && el.getBoundingClientRect().height > 0,
        }))"""
    )
    assert report, "no profile graphs on the page"
    assert all(g["isSVG"] for g in report), f"not real SVG elements: {report}"
    assert all(g["ns"] == "http://www.w3.org/2000/svg" for g in report), report
    assert all(g["drawn"] for g in report), f"a graph has no box: {report}"
    _assert_clean(console_errors, "/ride graph namespaces")


def test_just_ride_cards_are_one_per_row_and_legible(page, live_server,
                                                     console_errors):
    """Each shape is its own row, with a thumbnail and short readable fields.

    Side-by-side cards at a 148px minimum squeezed the title to an ellipsis and
    the description to nothing, and the thumbnail's own axis labels collapsed
    into the card text. The card graph is drawn bare for that reason, so it
    must contribute no text at all.
    """
    page.goto(f"{live_server.base}/ride")
    page.get_by_role("button", name="Just ride", exact=True).click()
    page.wait_for_selector("#rideVariantGrid .ride-variant-card", timeout=10_000)

    cards = page.evaluate(
        """() => Array.from(
            document.querySelectorAll('#rideVariantGrid .ride-variant-card')
        ).map(c => {
            const r = c.getBoundingClientRect();
            const svg = c.querySelector('svg.profile-svg');
            const box = svg ? svg.getBoundingClientRect() : null;
            return {
                top: Math.round(r.top), left: Math.round(r.left),
                width: Math.round(r.width),
                thumb: box ? [Math.round(box.width), Math.round(box.height)] : null,
                svgText: svg ? (svg.textContent || '').trim() : '',
                text: (c.innerText || '').trim(),
            };
        })"""
    )
    assert len(cards) >= 2, cards
    # One per row: every card starts at the same x and a distinct y.
    assert len({c["left"] for c in cards}) == 1, f"cards sit side by side: {cards}"
    assert len({c["top"] for c in cards}) == len(cards), f"cards overlap: {cards}"
    for card in cards:
        assert card["thumb"] and card["thumb"][0] > 20 and card["thumb"][1] > 20, card
        # The bare thumbnail contributes no text, so nothing can run together.
        assert card["svgText"] == "", f"thumbnail leaked text: {card['svgText']!r}"
        assert not re.search(r"\d{6,}", card["text"].replace(" ", "")), card["text"]
    _assert_clean(console_errors, "/ride card layout")


# The simulated ride is the only in-browser ride, and its server side never
# reads the socket, so the server's half of the exchange has to come from here.
# This records every outbound frame and then behaves as the ride handler does:
# it clamps and answers a nudge immediately, and it carries the bias on every
# subsequent state frame -- which matters, because a state frame that still
# said 1.0 would wipe the badge a tick later.
def _record_sends_and_answer_intensity(page):
    page.add_init_script(
        """
        (() => {
            window.__sent = [];
            window.__bias = 1;
            const Native = window.WebSocket;
            function Tracked(url, protocols) {
                const socket = protocols === undefined
                    ? new Native(url) : new Native(url, protocols);
                let handler = null;
                Object.defineProperty(socket, 'onmessage', {
                    configurable: true,
                    get() { return handler; },
                    set(fn) { handler = fn; },
                });
                // The demo ride compresses ~45 minutes into ~1 second, then
                // finishes and closes: the page drops out of full screen (as
                // it should, when a ride really ends) and onclose nulls the
                // socket, so the keys would be inert for reasons that have
                // nothing to do with riding. The two lines below and the
                // dropped 'finished' frame keep the ride live for the length
                // of the test; everything the page renders still came from the
                // real ride frames.
                Object.defineProperty(socket, 'readyState', {
                    configurable: true, get: () => Native.OPEN,
                });
                Object.defineProperty(socket, 'onclose', {
                    configurable: true, get() { return null; }, set(fn) {},
                });
                socket.__deliver = (frame) => {
                    if (handler) handler({data: JSON.stringify(frame)});
                };
                socket.addEventListener('message', (event) => {
                    if (!handler) return;
                    let frame = null;
                    try { frame = JSON.parse(event.data); } catch (e) { frame = null; }
                    if (frame && frame.status === 'finished') return;
                    if (frame && 'intensity_bias' in frame) {
                        frame.intensity_bias = window.__bias;
                        socket.__deliver(frame);
                        return;
                    }
                    handler(event);
                });
                const nativeSend = socket.send.bind(socket);
                socket.send = (data) => {
                    window.__sent.push(data);
                    let frame = null;
                    try { frame = JSON.parse(data); } catch (e) { frame = null; }
                    if (frame && frame.action === 'adjust_intensity') {
                        const next = Math.round(
                            (window.__bias + frame.delta / 100) * 100) / 100;
                        window.__bias = Math.min(1.5, Math.max(0.5, next));
                        const bias = window.__bias;
                        window.setTimeout(
                            () => socket.__deliver({status: 'intensity', bias: bias}), 0);
                        return;
                    }
                    return nativeSend(data);
                };
                return socket;
            }
            Tracked.prototype = Native.prototype;
            ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'].forEach(
                (k) => { Tracked[k] = Native[k]; });
            window.WebSocket = Tracked;
        })();
        """
    )


# The intensity badge, as the rider sees it: its text, or None when it does
# not render at all. Read in one page-side pass, because a hidden attribute
# toggling under a live ride makes two separate Playwright queries disagree.
_BADGE_STATE_JS = """() => {
    const el = document.getElementById('rIntensityBias');
    if (!el || el.hidden) return null;
    const style = getComputedStyle(el);
    const box = el.getBoundingClientRect();
    if (style.display === 'none' || style.visibility === 'hidden') return null;
    if (Number(style.opacity) === 0 || box.width <= 0 || box.height <= 0) return null;
    return el.textContent;
}"""


def _record_sends_and_answer_intensity_isolatable(page):
    """Same harness as `_record_sends_and_answer_intensity`, but exposes the
    live socket as `window.__socket` (for injecting a raw frame directly), a
    `window.__lockIntensity` toggle that answers a nudge the way a ramp test
    does (refused, bias unmoved, `locked: true`), and a
    `window.__suppressRunningFrames` toggle that drops real inbound ride
    ticks entirely -- letting a test isolate the synthesized `status:
    "intensity"` reply from the per-tick state frame, since both otherwise
    render the same badge and mask each other's removal."""
    page.add_init_script(
        """
        (() => {
            window.__sent = [];
            window.__bias = 1;
            window.__lockIntensity = false;
            window.__suppressRunningFrames = false;
            const Native = window.WebSocket;
            function Tracked(url, protocols) {
                const socket = protocols === undefined
                    ? new Native(url) : new Native(url, protocols);
                window.__socket = socket;
                let handler = null;
                Object.defineProperty(socket, 'onmessage', {
                    configurable: true,
                    get() { return handler; },
                    set(fn) { handler = fn; },
                });
                Object.defineProperty(socket, 'readyState', {
                    configurable: true, get: () => Native.OPEN,
                });
                Object.defineProperty(socket, 'onclose', {
                    configurable: true, get() { return null; }, set(fn) {},
                });
                socket.__deliver = (frame) => {
                    if (handler) handler({data: JSON.stringify(frame)});
                };
                socket.addEventListener('message', (event) => {
                    if (!handler) return;
                    let frame = null;
                    try { frame = JSON.parse(event.data); } catch (e) { frame = null; }
                    if (frame && frame.status === 'finished') return;
                    if (window.__suppressRunningFrames && frame &&
                        (frame.status === 'running' || frame.status === 'starting' ||
                         frame.status === 'paused' || frame.status === 'cooldown')) {
                        return;
                    }
                    if (frame && 'intensity_bias' in frame) {
                        frame.intensity_bias = window.__bias;
                        socket.__deliver(frame);
                        return;
                    }
                    handler(event);
                });
                const nativeSend = socket.send.bind(socket);
                socket.send = (data) => {
                    window.__sent.push(data);
                    let frame = null;
                    try { frame = JSON.parse(data); } catch (e) { frame = null; }
                    if (frame && frame.action === 'adjust_intensity') {
                        if (window.__lockIntensity) {
                            window.setTimeout(() => socket.__deliver(
                                {status: 'intensity', bias: window.__bias,
                                 locked: true}), 0);
                            return;
                        }
                        const next = Math.round(
                            (window.__bias + frame.delta / 100) * 100) / 100;
                        window.__bias = Math.min(1.5, Math.max(0.5, next));
                        const bias = window.__bias;
                        window.setTimeout(
                            () => socket.__deliver({status: 'intensity', bias: bias}), 0);
                        return;
                    }
                    return nativeSend(data);
                };
                return socket;
            }
            Tracked.prototype = Native.prototype;
            ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'].forEach(
                (k) => { Tracked[k] = Native[k]; });
            window.WebSocket = Tracked;
        })();
        """
    )


def _badge_state(page):
    return page.evaluate(_BADGE_STATE_JS)


def _wait_for(page, expression, timeout=10_000):
    # Timer polling, not rAF: the chart panel's animation frames are not a
    # reliable clock while it is full screen.
    page.wait_for_function("() => " + expression, timeout=timeout, polling=100)


def _wait_for_badge(page, text, timeout=10_000):
    """Wait until the badge renders exactly `text` and is really visible."""
    page.wait_for_function(
        "(want) => (" + _BADGE_STATE_JS + ")() === want",
        arg=text, timeout=timeout, polling=100)


_RIDE_WAIT_TIMEOUT = 30_000


def _wait_for_ride_start(page):
    """Wait until the ride handshake, not just its cancel button, is ready.

    ``setRideState("connecting")`` enables Stop before the simulated ride's
    ``workout`` frame arrives. Acting on that button alone lets a test send a
    synthetic reply while ``setupWorkout`` is still pending; the later frame
    resets the intensity badge to neutral.
    """
    page.wait_for_function(
        "() => !document.getElementById('stopBtn').disabled && "
        "(document.getElementById('workoutDetails').textContent || '')"
        ".indexOf('Select Connect selected sensors to load the workout.') === -1",
        timeout=_RIDE_WAIT_TIMEOUT,
        polling=100,
    )


def _wait_for_ride(page, expression):
    """Allow ride UI transitions to absorb scheduling delays on the CI host."""
    _wait_for(page, expression, timeout=_RIDE_WAIT_TIMEOUT)


def _wait_for_ride_badge(page, text):
    _wait_for_badge(page, text, timeout=_RIDE_WAIT_TIMEOUT)


def test_ride_fullscreen_plus_minus_nudges_intensity_and_badges_it(
    page, live_server, console_errors
):
    """+/- in full screen is the only way to change intensity mid-ride.

    The keys are asserted to be inert before full screen, where they would
    otherwise fight ordinary page use.
    """
    _record_sends_and_answer_intensity(page)
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#simBtn")
    _wait_for_ride_start(page)

    # Not in full screen: the keys do nothing at all.
    page.keyboard.press("+")
    page.keyboard.press("-")
    assert page.evaluate("window.__sent.filter("
                         "(d) => d.indexOf('adjust_intensity') >= 0)") == []
    assert _badge_state(page) is None

    page.click("#rideFullscreenBtn")
    _wait_for_ride(page, "document.getElementById('rideFullscreenBtn')"
                       ".getAttribute('aria-pressed') === 'true'")

    for _ in range(3):
        page.keyboard.press("+")
    _wait_for_ride_badge(page, "+3%")
    sent = [json.loads(d) for d in page.evaluate("window.__sent")]
    nudges = [f for f in sent if f.get("action") == "adjust_intensity"]
    assert nudges == [{"action": "adjust_intensity", "delta": 1}] * 3

    # Down through neutral: the badge disappears at 0% and comes back negative.
    for _ in range(3):
        page.keyboard.press("-")
    _wait_for_ride(page, "document.getElementById('rIntensityBias').hidden")
    assert _badge_state(page) is None

    page.keyboard.press("-")
    _wait_for_ride_badge(page, "-1%")

    # Back out of full screen: the badge the rider set is still on the card.
    page.keyboard.press("Escape")
    _wait_for_ride(page, "document.getElementById('rideFullscreenBtn')"
                       ".getAttribute('aria-pressed') === 'false'")
    assert _badge_state(page) == "-1%"

    _assert_clean(console_errors, "/ride intensity nudge")


def test_ride_fullscreen_equals_and_underscore_are_aliases_for_plus_minus(
    page, live_server, console_errors
):
    """'=' and '_' (the unshifted/shifted keys sharing +/- on a US keyboard)
    must drive the same nudge, so a rider does not have to hit Shift."""
    _record_sends_and_answer_intensity(page)
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#simBtn")
    _wait_for_ride_start(page)
    page.click("#rideFullscreenBtn")
    _wait_for_ride(page, "document.getElementById('rideFullscreenBtn')"
                       ".getAttribute('aria-pressed') === 'true'")

    for _ in range(3):
        page.keyboard.press("=")
    _wait_for_ride_badge(page, "+3%")
    sent = [json.loads(d) for d in page.evaluate("window.__sent")]
    nudges = [f for f in sent if f.get("action") == "adjust_intensity"]
    assert nudges == [{"action": "adjust_intensity", "delta": 1}] * 3

    for _ in range(4):
        page.keyboard.press("_")
    _wait_for_ride_badge(page, "-1%")

    _assert_clean(console_errors, "/ride intensity nudge alias keys")


def test_ride_fullscreen_intensity_key_prevents_default_only_for_itself(
    page, live_server, console_errors
):
    _record_sends_and_answer_intensity(page)
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#simBtn")
    _wait_for_ride_start(page)
    page.click("#rideFullscreenBtn")
    _wait_for_ride(page, "document.getElementById('rideFullscreenBtn')"
                       ".getAttribute('aria-pressed') === 'true'")

    page.evaluate(
        """() => {
            window.__lastPrevented = {};
            document.addEventListener('keydown', (event) => {
                window.__lastPrevented[event.key] = event.defaultPrevented;
            }, {capture: false});
        }"""
    )
    page.keyboard.press("+")
    page.keyboard.press("a")
    prevented = page.evaluate("window.__lastPrevented")
    assert prevented["+"] is True
    assert prevented["a"] is False

    _assert_clean(console_errors, "/ride intensity nudge preventDefault")


def test_ride_fullscreen_intensity_keys_are_inert_while_typing(
    page, live_server, console_errors
):
    """A focused form control inside the chart panel absorbs +/- as normal
    text input instead of nudging the ride."""
    _record_sends_and_answer_intensity(page)
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#simBtn")
    _wait_for_ride_start(page)
    page.click("#rideFullscreenBtn")
    _wait_for_ride(page, "document.getElementById('rideFullscreenBtn')"
                       ".getAttribute('aria-pressed') === 'true'")

    page.evaluate(
        """() => {
            const input = document.createElement('input');
            input.type = 'text';
            input.id = 'probeTypingInput';
            document.getElementById('rideChartPanel').appendChild(input);
            input.focus();
        }"""
    )
    page.keyboard.press("+")
    page.keyboard.press("-")
    assert page.evaluate("window.__sent.filter("
                         "(d) => d.indexOf('adjust_intensity') >= 0)") == []
    assert _badge_state(page) is None
    assert page.evaluate(
        "document.getElementById('probeTypingInput').value"
    ) == "+-"

    _assert_clean(console_errors, "/ride intensity nudge typing gate")


def test_ride_fullscreen_intensity_badge_renders_from_the_status_reply_alone(
    page, live_server, console_errors
):
    """renderIntensityBias is called from two places (the per-tick state
    frame and the synthesized "intensity" status reply); with real ride
    ticks suppressed, only the reply path can be driving the badge here."""
    _record_sends_and_answer_intensity_isolatable(page)
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#simBtn")
    _wait_for_ride_start(page)
    page.click("#rideFullscreenBtn")
    _wait_for_ride(page, "document.getElementById('rideFullscreenBtn')"
                       ".getAttribute('aria-pressed') === 'true'")

    page.evaluate("window.__suppressRunningFrames = true")
    page.keyboard.press("+")
    page.keyboard.press("+")
    _wait_for_ride_badge(page, "+2%")

    _assert_clean(console_errors, "/ride intensity badge from reply alone")


def test_ride_fullscreen_intensity_badge_renders_from_a_state_frame_alone(
    page, live_server, console_errors
):
    """A raw state frame carrying intensity_bias, delivered without ever
    going through the adjust_intensity action/reply, must still badge it --
    proving the per-tick render() path (not the "intensity" reply) is what
    rendered it."""
    _record_sends_and_answer_intensity_isolatable(page)
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#simBtn")
    _wait_for_ride_start(page)
    page.click("#rideFullscreenBtn")
    _wait_for_ride(page, "document.getElementById('rideFullscreenBtn')"
                       ".getAttribute('aria-pressed') === 'true'")

    # Bypass the send/reply machinery entirely: hand the socket a synthetic
    # running frame with a bias no keypress ever requested.
    page.evaluate("window.__suppressRunningFrames = true")
    page.evaluate(
        """() => {
            window.__socket.__deliver({
                status: 'running', intensity_bias: 1.07, target_watts: 150,
                power: 150, cadence: 90, hr: null, elapsed: 10,
                segment_index: 0, segment_count: 1, progress: 0.5
            });
        }"""
    )
    _wait_for_ride_badge(page, "+7%")

    _assert_clean(console_errors, "/ride intensity badge from state frame alone")


_LOCK_NOTE = "Intensity locked during a ramp test"


def test_ride_fullscreen_intensity_locked_reply_shows_a_note_not_a_percentage(
    page, live_server, console_errors
):
    """A ramp test refuses the nudge, so the badge must explain the dead key.

    A `+0%` badge would be the wrong answer twice over: it reads as a bias the
    rider set, and 0% is precisely the state the badge is meant to be absent
    for. The note is transient -- the 1 Hz state frames must not wipe it the
    instant it appears, and it must not sit there for the rest of the ride.
    """
    _record_sends_and_answer_intensity_isolatable(page)
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#simBtn")
    _wait_for_ride_start(page)
    page.click("#rideFullscreenBtn")
    _wait_for_ride(page, "document.getElementById('rideFullscreenBtn')"
                       ".getAttribute('aria-pressed') === 'true'")

    # Nothing is badged on an ordinary ride at 0%, before any key is pressed.
    assert _badge_state(page) is None

    page.evaluate("window.__lockIntensity = true")
    page.keyboard.press("+")
    _wait_for_ride_badge(page, _LOCK_NOTE)

    # It survives the state frames arriving underneath it...
    page.wait_for_timeout(1_500)
    shown = _badge_state(page)
    assert shown == _LOCK_NOTE
    assert "%" not in shown

    # ...and then clears itself, back to the no-badge state of an unbiased ride.
    _wait_for_ride(page, "document.getElementById('rIntensityBias').hidden")
    assert _badge_state(page) is None

    # The keys are not broken by the refusal: an unlocked ride still nudges.
    page.evaluate("window.__lockIntensity = false")
    page.keyboard.press("+")
    _wait_for_ride_badge(page, "+1%")

    _assert_clean(console_errors, "/ride intensity locked note")


# ------------------------------------------------------- audio cue volume
AUDIO_CUE_VOLUME_KEY = "wattracker.audioCueVolume"

# Replaces WebAudio with a recorder BEFORE any page script runs, so the gain
# the ride page actually programs onto its GainNode is observable.
#
# WHAT THIS PROVES: that the number the volume control stores is the number
# the ride page feeds to `GainNode.gain.setValueAtTime()` for a real cue,
# through the page's real `playCue`/`playTone`/`getCueGain` code, in a real
# browser, after a real navigation. That is the whole chain from the slider to
# the audio graph.
#
# WHAT IT DOES NOT PROVE: that any sound leaves the speakers, that the level is
# perceptually right, or that Chromium's real AudioContext honours the value -
# headless Chromium has no audio device, and no DOM API reports rendered
# loudness. The last hop (a genuine GainNode multiplying a genuine oscillator
# by the value it was handed) is WebAudio's own contract, not ours. Everything
# on our side of that contract is exercised here.
_AUDIO_RECORDER_JS = """
(() => {
  window.__cueGains = [];
  window.__cueRamps = [];
  function FakeAudioContext() {
    this.state = 'running';
    this.currentTime = 0;
    this.destination = {};
  }
  FakeAudioContext.prototype.resume = function () {};
  FakeAudioContext.prototype.createOscillator = function () {
    return {frequency: {}, connect() {}, start() {}, stop() {}};
  };
  FakeAudioContext.prototype.createGain = function () {
    return {
      gain: {
        setValueAtTime(value) { window.__cueGains.push(value); },
        exponentialRampToValueAtTime(value) { window.__cueRamps.push(value); },
      },
      connect() {},
    };
  };
  window.AudioContext = FakeAudioContext;
  window.webkitAudioContext = FakeAudioContext;
})();
"""


def _fire_a_ride_cue(page, live_server):
    """Navigate to /ride and make it play one cue; return the gain it used.

    The Scan button is the shortest real path into `playCue()` that needs no
    hardware and no running ride: its click handler sounds the "scan" cue
    before it does anything else. The button is rendered disabled on a machine
    with no Bluetooth adapter (which is every CI box and this fixture), so it
    is re-enabled first - the handler itself has no availability guard - and
    the scan request is stubbed so nothing here depends on the BLE stack.
    """
    page.route(
        "**/ride/scan",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"available": True, "devices": []}),
        ),
    )
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.evaluate(
        "() => { const b = document.getElementById('scanBtn');"
        " b.disabled = false; b.click(); }"
    )
    _wait_for(page, "window.__cueGains.length > 0")
    # The first programmed value is the cue's level; playTone may follow it
    # with the fade-out's target, which is not the volume under test.
    return page.evaluate("() => window.__cueGains[0]")


def test_settings_save_bar_stays_on_screen_and_covers_nothing(
        page, live_server, console_errors):
    """The Save control is reachable from the top of Settings, and the last
    button on the page is still clickable underneath it.

    The button used to be the final element of a form several screens tall, so
    a rider who changed the first field saw no way to commit it. Pinning it is
    only half the fix: a fixed bar also overlaps whatever it is pinned over, so
    the flow has to reserve its height or the page's last control becomes
    permanently unclickable - trading one dead end for another.
    """
    page.goto(f"{live_server.base}/settings")
    page.wait_for_load_state("networkidle")

    viewport = page.viewport_size["height"]
    bar = page.locator(".settings-save-bar")
    save = page.locator("#settings-save")

    # On screen from the top of the page, without scrolling.
    box = bar.bounding_box()
    assert box is not None and box["y"] + box["height"] <= viewport + 1, (
        f"the save bar is not pinned to the viewport: {box}")
    assert save.is_visible()

    # Bigger than the page's other buttons - that is what makes it read as the
    # one action that commits the form rather than a sixth identical button.
    save_box = save.bounding_box()
    others = page.locator(
        "form:not(.settings-form) button[type=submit]")
    assert others.count() >= 1
    for i in range(others.count()):
        other = others.nth(i).bounding_box()
        if other is None:
            continue
        assert save_box["height"] > other["height"], (
            "the sticky Save is no taller than a secondary button")

    # Still pinned after scrolling to the very bottom.
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    box = bar.bounding_box()
    assert box["y"] + box["height"] <= viewport + 1

    # And the last button on the page is reachable, not buried under the bar.
    last = page.locator(".backup-form button[type=submit]")
    last.scroll_into_view_if_needed()
    last_box = last.bounding_box()
    assert last_box["y"] + last_box["height"] <= bar.bounding_box()["y"] + 1, (
        "the last button on the page sits under the fixed save bar")

    _assert_clean(console_errors, "/settings save bar")


def test_settings_sticky_save_submits_the_form_from_the_top_of_the_page(
        page, live_server, console_errors):
    """Pressing the pinned Save without ever scrolling actually saves."""
    page.goto(f"{live_server.base}/settings")
    page.wait_for_load_state("networkidle")

    page.select_option("select[name=timezone]", "Asia/Tokyo")
    page.click("#settings-save")
    page.wait_for_load_state("networkidle")

    assert page.locator(
        "select[name=timezone]").input_value() == "Asia/Tokyo"
    _assert_clean(console_errors, "/settings sticky save submit")


def test_a_stray_value_in_the_zwift_email_does_not_block_saving_settings(
        page, live_server, console_errors):
    """#601: Zwift is optional, so its fields must not veto the form.

    As a type=email input, a value with no "@" (a login username filled in by
    the browser or a password manager) made the browser refuse to submit, and
    nothing on the page was saved. Only a real browser enforces that, so this
    cannot be seen by posting to the route.
    """
    page.goto(f"{live_server.base}/settings")
    page.wait_for_load_state("networkidle")

    page.select_option("select[name=timezone]", "Asia/Tokyo")
    page.fill("input[name=zwift_email]", USERNAME)
    with page.expect_response(
            lambda r: r.request.method == "POST"
            and r.url.endswith("/settings"), timeout=10_000):
        page.click("#settings-save")
    page.wait_for_load_state("networkidle")

    uid = db.get_user_by_username(USERNAME)["id"]
    assert db.get_user_settings(uid)["timezone"] == "Asia/Tokyo"
    assert "Settings saved." in page.inner_text("#settings-alerts")
    _assert_clean(console_errors, "/settings stray Zwift email")


@pytest.mark.parametrize("field, stored, refused", [
    ("weight_kg", 72.57, None),
    ("weight_kg", 12.5, "Weight not saved."),
    ("weight_kg", 320, "Weight not saved."),
    ("ftp", 219.4, None),
    ("ftp", 12, "FTP not saved."),
    ("ftp", 900, "FTP not saved."),
])
def test_a_stored_number_never_blocks_saving_other_settings(
        page, live_server, console_errors, field, stored, refused):
    """#601: Settings prefills these numbers, and a browser applies step, min
    and max to a prefilled value too, refusing to submit the whole form.

    Whatever is stored, an unrelated change has to reach the server. A value
    the server will not take is still refused there, by itself and by name.
    """
    uid = db.get_user_by_username(USERNAME)["id"]
    if field == "weight_kg":
        # How a Zwift-supplied weight arrives.
        assert db.record_weight(
            uid, dt.date.today().isoformat(), stored, "zwift_ride")
    else:
        db.save_user_settings(uid, {"ftp": stored})
    page.goto(f"{live_server.base}/settings")
    page.wait_for_load_state("networkidle")
    assert float(page.input_value(f"input[name={field}]")) == stored

    page.select_option("select[name=timezone]", "Asia/Tokyo")
    with page.expect_response(
            lambda r: r.request.method == "POST"
            and r.url.endswith("/settings"), timeout=10_000):
        page.click("#settings-save")
    page.wait_for_load_state("networkidle")

    settings = db.get_user_settings(uid)
    assert settings["timezone"] == "Asia/Tokyo"
    assert settings[field] == stored
    alerts = page.inner_text("#settings-alerts")
    assert "Settings saved." in alerts
    if refused:
        assert refused in alerts
    else:
        assert "not saved" not in alerts
    _assert_clean(console_errors, f"/settings with stored {field}={stored}")


@pytest.mark.parametrize("field, stored, typed", [
    ("weight_kg", 70, "72.57"),
    ("ftp", 250, "219.4"),
])
def test_a_typed_number_the_server_accepts_is_never_blocked(
        page, live_server, console_errors, field, stored, typed):
    """Typed, not stored: with no min, a browser counts steps from the value
    the page prefilled, so a step limit only bites once the rider types."""
    uid = db.get_user_by_username(USERNAME)["id"]
    if field == "weight_kg":
        assert db.record_weight(
            uid, dt.date.today().isoformat(), stored, "zwift_ride")
    else:
        db.save_user_settings(uid, {"ftp": stored})
    page.goto(f"{live_server.base}/settings")
    page.wait_for_load_state("networkidle")

    page.fill(f"input[name={field}]", typed)
    with page.expect_response(
            lambda r: r.request.method == "POST"
            and r.url.endswith("/settings"), timeout=10_000):
        page.click("#settings-save")
    page.wait_for_load_state("networkidle")

    assert db.get_user_settings(uid)[field] == pytest.approx(float(typed))
    assert "not saved" not in page.inner_text("#settings-alerts")
    _assert_clean(console_errors, f"/settings typed {field}={typed}")


def test_a_rejected_setting_scrolls_its_message_into_view(
        page, live_server, console_errors):
    """Submitting from the bottom must not leave the reason off-screen above.

    The per-field alerts render at the top of a page several screens tall. A
    rider who hits the pinned Save while scrolled to the bottom and has a value
    rejected would otherwise watch the page reload with no visible explanation
    - the exact hole the FTP field put them in.
    """
    page.goto(f"{live_server.base}/settings")
    page.wait_for_load_state("networkidle")
    # 30 W is rejected server-side as implausible without a confirmation tick.
    page.fill("input[name=ftp]", "30")
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    page.click("#settings-save")
    page.wait_for_load_state("networkidle")

    alert = page.locator("#settings-alerts .alert").first
    box = alert.bounding_box()
    assert box is not None, "the rejection produced no visible message"
    assert 0 <= box["y"] <= page.viewport_size["height"], (
        f"the rejection message is off-screen at y={box['y']}")
    # The bar says so too, for the no-JavaScript case.
    assert page.locator('.settings-save-bar a[href="#settings-alerts"]'
                        ).is_visible()

    _assert_clean(console_errors, "/settings rejected value")


def test_settings_persists_the_audio_volume_only_when_the_rider_moves_it(
        page, live_server, console_errors):
    """Opening Settings must write nothing; moving the slider must write.

    Merely rendering the page used to store the default, which silently turned
    "no preference" into a pinned choice: every rider who had ever opened
    Settings stopped tracking the app's default, so raising or lowering that
    default later reached new riders only. An unset value has to stay unset.
    """
    page.goto(f"{live_server.base}/settings")
    page.wait_for_load_state("networkidle")

    stored = page.evaluate(
        "(key) => localStorage.getItem(key)", AUDIO_CUE_VOLUME_KEY)
    assert stored is None, (
        f"opening /settings wrote {stored!r} to localStorage; an untouched "
        "control must leave the rider tracking the server default")
    # The control still shows the default it declined to persist.
    assert float(page.input_value("#audioCueVolume")) == pytest.approx(
        DEFAULT_AUDIO_CUE_VOLUME)

    # A second visit is no different - this is not a first-load-only quirk.
    page.reload()
    page.wait_for_load_state("networkidle")
    assert page.evaluate(
        "(key) => localStorage.getItem(key)", AUDIO_CUE_VOLUME_KEY) is None

    # Now actually move it. Arrow keys on a focused range input are a genuine
    # user gesture: they change the value and fire `input`, exactly as dragging
    # does, and they step by the input's own `step`, so the result is exact.
    before = float(page.input_value("#audioCueVolume"))
    page.focus("#audioCueVolume")
    page.keyboard.press("ArrowRight")
    _wait_for(page, f"localStorage.getItem({AUDIO_CUE_VOLUME_KEY!r}) !== null")

    written = float(page.evaluate(
        "(key) => localStorage.getItem(key)", AUDIO_CUE_VOLUME_KEY))
    assert written > before, "moving the slider up must store a higher level"
    assert written == pytest.approx(float(page.input_value("#audioCueVolume")))
    # The readout the rider sees agrees with what was stored.
    assert page.text_content("#audioCueVolumeValue").strip() == \
        f"{round(written * 100)}%"

    _assert_clean(console_errors, "/settings audio volume persistence")


def test_ride_cue_gain_falls_back_to_the_server_default_when_unset(
        page, live_server, console_errors):
    """With nothing stored, a real cue is programmed at the server's default.

    This is the half the old source-string assertions could never see:
    `"var CUE_GAIN = 0.24;" in r.text` stays true even if `getCueGain()` stops
    being called, if `playTone` programs a different value, or if the constant
    is shadowed. Here the number is read back off the audio graph the page
    actually built.
    """
    page.add_init_script(_AUDIO_RECORDER_JS)
    page.goto(f"{live_server.base}/ride")
    page.evaluate("(key) => localStorage.removeItem(key)", AUDIO_CUE_VOLUME_KEY)

    gain = _fire_a_ride_cue(page, live_server)
    assert gain == pytest.approx(DEFAULT_AUDIO_CUE_VOLUME), (
        f"a ride cue was programmed at gain {gain}, not the server default "
        f"{DEFAULT_AUDIO_CUE_VOLUME}")

    _assert_clean(console_errors, "/ride default cue gain")


def test_settings_slider_actually_drives_the_ride_cue_gain(
        page, live_server, console_errors):
    """End to end: move the control on /settings, hear it on /ride.

    Deliberately goes through the real slider rather than writing localStorage
    directly. Poking the storage key would test the ride page against a value
    no UI ever produced; driving the control proves the settings page and the
    ride page agree on the key, on the units (linear gain, not a percentage),
    and on the formatting - the three ways this wiring can silently come apart.
    """
    page.add_init_script(_AUDIO_RECORDER_JS)

    page.goto(f"{live_server.base}/settings")
    page.wait_for_load_state("networkidle")
    page.focus("#audioCueVolume")
    # Several steps, so the result cannot coincide with the default and let a
    # test that is in fact reading the fallback pass.
    for _ in range(12):
        page.keyboard.press("ArrowRight")
    _wait_for(page, f"localStorage.getItem({AUDIO_CUE_VOLUME_KEY!r}) !== null")
    chosen = float(page.evaluate(
        "(key) => localStorage.getItem(key)", AUDIO_CUE_VOLUME_KEY))
    assert chosen != pytest.approx(DEFAULT_AUDIO_CUE_VOLUME)

    gain = _fire_a_ride_cue(page, live_server)
    assert gain == pytest.approx(chosen), (
        f"the rider set the volume to {chosen} but the ride page programmed "
        f"its cue at {gain}")

    _assert_clean(console_errors, "/ride cue gain from the settings slider")


def test_muting_the_slider_programs_silence_without_an_illegal_ramp(
        page, live_server, console_errors):
    """Volume 0 must mute the cue AND skip the exponential fade-out.

    Not a nitpick: `exponentialRampToValueAtTime` is undefined for a curve that
    starts at zero, and a real WebAudio implementation throws on it. The ride
    page therefore branches on `cueGain > 0` and sets a flat 0 instead. That
    branch was previously "covered" by asserting the string `if (cueGain > 0)`
    appeared in the template, which would have stayed green had the branch
    been inverted, dead, or reading a different variable. Here the mute is
    driven from the real control and the audio graph is inspected for whether
    the illegal call was made.
    """
    page.add_init_script(_AUDIO_RECORDER_JS)

    page.goto(f"{live_server.base}/settings")
    page.wait_for_load_state("networkidle")
    page.focus("#audioCueVolume")
    page.keyboard.press("Home")  # a range input's Home key jumps to its min
    _wait_for(page, f"localStorage.getItem({AUDIO_CUE_VOLUME_KEY!r}) !== null")
    assert float(page.evaluate(
        "(key) => localStorage.getItem(key)", AUDIO_CUE_VOLUME_KEY)) == 0.0

    gain = _fire_a_ride_cue(page, live_server)
    assert gain == 0.0, f"a muted rider still got a cue at gain {gain}"
    ramps = page.evaluate("() => window.__cueRamps")
    assert ramps == [], (
        "a muted cue still scheduled an exponential ramp "
        f"({ramps}); WebAudio rejects a ramp from zero, so the cue would "
        "throw rather than be silent")

    _assert_clean(console_errors, "/ride muted cue gain")


# ------------------------------------------------------------- first run
# The one journey in the app that a new user cannot be helped through: they are
# alone with whatever the browser renders. It is also the journey the rest of
# this module cannot exercise, because every other fixture here begins by
# creating an account over HTTP - so a wizard that rendered but did not
# actually advance, or a form that silently failed to sign anyone in, would
# leave the whole suite green. These drive it the way a person would.


@pytest.fixture()
def fresh_server():
    """The app on a real port with an EMPTY database - a just-installed server.

    Deliberately not a variant of `live_server`: that fixture registers an
    account through /register before yielding, which is exactly the state this
    is testing the absence of.
    """
    db.init_db()
    app = create_app()
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture()
def anonymous_page(browser, fresh_server):
    """A browser that has never logged in, pointed at a fresh install."""
    context = browser.new_context(viewport={"width": 1400, "height": 1000})
    pg = context.new_page()
    errors = []
    pg._wt_errors = errors
    pg.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}")
          if m.type == "error" else None)
    pg.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    pg.on("requestfailed",
          lambda r: errors.append(f"requestfailed: {r.url} {r.failure}"))
    try:
        yield pg
    finally:
        context.close()


def test_a_fresh_install_walks_a_real_browser_through_creating_an_account(
    anonymous_page, fresh_server
):
    """Open the app, end up signed in and inside the setup wizard.

    Asserted end to end in the browser because every intermediate step is one
    a person has to survive unaided: the redirect off "/", the form, the
    session that must already exist on the next page, and the wizard picking up
    at step 2 instead of restarting the count.
    """
    page = anonymous_page
    page.goto(fresh_server + "/")
    page.wait_for_load_state("networkidle")

    # Landed in the wizard, not on a login form that cannot work yet.
    assert page.url.endswith("/welcome"), page.url
    assert page.locator("text=Step 1 of 5").is_visible()

    page.fill("input[name=username]", "firstrider")
    page.fill("input[name=password]", "password123")
    page.click("button[type=submit]")
    page.wait_for_load_state("networkidle")

    # Straight on into the existing wizard, already signed in: no second login,
    # and the nav (which only renders for a session with a username) is there.
    assert page.url.endswith("/setup"), page.url
    assert "/login" not in page.url
    assert page.locator("nav .user").inner_text() == "firstrider"

    # One continuous run: the account was step 1, so weight is step 2 of 5.
    assert page.locator("#setup-progress").inner_text() == "Step 2 of 5"
    assert page.locator('[data-setup-step="1"] h4 span').inner_text() == "2"

    _assert_clean(anonymous_page._wt_errors, "/welcome -> /setup")


def test_the_first_run_wizard_actually_advances_in_the_browser(
    anonymous_page, fresh_server
):
    """The steps really are steps: one shows at a time and Continue moves on.

    Asserted on what the browser does - which section is visible, what the
    progress line says - rather than on the template source, because the step
    JS is the part of this that a source-string test cannot see failing.
    """
    page = anonymous_page
    page.goto(fresh_server + "/welcome")
    page.fill("input[name=username]", "firstrider")
    page.fill("input[name=password]", "password123")
    page.click("button[type=submit]")
    page.wait_for_load_state("networkidle")

    weight = page.locator('[data-setup-step="1"]')
    folder = page.locator('[data-setup-step="2"]')
    assert weight.is_visible()
    assert folder.is_hidden(), "two wizard steps were on screen at once"

    page.fill("#setup-weight", "72")
    page.locator('[data-setup-step="1"] [data-setup-next]').click()

    assert folder.is_visible()
    assert weight.is_hidden()
    # Numbering stays on the first-run scale after the step change, which is
    # where a naive `index + 1` progress line would silently disagree with the
    # heading beside it.
    assert page.locator("#setup-progress").inner_text() == "Step 3 of 5"
    assert page.locator('[data-setup-step="2"] h4 span').inner_text() == "3"

    _assert_clean(anonymous_page._wt_errors, "first-run wizard step change")


def test_the_wizard_is_gone_once_the_install_has_an_account(
    anonymous_page, fresh_server
):
    """Second visitor, same server: ordinary login, no interception.

    The same browser that was walked through setup above gets the plain login
    page here, because the difference is the state of the install and not
    anything remembered about the client.
    """
    page = anonymous_page
    page.goto(fresh_server + "/welcome")
    page.fill("input[name=username]", "firstrider")
    page.fill("input[name=password]", "password123")
    page.click("button[type=submit]")
    page.wait_for_load_state("networkidle")

    page.context.clear_cookies()  # the same browser, now with no session
    page.goto(fresh_server + "/")
    page.wait_for_load_state("networkidle")

    assert page.url.endswith("/login"), page.url
    assert page.locator("input[name=password]").is_visible()
    assert "has not been set up yet" not in page.content()


def test_navigation_feedback(page, live_server):
    """Inspect the departing page while each request is still in flight."""
    page.goto(f"{live_server.base}/activities")
    feedback = page.locator("#navigation-status")
    calendar = page.locator('nav a[href="/calendar"]')
    calendar.evaluate("a => a.addEventListener('click', e => e.preventDefault(), {once:true})")
    calendar.click()
    assert not feedback.is_visible()

    def record_on_departure():
        page.evaluate("""() => window.addEventListener('pagehide', () => {
            const status = document.querySelector('#navigation-status');
            sessionStorage.feedback = status?.offsetWidth ? status.textContent : '';
        }, {once:true})""")

    record_on_departure()
    calendar.click()
    page.wait_for_url("**/calendar")
    assert page.evaluate("sessionStorage.feedback") == "Loading…"
    assert not feedback.is_visible()

    # Browser validation blocks the empty form before any submit event.
    add = page.get_by_role("button", name="Add OOTO")
    add.click()
    assert not feedback.is_visible()
    page.locator(".ooto-form [name=start_date]").fill("2040-01-01")
    record_on_departure()
    with page.expect_navigation():
        add.click()
    assert page.evaluate("sessionStorage.feedback") == "Working…"
    assert not feedback.is_visible()


def test_ride_preview_paints_the_prescribed_blocks_on_first_draw(
    page, live_server, console_errors
):
    """The prescription must be on the plot the moment the chart exists.

    The blocks behind the ride chart's traces are painted by a canvas plugin
    that needs its colours resolved. With animation off, Chart.js draws
    synchronously inside ``new Chart(...)``, so colours assigned after the
    constructor returned arrived too late: the Just ride preview opened as an
    empty plot, and stayed empty until a sample or a resize forced a redraw.
    Nothing here triggers either - the pixels come from the first draw.
    """
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click('[data-ride-mode="just"]')
    page.wait_for_function(
        "() => { const c = window.Chart && Chart.getChart('rideChart');"
        " return !!(c && c.chartArea && c.data.datasets[0].data.length); }",
        timeout=10_000,
    )
    filled = page.evaluate(
        """() => {
            const c = Chart.getChart('rideChart');
            const a = c.chartArea, r = c.currentDevicePixelRatio || 1;
            // One row just above the zero line: every targeted block covers
            // it, and no gridline or trace does.
            const y = Math.round((a.bottom - 4) * r);
            const x0 = Math.round(a.left * r), w = Math.round((a.right - a.left) * r);
            const px = c.ctx.getImageData(x0, y, w, 1).data;
            let n = 0;
            for (let i = 3; i < px.length; i += 4) if (px[i] > 0) n++;
            return n / w;
        }"""
    )
    assert filled > 0.5, f"prescribed blocks not painted on first draw ({filled:.0%} of row)"
    _assert_clean(console_errors, "/ride just-ride preview blocks")


# Holds the simulated ride open on a synthetic frame stream: the server's own
# simulation streams a fixed wattage with no cadence or heart rate and finishes
# in about a second, which leaves nothing live to assert on. Frames up to the
# workout handshake pass through; after that only window.__deliver() speaks.
_HOLD_RIDE_OPEN_JS = """
(() => {
    const Native = window.WebSocket;
    function Held(url, protocols) {
        const socket = protocols === undefined
            ? new Native(url) : new Native(url, protocols);
        let handler = null, held = false;
        socket.addEventListener('message', (event) => {
            let frame;
            try { frame = JSON.parse(event.data); } catch (e) { return; }
            if (held || !handler) return;
            if (frame.status === 'workout' || frame.status === 'connected') {
                held = true;
                window.__workout = frame.workout;
            }
            handler(event);
        });
        Object.defineProperty(socket, 'onmessage', {configurable: true,
            get() { return handler; }, set(fn) { handler = fn; }});
        Object.defineProperty(socket, 'readyState',
            {configurable: true, get: () => Native.OPEN});
        Object.defineProperty(socket, 'onclose', {configurable: true,
            get() { return null; }, set(fn) {}});
        window.__deliver = (frame) => handler({data: JSON.stringify(frame)});
        return socket;
    }
    Held.prototype = Native.prototype;
    ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'].forEach(
        (k) => { Held[k] = Native[k]; });
    window.WebSocket = Held;
})();
"""


def test_ride_readouts_show_live_values_windowed_and_in_full_screen(
    page, live_server, console_errors
):
    """The hero and tiles carry the live numbers, and full screen keeps them."""
    page.add_init_script(_HOLD_RIDE_OPEN_JS)
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#simBtn")
    page.wait_for_function("() => !!window.__workout", timeout=_RIDE_WAIT_TIMEOUT)

    # Mid-way through the second block of the default 45-minute endurance
    # workout, with every sensor reporting.
    page.evaluate(
        """() => {
            const w = window.__workout;
            const block = w.profile[1];
            const t = block.start + 120;
            for (let s = 0; s <= t; s += 30) {
                window.__deliver({status: 'running', elapsed: s, total: w.duration_s,
                    power: 213, cadence: 91, hr: 147, target_watts: block.watts_start,
                    target_free: false, segment_index: 1,
                    segment_count: w.profile.length, progress: s / w.duration_s,
                    intensity_bias: 1});
            }
            window.__expect = {
                block: block.end - t, left: w.duration_s - t, elapsed: t,
                segments: w.profile.length,
            };
        }"""
    )
    expect = page.evaluate("window.__expect")

    def hms(sec):
        h, rem = divmod(int(sec), 3600)
        m, s = divmod(rem, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

    readouts = {
        "#rPower": "213",
        "#rCad": "91",
        "#rHr": "147",
        "#rBlockLeft": hms(expect["block"]),
        "#rWorkoutLeft": hms(expect["left"]),
        "#rElapsed": f"{expect['elapsed'] // 60}:{expect['elapsed'] % 60:02d}",
        "#rSeg": "2",
        "#rSegCount": str(expect["segments"]),
    }

    def assert_readouts():
        for selector, want in readouts.items():
            assert page.locator(selector).is_visible(), f"{selector} is not shown"
            assert page.inner_text(selector).strip() == want, (
                selector, page.inner_text(selector))

    assert_readouts()
    # The hero number is the big one on the page.
    hero = page.evaluate(
        "() => parseFloat(getComputedStyle("
        "document.querySelector('.ride-hero-value')).fontSize)")
    assert hero >= 72, f"hero power is not at-a-glance size: {hero}px"
    assert "next" in page.inner_text("#rNextBlock")

    page.click("#rideFullscreenBtn")
    _wait_for_ride(page, "document.getElementById('rideFullscreenBtn')"
                         ".getAttribute('aria-pressed') === 'true'")
    assert_readouts()
    # The rider can still end the ride and toggle ERG from full screen.
    assert page.locator("#endWorkoutBtn").is_visible()
    assert page.locator("#endWorkoutBtn").is_enabled()
    assert page.locator("#ergBtn").is_visible()

    page.keyboard.press("Escape")
    _wait_for_ride(page, "document.getElementById('rideFullscreenBtn')"
                         ".getAttribute('aria-pressed') === 'false'")
    _assert_clean(console_errors, "/ride readouts")


def test_setup_prefills_the_ride_estimate_and_saves_it_as_the_riders_own(
        page, live_server, console_errors, monkeypatch):
    """#540 revision 5: the estimate from past rides is not an FTP choice of
    its own. It pre-fills the FTP field with "enter my FTP" selected, and
    finishing setup stores it as the rider's own manual FTP."""
    from wattracker.ingest import importer
    monkeypatch.setattr(importer, "recent_best_effort_ftp", lambda user_id: 211.6)
    page.goto(f"{live_server.base}/setup")
    page.fill("#setup-weight", "70")
    page.locator('[data-setup-step="1"] [data-setup-next]').click()
    page.locator('[data-setup-step="2"] [data-setup-next]').click()

    step = page.locator('[data-setup-step="3"]')
    assert step.is_visible()
    assert page.locator("#setup-manual-ftp").input_value() == "212"
    assert page.locator("#setup-ftp-prefill").inner_text() == \
        "Based on your past rides: 212 W. Edit or confirm."
    assert page.locator('input[name="ftp_choice"][value="manual"]').is_checked()
    assert page.locator('input[name="ftp_choice"][value="estimated"]').count() == 0

    step.locator("[data-setup-next]").click()
    page.locator(".setup-finish").click()
    page.wait_for_selector(".setup-complete")
    assert db.get_user_settings(live_server.uid)["ftp"] == 212.0
    assert importer.rider_owns_ftp(live_server.uid)
    _assert_clean(console_errors, "setup FTP prefill")


def test_dashboard_asks_an_auto_estimated_rider_once_to_confirm_their_ftp(
        page, live_server, console_errors):
    from wattracker.ingest import importer
    db.complete_onboarding(live_server.uid)
    db.add_ftp_entry(live_server.uid, utc_now().date().isoformat(), 231.6,
                     "estimated", replace_existing=True)
    page.goto(f"{live_server.base}/")
    prompt = page.locator("section.ftp-confirm-prompt")
    assert prompt.is_visible()
    assert "Confirm your FTP: 232 W" in prompt.inner_text()

    prompt.get_by_role("button", name="Confirm 232 W").click()
    page.wait_for_url(re.compile(r"ftp_confirm=confirmed"))
    assert "Your FTP is now your own" in page.content()
    assert page.locator("section.ftp-confirm-prompt").count() == 0
    assert db.get_user_settings(live_server.uid)["ftp"] == 232.0
    assert importer.rider_owns_ftp(live_server.uid)
    _assert_clean(console_errors, "dashboard FTP confirm")


# ---------------------------------------------------- #540 revision 10
def _no_ftp(uid):
    """A rider with no stored FTP: no history row and no override."""
    conn = db.connect()
    try:
        conn.execute("DELETE FROM ftp_history WHERE user_id=?", (uid,))
        conn.execute("UPDATE user_settings SET ftp=NULL WHERE user_id=?", (uid,))
        conn.commit()
    finally:
        conn.close()


def test_just_ride_details_for_a_rider_with_no_ftp_show_no_watts(
        page, live_server, console_errors):
    """#540 review B3: Just Ride -> Threshold read "targets scaled to null W
    (not your FTP)" for a rider with no FTP, where the preview card says
    there are no watt targets."""
    from wattracker.ingest import importer

    _no_ftp(live_server.uid)
    assert importer.training_ftp(live_server.uid) is None
    page.goto(f"{live_server.base}/ride")
    page.get_by_role("button", name="Just ride", exact=True).click()
    page.wait_for_selector("#rideVariantPicker:not([hidden])", timeout=10_000)
    page.select_option("#rideTypeSelect", "threshold")
    page.wait_for_function(
        "() => document.querySelector('#workoutDetails').textContent"
        ".includes('no FTP yet')", timeout=10_000)
    details = page.locator("#workoutDetails").inner_text()
    assert "no FTP yet, so no watt targets" in details, details
    assert "null" not in details and "W (not your FTP)" not in details, details
    _assert_clean(console_errors, "/ride Just ride with no FTP")


def test_ftp_check_use_and_hr_max_buttons_submit_without_a_script_error(
        page, live_server, console_errors):
    """#540 review item 7: a button named "action" shadows form.action, so
    navigation.js's ``new URL(form.action)`` threw "Invalid URL" on submit."""
    from wattracker.ingest import importer

    uid = live_server.uid
    db.set_user_ftp_override(uid, 240.0)
    db.record_ftp_check(
        uid, expected_latest_id=db.latest_ftp_check_id(uid), current_ftp=240.0,
        estimate_ftp=247.0, proposed_ftp=247.0, direction="up", confidence=0.7,
        low_confidence=False, reasons=["x"], signals=[], rides=4)
    # Leaving a page while it is still fetching aborts the request, which would
    # be reported as a page error: let each page settle first.
    page.goto(f"{live_server.base}/")
    page.wait_for_load_state("networkidle")
    page.locator("section.ftp-check").get_by_role(
        "button", name="Use 247 W").click()
    page.wait_for_url(re.compile(r"ftp_suggestion=used"))
    page.wait_for_load_state("networkidle")
    assert importer.training_ftp(uid) == 247.0

    page.goto(f"{live_server.base}/profile")
    page.wait_for_load_state("networkidle")
    page.fill("#hr-max", "191")
    page.get_by_role("button", name="Save HRmax").click()
    page.wait_for_url(re.compile(r"saved=1"))
    page.wait_for_load_state("networkidle")
    assert db.get_user_settings(uid)["hr_max"] == 191
    page.get_by_role("button", name="Use FIT estimate").click()
    page.wait_for_url(re.compile(r"saved=1"))
    assert db.get_user_settings(uid)["hr_max"] is None
    _assert_clean(console_errors, "FTP check Use and HRmax buttons")


def _stub_scan_status(page, **fields):
    status = {"running": False, "directory": "/rides", "exists": True,
              "total": 5, "found": 5, "imported": 2, "skipped": 0,
              "not_offered": 0, "unread": 0, "incomplete": False,
              "error": None, "ftp_estimate": None, **fields}
    page.route("**/api/scan/status", lambda route: route.fulfill(json=status))


SCAN_MESSAGES = [
    ({"incomplete": True, "error": "the connector stopped responding"},
     "Scan incomplete: the connector stopped responding"),
    ({"error": "boom"}, "Scan failed: boom"),
    ({"unread": 1}, "1 could not be imported and will be retried"),
    ({"deferred": True, "notice": "It will run when the ride ends."},
     "Scan deferred: It will run when the ride ends. 2 "),
]


@pytest.mark.parametrize("fields, expected", SCAN_MESSAGES)
def test_activities_page_keeps_an_unfinished_scan_visible(
    page, live_server, console_errors, fields, expected
):
    """Shown on load, because finish() reloads the page right after a scan."""
    _stub_scan_status(page, **fields)
    page.goto(f"{live_server.base}/activities")
    playwright_api.expect(page.locator("#scanStatus")).to_contain_text(expected)
    _assert_clean(console_errors, "/activities")


@pytest.mark.parametrize("fields, expected", SCAN_MESSAGES)
def test_setup_wizard_reports_an_unfinished_scan(
    page, live_server, console_errors, fields, expected
):
    _stub_scan_status(page, **fields)
    page.route("**/setup/check-directory", lambda route: route.fulfill(
        status=202, json={"fit_count": 5}))
    page.goto(live_server.base)
    page.locator("#setup-check-directory").dispatch_event("click")
    playwright_api.expect(
        page.locator("#setup-scan-status")).to_contain_text(expected)
    _assert_clean(console_errors, "setup wizard")


# What the rider reads or presses mid-ride. All of it has to be inside the
# viewport at once: full screen exists so that nobody scrolls from the saddle.
_FULLSCREEN_ESSENTIALS = (
    "#rideFullscreenBtn", "#rStatus", "#rPower", "#rTarget", "#rBlockLeft",
    "#rProgress", "#rCad", "#rHr", "#rElapsed", "#rWorkoutLeft", "#rideChart",
    "#ergBtn", "#endWorkoutBtn",
)

_FULLSCREEN_LAYOUT_JS = """(selectors) => {
    const panel = document.getElementById('rideFullscreenPanel');
    const outside = selectors.filter((selector) => {
        const el = document.querySelector(selector);
        const b = el.getBoundingClientRect();
        return !panel.contains(el) || b.height <= 0 || b.top < 0 || b.left < 0
            || b.bottom > innerHeight + 0.5 || b.right > innerWidth + 0.5;
    });
    // The unit ends the hero number; its box moves with overflowing text,
    // which the shrunken column around it would not show.
    const unit = document.querySelector('.ride-hero-value .unit').getBoundingClientRect();
    const side = document.querySelector('.ride-hero-side').getBoundingClientRect();
    return {
        outside: outside,
        scrolls: panel.scrollHeight > panel.clientHeight
            || panel.scrollWidth > panel.clientWidth,
        fills: panel.clientHeight === innerHeight && panel.clientWidth === innerWidth,
        heroOverlap: unit.right > side.left + 0.5,
        chart: document.getElementById('rideChart').getBoundingClientRect().height
            / innerHeight,
    };
}"""

_NO_FULLSCREEN_API_JS = """
Element.prototype.requestFullscreen = undefined;
Element.prototype.webkitRequestFullscreen = undefined;
"""


def _start_held_ride(page, live_server):
    page.add_init_script(_HOLD_RIDE_OPEN_JS)
    page.goto(f"{live_server.base}/ride")
    page.wait_for_load_state("networkidle")
    page.click("#simBtn")
    page.wait_for_function("() => !!window.__workout", timeout=_RIDE_WAIT_TIMEOUT)
    page.evaluate(
        """() => window.__deliver({status: 'running', elapsed: 700,
            total: window.__workout.duration_s, power: 1213, cadence: 91, hr: 147,
            target_watts: 185, target_free: false, segment_index: 1,
            segment_count: window.__workout.profile.length, progress: 0.25,
            intensity_bias: 1.03})"""
    )


def _wait_for_fullscreen(page, on):
    _wait_for_ride(page, "document.getElementById('rideFullscreenBtn')"
                         f".getAttribute('aria-pressed') === '{str(on).lower()}'")


@pytest.mark.parametrize("native", [True, False], ids=["native", "fallback"])
def test_ride_fullscreen_fits_readouts_and_chart_without_scrolling(
    page, live_server, console_errors, native
):
    """Power, clocks, chart and End ride share one screen at every laptop size.

    The chart is sized by what the readouts leave over, so it also has to
    follow the viewport down again: Chart.js writes a pixel height on the
    canvas, and a canvas left in flow would hold the old height open.
    """
    if not native:
        page.add_init_script(_NO_FULLSCREEN_API_JS)
    _start_held_ride(page, live_server)
    page.click("#rideFullscreenBtn")
    _wait_for_fullscreen(page, True)
    assert page.evaluate("!!document.fullscreenElement") is native
    assert page.inner_text("#rideFullscreenBtn") == "Exit full screen"

    # Largest first, so every later size has to shrink the chart.
    sizes = [
        (1512, 982, 0.4), (1440, 900, 0.4), (1512, 860, 0.4), (1280, 720, 0.4),
        (390, 844, 0.2), (844, 390, 0.3),
    ]
    if native:
        # Chromium refuses to resize a window that is natively full screen,
        # so that mode is measured at the one size it was entered at.
        sizes = [(None, None, 0.4)]
    for width, height, min_chart in sizes:
        if width:
            page.set_viewport_size({"width": width, "height": height})
        page.wait_for_timeout(250)
        layout = page.evaluate(_FULLSCREEN_LAYOUT_JS, list(_FULLSCREEN_ESSENTIALS))
        where = f"{width}x{height}: {layout}"
        assert layout["fills"], where
        assert not layout["outside"], where
        assert not layout["scrolls"], where
        assert not layout["heroOverlap"], where
        assert layout["chart"] >= min_chart, where

    _assert_clean(console_errors, "/ride full-screen layout")


def test_ride_fullscreen_shows_the_sensor_notice_and_yields_escape_to_dialogs(
    page, live_server, console_errors
):
    page.add_init_script(_NO_FULLSCREEN_API_JS)
    _start_held_ride(page, live_server)
    page.click("#rideFullscreenBtn")
    _wait_for_fullscreen(page, True)

    # A sensor that failed to bind is reported inside the full-screen view.
    page.evaluate("window.__deliver({status: 'connected', devices: {},"
                  " workout: window.__workout,"
                  " warnings: ['HR strap did not answer.']})")
    page.wait_for_selector("#sensorNotice")
    page.wait_for_timeout(200)
    layout = page.evaluate(
        _FULLSCREEN_LAYOUT_JS, list(_FULLSCREEN_ESSENTIALS) + ["#sensorNotice"])
    assert not layout["outside"] and not layout["scrolls"], layout

    # Escape answers an open dialog first and leaves full screen second.
    page.evaluate("document.getElementById('endRideDialog').showModal()")
    page.keyboard.press("Escape")
    _wait_for(page, "!document.getElementById('endRideDialog').open")
    assert page.get_attribute("#rideFullscreenBtn", "aria-pressed") == "true"
    page.keyboard.press("Escape")
    _wait_for_fullscreen(page, False)
    assert page.inner_text("#rideFullscreenBtn") == "Full screen"

    # End ride from full screen comes back to the page and asks.
    page.click("#rideFullscreenBtn")
    _wait_for_fullscreen(page, True)
    page.click("#endWorkoutBtn")
    _wait_for(page, "document.getElementById('endRideDialog').open")
    assert page.get_attribute("#rideFullscreenBtn", "aria-pressed") == "false"
    page.click("#endRideCancelBtn")

    _assert_clean(console_errors, "/ride full-screen escape")
