# CI repair: criterion: No visible theme flash occurs when loading a saved theme; rationale: Invoke the existing initialization probe so it records the first styled frame after reload and navigation instead of leaving the sample undefined and timing out.
import functools
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


class TestDarkMode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        website = Path(__file__).resolve().parents[3] / "website"
        handler = functools.partial(SimpleHTTPRequestHandler, directory=str(website))
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.addClassCleanup(server.server_close)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join)
        cls.addClassCleanup(server.shutdown)
        cls.site = f"http://127.0.0.1:{server.server_port}"
        playwright = cls.enterClassContext(sync_playwright())
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def navigation(self, page):
        return page.get_by_role("navigation", name="Main navigation")

    def assert_theme(self, page, theme):
        expect(page.locator("html")).to_have_css("color-scheme", theme)
        background = "rgb(18, 23, 37)" if theme == "dark" else "rgb(245, 247, 252)"
        expect(page.locator("body")).to_have_css("background-color", background)
        action, icon = ("light", "☀") if theme == "dark" else ("dark", "☾")
        toggle = self.navigation(page).get_by_role("button", name=f"Switch to {action} mode", exact=True)
        expect(toggle).to_be_visible()
        expect(toggle.locator("[aria-hidden=true]")).to_have_text(icon)
        return toggle

    def test_system_scheme_on_both_pages_without_saved_preference(self):
        for scheme in ("light", "dark"):
            with self.subTest(scheme=scheme), self.browser.new_context(color_scheme=scheme) as context:
                page = context.new_page()
                for path in ("index.html", "calculator.html"):
                    page.goto(f"{self.site}/{path}")
                    self.assert_theme(page, scheme)
                    self.assertEqual(page.evaluate("localStorage.length"), 0)

    def test_keyboard_selection_survives_reload_and_navigation_before_first_frame(self):
        for system_scheme, selected in (("light", "dark"), ("dark", "light")):
            with self.subTest(selected=selected), self.browser.new_context(color_scheme=system_scheme) as context:
                context.add_init_script("""(() => {
                    function sampleFrame() {
                        if (!document.body || getComputedStyle(document.body).display !== 'flex') {
                            requestAnimationFrame(sampleFrame);
                            return;
                        }
                        window.firstStyledScheme = getComputedStyle(document.documentElement).colorScheme;
                    }
                    requestAnimationFrame(sampleFrame);
                })()""")
                page = context.new_page()
                home = f"{self.site}/index.html"
                calculator = f"{self.site}/calculator.html"
                page.goto(home)
                self.assert_theme(page, system_scheme)
                nav = self.navigation(page)
                for name in ("Home", "About", "Contact", "Calculator"):
                    page.keyboard.press("Tab")
                    expect(nav.get_by_role("link", name=name, exact=True)).to_be_focused()
                page.keyboard.press("Tab")
                toggle = self.assert_theme(page, system_scheme)
                expect(toggle).to_be_focused()
                expect(toggle).to_have_css("outline-style", "solid")
                page.keyboard.press("Space")
                expect(self.assert_theme(page, selected)).to_be_focused()

                page.reload()
                self.assert_initial_theme(page, selected)
                nav.get_by_role("link", name="Calculator", exact=True).click()
                expect(page).to_have_url(calculator)
                self.assert_initial_theme(page, selected)
                nav.get_by_role("link", name="Home", exact=True).click()
                expect(page).to_have_url(home)
                self.assert_initial_theme(page, selected)

    def assert_initial_theme(self, page, theme):
        page.wait_for_function("window.firstStyledScheme !== undefined")
        self.assertEqual(page.evaluate("window.firstStyledScheme"), theme)
        self.assert_theme(page, theme)

    def test_touch_switching_and_calculation_in_both_themes(self):
        width = 320
        with self.browser.new_context(
            color_scheme="light", viewport={"width": width, "height": 640}, is_mobile=True, has_touch=True
        ) as context:
            page = context.new_page()
            page.goto(f"{self.site}/index.html")
            self.assert_theme(page, "light").tap()
            self.assert_theme(page, "dark")
            self.navigation(page).get_by_role("link", name="Calculator", exact=True).tap()
            panel = page.get_by_role("region", name="Calculator")
            display = panel.get_by_role("status", name="Calculator display")
            for theme in ("dark", "light"):
                with self.subTest(theme=theme):
                    toggle = self.assert_theme(page, theme)
                    self.assertEqual(page.locator("html").evaluate("node => node.scrollWidth"), width)
                    self.assertGreaterEqual(toggle.bounding_box()["height"], 44)
                    for name in ("AC (All clear)", "6", "Multiply"):
                        panel.get_by_role("button", name=name, exact=True).tap()
                    operator = panel.get_by_role("button", name="Multiply", exact=True)
                    expect(operator).to_have_attribute("aria-pressed", "true")
                    self.assert_contrast(display)
                    self.assert_contrast(operator)
                    self.assert_contrast(panel.get_by_role("button", name="Equals", exact=True))
                    for name in ("7", "Equals"):
                        panel.get_by_role("button", name=name, exact=True).tap()
                    expect(display).to_have_text("42")
                    if theme == "dark":
                        toggle.tap()
                        expect(display).to_have_text("42")

    def assert_contrast(self, element):
        colors = element.evaluate("node => { const style = getComputedStyle(node); return [style.color, style.backgroundColor]; }")

        def luminance(rgb):
            channels = [int(channel) / 255 for channel in rgb.removeprefix("rgb(").removesuffix(")").split(", ")]
            linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in channels]
            return sum(value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722)))

        dark, light = sorted(map(luminance, colors))
        self.assertGreaterEqual((light + 0.05) / (dark + 0.05), 4.5, colors)
