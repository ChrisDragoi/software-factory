import functools
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


class ProjectSiteHandler(SimpleHTTPRequestHandler):
    project_prefix = "/project"

    def send_head(self):
        if not urlsplit(self.path).path.startswith(self.project_prefix + "/"):
            self.send_error(404)
            return None
        return super().send_head()

    def translate_path(self, path):
        return super().translate_path(path.removeprefix(self.project_prefix))

    def log_message(self, format, *args):
        pass


class TestCalculator(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        website = Path(__file__).resolve().parents[3] / "website"
        handler = functools.partial(ProjectSiteHandler, directory=str(website))
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.addClassCleanup(server.server_close)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join)
        cls.addClassCleanup(server.shutdown)
        site = f"http://127.0.0.1:{server.server_port}{ProjectSiteHandler.project_prefix}"
        cls.home = f"{site}/index.html"
        cls.calculator = f"{site}/calculator.html"
        playwright = cls.enterClassContext(sync_playwright())
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.errors = []
        self.open_calculator()

    def open_calculator(self, **context_options):
        context = self.browser.new_context(**context_options)
        self.addCleanup(context.close)
        self.page = context.new_page()
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.goto(self.home)
        self.navigation().get_by_role("link", name="Calculator", exact=True).click()
        expect(self.page).to_have_url(self.calculator)
        self.display = self.page.get_by_role("status", name="Calculator display")
        expect(self.display).to_have_text("0")

    def navigation(self):
        return self.page.get_by_role("navigation", name="Main navigation")

    def press(self, *buttons):
        for name in buttons:
            self.page.get_by_role("button", name=name, exact=True).click()

    def test_arithmetic_and_decimal_operands(self):
        examples = (
            (("1", "2", "Add", "8"), "20"),
            (("5", "Subtract", "9"), "-4"),
            (("6", "Multiply", "7"), "42"),
            (("2", "0", "Divide", "4"), "5"),
            (("1", "Decimal point", "5", "Add", "2", "Decimal point", "2", "5"), "3.75"),
        )
        for buttons, result in examples:
            with self.subTest(buttons=buttons):
                self.press("AC (All clear)", *buttons, "Equals")
                expect(self.display).to_have_text(result)

    def test_large_result_retains_fractional_part(self):
        self.press(*"999999999999999", "Decimal point", "5", "Add", "0", "Equals")
        expect(self.display).to_have_text("999999999999999.5")

    def test_current_input_percentage_sign_and_delete(self):
        self.press("5", "0")
        expect(self.display).to_have_text("50")
        self.press("Percent")
        expect(self.display).to_have_text("0.5")
        self.press("Toggle sign")
        expect(self.display).to_have_text("-0.5")
        self.press("Toggle sign")
        expect(self.display).to_have_text("0.5")
        self.press("AC (All clear)", "1", "2", "3", "DEL (Delete last digit)")
        expect(self.display).to_have_text("12")
        self.press("Add", "4", "5", "DEL (Delete last digit)", "Equals")
        expect(self.display).to_have_text("16")

    def test_delete_removes_digit_before_trailing_decimal_point(self):
        self.press("1", "2", "Decimal point")
        expect(self.display).to_have_text("12.")
        self.press("DEL (Delete last digit)")
        expect(self.display).to_have_text("1")
        self.press("Add", "3", "Equals")
        expect(self.display).to_have_text("4")

    def test_delete_on_percentage_in_scientific_notation(self):
        self.press("0", "Decimal point", *"00001", "Percent")
        expect(self.display).to_have_text("1e-7")
        self.press("DEL (Delete last digit)")
        expect(self.display).to_have_text("0.000000")
        self.press("Add", "0", "Equals")
        expect(self.display).to_have_text("0")

    def test_percent_converted_right_operand_remains_editable(self):
        self.press("1", "Add", "5", "0", "Percent")
        expect(self.display).to_have_text("0.5")
        self.press("2")
        expect(self.display).to_have_text("0.52")
        self.press("Equals")
        expect(self.display).to_have_text("1.52")

    def test_sequential_calculations_preserve_safe_integer_results(self):
        self.press(*"1000000000000001", "Add", "0", "Equals")
        expect(self.display).to_have_text("1000000000000001")
        self.press("Subtract", *"1000000000000000", "Equals")
        expect(self.display).to_have_text("1")

    def test_sequential_decimal_addition_and_subtraction_cancel(self):
        self.press("0", "Decimal point", "1", "Add", "0", "Decimal point", "2", "Equals")
        expect(self.display).to_have_text("0.3")
        self.press("Subtract", "0", "Decimal point", "3", "Equals")
        expect(self.display).to_have_text("0")

    def test_decimal_product_cancels_when_subtracting_same_value(self):
        self.press("0", "Decimal point", "1", "Multiply", "0", "Decimal point", "2", "Equals")
        expect(self.display).to_have_text("0.02")
        self.press("Subtract", "0", "Decimal point", "0", "2", "Equals")
        expect(self.display).to_have_text("0")

    def test_sequential_calculations_use_result_before_display_rounding(self):
        self.press("1", "Divide", "3", "Equals")
        expect(self.display).to_have_text("0.333333333333333")
        self.press("Multiply")
        expect(self.display).to_have_text("0.333333333333333")
        self.press("3", "Equals")
        expect(self.display).to_have_text("1")

    def test_sequential_calculations_and_clear_pending_operation(self):
        self.press("1", "2", "Add", "8", "Equals")
        expect(self.display).to_have_text("20")
        self.press("Multiply", "3", "Equals")
        expect(self.display).to_have_text("60")
        self.press("Subtract", "AC (All clear)")
        expect(self.display).to_have_text("0")
        self.press("4", "Equals")
        expect(self.display).to_have_text("4")

    def test_division_by_zero_and_recovery(self):
        self.press("8", "Divide", "0", "Equals")
        expect(self.display).to_have_text("Cannot divide by zero")
        self.press("AC (All clear)")
        expect(self.display).to_have_text("0")
        self.press("8", "Divide", "2", "Equals")
        expect(self.display).to_have_text("4")
        self.assertEqual(self.errors, [])

    def test_duplicate_decimal_and_missing_operand(self):
        self.press("1", "Decimal point", "5", "Decimal point", "2")
        expect(self.display).to_have_text("1.52")
        self.press("Add", "Equals")
        expect(self.display).to_have_text("1.52")
        self.press("Decimal point", "4", "8", "Equals")
        expect(self.display).to_have_text("2")
        self.assertEqual(self.errors, [])

    def assert_calculator_layout(self, width):
        calculator = self.page.get_by_role("region", name="Calculator")
        buttons = calculator.get_by_role("button")
        expect(calculator).to_be_visible()
        expect(self.display).to_be_visible()
        expect(buttons).to_have_count(20)
        self.assertEqual(self.page.evaluate("window.innerWidth"), width)
        self.assertEqual(
            self.page.locator("html").evaluate("element => element.scrollWidth"),
            width,
        )
        panel = calculator.bounding_box()
        self.assertIsNotNone(panel)
        self.assertGreater(panel["x"], 0)
        self.assertLess(panel["x"] + panel["width"], width)
        for name in map(str, range(10)):
            expect(calculator.get_by_role("button", name=name, exact=True)).to_be_visible()
        for button in buttons.all():
            box = button.bounding_box()
            self.assertIsNotNone(box)
            self.assertGreaterEqual(box["x"], panel["x"])
            self.assertLessEqual(box["x"] + box["width"], panel["x"] + panel["width"])
            self.assertGreaterEqual(box["height"], 44)

    def assert_navigation_round_trip(self):
        self.navigation().get_by_role("link", name="Home", exact=True).click()
        expect(self.page).to_have_url(self.home)
        expect(self.page.get_by_role("heading", name="Welcome")).to_be_visible()
        self.navigation().get_by_role("link", name="Calculator", exact=True).click()
        expect(self.page).to_have_url(self.calculator)

    def test_navigation_and_desktop_layout(self):
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.assert_calculator_layout(1280)
        self.press("AC (All clear)", "2", "Add", "3", "Equals")
        expect(self.display).to_have_text("5")
        self.assert_navigation_round_trip()

    def test_navigation_and_mobile_touch_layout(self):
        self.open_calculator(
            viewport={"width": 320, "height": 640},
            is_mobile=True,
            has_touch=True,
            device_scale_factor=2,
        )
        self.assert_calculator_layout(320)
        for name in ("AC (All clear)", "2", "Add", "3", "Equals"):
            self.page.get_by_role("button", name=name, exact=True).tap()
        expect(self.display).to_have_text("5")
        self.assert_navigation_round_trip()
