import functools
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


class TestCurrentPageNavigation(unittest.TestCase):
    def test_calculator_link_keeps_its_indicator_through_pointer_states(self):
        website = Path(__file__).resolve().parents[3] / "website"
        handler = functools.partial(SimpleHTTPRequestHandler, directory=str(website))
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)

        playwright = self.enterContext(sync_playwright())
        browser = playwright.chromium.launch()
        self.addCleanup(browser.close)
        context = browser.new_context(reduced_motion="reduce")
        self.addCleanup(context.close)
        page = context.new_page()
        url = f"http://127.0.0.1:{server.server_port}/calculator.html"
        page.goto(url)
        nav = page.get_by_role("navigation", name="Main navigation")
        calculator = nav.get_by_role("link", name="Calculator", exact=True)

        for name in ("Home", "About", "Contact", "Calculator"):
            page.keyboard.press("Tab")
            expect(nav.get_by_role("link", name=name, exact=True)).to_be_focused()
        expect(calculator).to_have_css("outline-style", "solid")
        expect(calculator).to_have_css("outline-width", "2px")

        def assert_current_style(background, foreground, indicator):
            expect(calculator).to_have_attribute("aria-current", "page")
            expect(calculator).to_have_css("background-color", background)
            expect(calculator).to_have_css("color", foreground)
            expect(calculator).to_have_css("box-shadow", f"{indicator} 0px -2px 0px 0px inset")

        purple = "rgb(82, 46, 176)"
        white = "rgb(255, 255, 255)"
        resting = ("rgb(238, 232, 255)", purple, purple)
        hovered = ("rgb(234, 241, 255)", "rgb(32, 76, 176)", purple)
        assert_current_style(*resting)
        calculator.hover()
        assert_current_style(*hovered)
        page.mouse.down()
        try:
            assert_current_style(purple, white, white)
            page.get_by_role("heading", name="Calculator", exact=True).hover()
        finally:
            page.mouse.up()
        assert_current_style(*resting)
        expect(page).to_have_url(url)
