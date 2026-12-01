import functools
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


class TestCalculatorRange(unittest.TestCase):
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
        cls.url = f"http://127.0.0.1:{server.server_port}/calculator.html"
        playwright = cls.enterClassContext(sync_playwright())
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def test_out_of_range_operands_show_error_and_clear_restores_calculation(self):
        page = self.browser.new_page()
        self.addCleanup(page.close)
        page.goto(self.url)
        display = page.get_by_role("status", name="Calculator display")
        range_error = "Input exceeds the supported number range"

        def press(*names):
            for name in names:
                page.get_by_role("button", name=name, exact=True).click()

        press(*"9007199254740993", "Subtract", *"9007199254740992", "Equals")
        expect(display).to_have_text(range_error)

        press("AC (All clear)")
        expect(display).to_have_text("0")
        press(*"9007199254740991")
        expect(display).to_have_text("9007199254740991")
        press("Subtract", *"9007199254740992", "Equals")
        expect(display).to_have_text(range_error)

        press("AC (All clear)")
        expect(display).to_have_text("0")
        press(*"9007199254740991", "Subtract", *"9007199254740990", "Equals")
        expect(display).to_have_text("1")
