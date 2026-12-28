# Criterion: The theme preference persists when navigating between pages.
# Rationale: A cached history entry must refresh its palette and toggle after
# the user changes the saved preference on another page.
import functools
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


class TestThemeHistory(unittest.TestCase):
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
        # Allow Chromium to retain documents across history navigation.
        cls.browser = playwright.chromium.launch(
            channel="chromium",
            args=["--enable-features=BackForwardCache"],
            ignore_default_args=["--disable-back-forward-cache"]
        )
        cls.addClassCleanup(cls.browser.close)

    def assert_theme(self, page, theme):
        expect(page.locator("html")).to_have_css("color-scheme", theme)
        background = "rgb(18, 23, 37)" if theme == "dark" else "rgb(245, 247, 252)"
        expect(page.locator("body")).to_have_css("background-color", background)
        action, icon = ("light", "☀") if theme == "dark" else ("dark", "☾")
        nav = page.get_by_role("navigation", name="Main navigation")
        toggle = nav.get_by_role("button", name=f"Switch to {action} mode", exact=True)
        expect(toggle).to_be_visible()
        expect(toggle.locator("[data-theme-action]")).to_have_text(f"{action.title()} mode")
        expect(toggle.locator("[data-theme-icon]")).to_have_text(icon)
        return toggle

    def test_history_restores_latest_theme_and_toggle(self):
        home = f"{self.site}/index.html"
        calculator = f"{self.site}/calculator.html"
        with self.browser.new_context(color_scheme="light") as context:
            context.add_init_script("""
                window.addEventListener("pageshow", event => {
                    window.historyRestored = event.persisted;
                });
            """)
            page = context.new_page()
            page.goto(home)
            self.assert_theme(page, "light")
            page.get_by_role("link", name="Calculator", exact=True).click()
            expect(page).to_have_url(calculator)
            self.assert_theme(page, "light").click()
            self.assert_theme(page, "dark")
            self.assertEqual(page.evaluate("localStorage.getItem('theme')"), "dark")

            page.go_back(wait_until="commit")
            expect(page).to_have_url(home)
            page.wait_for_function("window.historyRestored === true")
            self.assert_theme(page, "dark").click()
            self.assert_theme(page, "light")
            self.assertEqual(page.evaluate("localStorage.getItem('theme')"), "light")

            page.go_forward(wait_until="commit")
            expect(page).to_have_url(calculator)
            page.wait_for_function("window.historyRestored === true")
            self.assert_theme(page, "light")
            expect(page.get_by_role("status", name="Calculator display")).to_be_visible()
