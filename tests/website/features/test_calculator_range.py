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

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        self.page.goto(self.url)
        self.display = self.page.get_by_role("status", name="Calculator display")

    def press(self, *names):
        for name in names:
            self.page.get_by_role("button", name=name, exact=True).click()

    def test_out_of_range_operands_show_error_and_clear_restores_calculation(self):
        range_error = "Input exceeds the supported number range"

        self.press(*"9007199254740993", "Subtract", *"9007199254740992", "Equals")
        expect(self.display).to_have_text(range_error)

        self.press("AC (All clear)")
        expect(self.display).to_have_text("0")
        self.press(*"9007199254740991")
        expect(self.display).to_have_text("9007199254740991")
        self.press("Subtract", *"9007199254740992", "Equals")
        expect(self.display).to_have_text(range_error)

        self.press("AC (All clear)")
        expect(self.display).to_have_text("0")
        self.press(*"9007199254740991", "Subtract", *"9007199254740990", "Equals")
        expect(self.display).to_have_text("1")

    def test_out_of_range_result_shows_error_and_clear_restores_calculation(self):
        self.press(*"9007199254740991", "Add", "2", "Equals")
        expect(self.display).to_have_text("Number out of range")
        self.press("Subtract", *"9007199254740991", "Equals")
        expect(self.display).to_have_text("Number out of range")

        self.press("AC (All clear)")
        expect(self.display).to_have_text("0")
        self.press(*"9007199254740990", "Add", "1", "Equals")
        expect(self.display).to_have_text("9007199254740991")
        self.press("Subtract", "1", "Equals")
        expect(self.display).to_have_text("9007199254740990")

    def test_fractional_operand_and_result_near_range_limit(self):
        self.press(*"9007199254740990", "Decimal point", "1")
        expect(self.display).to_have_text("9007199254740990.1")
        self.press("Subtract", *"9007199254740990", "Equals")
        expect(self.display).to_have_text("0.1")

        self.press("Add", *"9007199254740990", "Equals")
        expect(self.display).to_have_text("9007199254740990.1")
        self.press("Multiply", "1", "Equals")
        expect(self.display).to_have_text("9007199254740990.1")
        self.press("Subtract", *"9007199254740990", "Equals")
        expect(self.display).to_have_text("0.1")

    def test_fraction_beyond_range_is_rejected_before_it_can_round_down(self):
        self.press(*"9007199254740991", "Decimal point", "1")
        expect(self.display).to_have_text("Input exceeds the supported number range")

        self.press("AC (All clear)", *"9007199254740991", "Add", "Decimal point", "1", "Equals")
        expect(self.display).to_have_text("Number out of range")

    def test_division_by_one_retains_fraction_near_range_limit(self):
        self.press(*"9007199254740990", "Decimal point", "1", "Divide", "1", "Equals")
        expect(self.display).to_have_text("9007199254740990.1")
        self.press("Subtract", *"9007199254740990", "Equals")
        expect(self.display).to_have_text("0.1")

    def test_percent_retains_fraction_near_range_limit(self):
        self.press(*"9007199254740990", "Decimal point", "1", "Percent")
        expect(self.display).to_have_text("90071992547409.901")
        self.press("Multiply", "1", "0", "0", "Equals")
        expect(self.display).to_have_text("9007199254740990.1")

    def test_repeating_quotient_rounds_display_and_retains_value(self):
        self.press("2", "Toggle sign", "Divide", "3", "Equals")
        expect(self.display).to_have_text("-0.666666666666667")
        self.press("Multiply", "3", "Equals")
        expect(self.display).to_have_text("-2")
