import functools
import itertools
import re
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


class TestModernDesign(unittest.TestCase):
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

    def assert_layout(self, page, elements, width):
        self.assertEqual(page.locator("html").evaluate("node => node.scrollWidth"), width)
        boxes = []
        for element in elements:
            expect(element).to_be_visible()
            box = element.bounding_box()
            self.assertIsNotNone(box)
            self.assertGreaterEqual(box["x"], 0)
            self.assertLessEqual(box["x"] + box["width"], width)
            boxes.append(box)
        for first, second in itertools.combinations(boxes, 2):
            overlap_x = min(first["x"] + first["width"], second["x"] + second["width"]) - max(first["x"], second["x"])
            overlap_y = min(first["y"] + first["height"], second["y"] + second["height"]) - max(first["y"], second["y"])
            self.assertTrue(overlap_x <= 0 or overlap_y <= 0, (first, second))
        return boxes

    def assert_keypad_layout(self, page, display, buttons, width):
        expect(buttons).to_have_count(20)
        display_box, *keys = self.assert_layout(page, [display, *buttons.all()], width)
        rows = [keys[start:start + 4] for start in range(0, len(keys), 4)]
        columns = rows[0]

        self.assertLess(display_box["y"] + display_box["height"], columns[0]["y"])
        self.assertAlmostEqual(display_box["x"], columns[0]["x"], delta=1)
        self.assertAlmostEqual(
            display_box["x"] + display_box["width"],
            columns[-1]["x"] + columns[-1]["width"],
            delta=1,
        )
        for left, right in zip(columns, columns[1:]):
            self.assertLess(left["x"] + left["width"], right["x"])
        for upper, lower in zip(rows, rows[1:]):
            self.assertLess(
                max(key["y"] + key["height"] for key in upper),
                min(key["y"] for key in lower),
            )
        for row in rows:
            for key, column in zip(row, columns):
                self.assertAlmostEqual(key["y"], row[0]["y"], delta=1)
                self.assertAlmostEqual(key["height"], row[0]["height"], delta=1)
                self.assertAlmostEqual(key["x"], column["x"], delta=1)
                self.assertAlmostEqual(key["width"], columns[0]["width"], delta=1)

    def test_mobile_welcome_heading_fits_with_enlarged_text(self):
        width = 320
        with self.browser.new_context(viewport={"width": width, "height": 800}) as context:
            page = context.new_page()
            page.goto(f"{self.site}/index.html")
            welcome = page.get_by_role("region", name="Welcome")
            heading = welcome.get_by_role("heading", name="Welcome")
            default_size = heading.evaluate("node => parseFloat(getComputedStyle(node).fontSize)")
            page.add_style_tag(content="html { font-size: 200%; }")
            enlarged_size = heading.evaluate("node => parseFloat(getComputedStyle(node).fontSize)")
            self.assertGreaterEqual(enlarged_size, default_size * 2)

            card, = self.assert_layout(page, [welcome], width)
            expect(heading).to_be_visible()
            text_boxes = heading.evaluate("""node => {
                const range = document.createRange();
                range.selectNodeContents(node);
                return Array.from(range.getClientRects(), rect => rect.toJSON());
            }""")
            self.assertTrue(text_boxes)
            for box in text_boxes:
                self.assertGreater(box["width"], 0)
                self.assertGreaterEqual(box["left"], card["x"])
                self.assertLessEqual(box["right"], card["x"] + card["width"])
                self.assertGreaterEqual(box["top"], card["y"])
                self.assertLessEqual(box["bottom"], card["y"] + card["height"])

    def test_responsive_navigation_and_calculator(self):
        for width in (320, 1280):
            with self.subTest(width=width), self.browser.new_context(
                viewport={"width": width, "height": 800}, reduced_motion="reduce"
            ) as context:
                page = context.new_page()
                page.goto(f"{self.site}/index.html")
                nav = page.get_by_role("navigation", name="Main navigation")
                self.assert_layout(page, nav.get_by_role("link").all(), width)
                sections = page.locator("main > section").all()
                self.assertEqual(len(sections), 3)
                _, about, contact = self.assert_layout(page, sections, width)
                if width == 320:
                    self.assertGreater(contact["y"], about["y"])
                    self.assertEqual(contact["x"], about["x"])
                else:
                    self.assertEqual(about["y"], contact["y"])
                    self.assertGreater(contact["x"], about["x"])

                page.keyboard.press("Tab")
                home = nav.get_by_role("link", name="Home", exact=True)
                expect(home).to_be_focused()
                expect(home).to_have_css("outline-style", "solid")
                expect(home).to_have_css("outline-width", "2px")
                for name in ("About", "Contact", "Calculator"):
                    page.keyboard.press("Tab")
                    link = nav.get_by_role("link", name=name, exact=True)
                    expect(link).to_be_focused()
                page.keyboard.press("Enter")
                expect(page).to_have_url(f"{self.site}/calculator.html")
                expect(nav.get_by_role("link", name="Calculator")).to_have_attribute("aria-current", "page")
                self.assert_layout(page, nav.get_by_role("link").all(), width)

                buttons = page.get_by_role("region", name="Calculator").get_by_role("button")
                display = page.get_by_role("status", name="Calculator display")
                self.assert_keypad_layout(page, display, buttons, width)
                for name in ("8", "Divide", "0", "Equals"):
                    page.get_by_role("button", name=name, exact=True).click()
                expect(display).to_have_text("Cannot divide by zero")
                self.assert_keypad_layout(page, display, buttons, width)
                for name in ("AC (All clear)", "6", "Multiply"):
                    page.get_by_role("button", name=name, exact=True).click()
                multiply = page.get_by_role("button", name="Multiply", exact=True)
                expect(multiply).to_have_attribute("aria-pressed", "true")
                page.get_by_role("button", name="7", exact=True).click()
                page.get_by_role("button", name="Equals", exact=True).click()
                expect(display).to_have_text("42")
                expect(multiply).to_have_attribute("aria-pressed", "false")

                nav.get_by_role("link", name="About", exact=True).click()
                expect(page).to_have_url(f"{self.site}/index.html#about")
                expect(page.locator("#about:target")).to_be_in_viewport()
                nav.get_by_role("link", name="Contact", exact=True).click()
                expect(page).to_have_url(f"{self.site}/index.html#contact")
                expect(page.locator("#contact:target")).to_be_in_viewport()

    def assert_text_contrast(self, element, surface=None, *, backgrounds=None):
        def luminance(rgb):
            channels = [int(channel) / 255 for channel in rgb.removeprefix("rgb(").removesuffix(")").split(", ")]
            linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in channels]
            return sum(value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722)))

        foreground = element.evaluate("node => getComputedStyle(node).color")
        if backgrounds is None:
            surface = element if surface is None else surface
            backgrounds = (surface.evaluate("node => getComputedStyle(node).backgroundColor"),)
        for background in backgrounds:
            dark, light = sorted((luminance(foreground), luminance(background)))
            self.assertGreaterEqual((light + 0.05) / (dark + 0.05), 4.5, (foreground, background))

    def test_shared_surfaces_palette_and_contrast(self):
        with self.browser.new_context(reduced_motion="reduce", color_scheme="light") as context:
            page = context.new_page()
            page.goto(f"{self.site}/index.html")
            about = page.locator("#about")
            contact = page.locator("#contact")
            expect(about).to_have_css("border-top-color", "rgb(32, 76, 176)")
            expect(contact).to_have_css("border-top-color", "rgb(7, 100, 81)")
            for section in (about, contact):
                self.assert_text_contrast(section.locator("p"), section)
            header = page.locator(".site-header")
            card_radius = about.evaluate("node => getComputedStyle(node).borderRadius")
            card_surface = about.evaluate("node => getComputedStyle(node).backgroundColor")
            header_surface = header.evaluate("node => getComputedStyle(node).backgroundColor")
            welcome = page.get_by_role("region", name="Welcome")
            gradient = welcome.evaluate("node => getComputedStyle(node).backgroundImage")
            self.assertIn("linear-gradient", gradient)
            stops = re.findall(r"rgb\(\d+, \d+, \d+\)", gradient)
            self.assertEqual(len(stops), 3, gradient)
            for text in (welcome.get_by_role("heading", name="Welcome"), welcome.locator("p")):
                self.assert_text_contrast(text, backgrounds=stops)

            calculator_link = page.get_by_role("link", name="Calculator", exact=True)
            zero_durations = re.compile(r"^0s(?:, 0s)*$")
            expect(calculator_link).to_have_css("transition-duration", zero_durations)
            calculator_link.click()
            expect(header).to_have_css("background-color", header_surface)
            panel = page.get_by_role("region", name="Calculator")
            expect(panel).to_have_css("border-radius", card_radius)
            expect(panel).to_have_css("background-color", card_surface)
            expect(panel).to_have_css("border-top-color", "rgb(82, 46, 176)")
            equals = page.get_by_role("button", name="Equals", exact=True)
            expect(equals).to_have_css("transition-duration", zero_durations)
            self.assert_text_contrast(equals)
            equals.hover()
            expect(equals).to_have_css("background-color", "rgb(32, 76, 176)")
            self.assert_text_contrast(equals)
            page.mouse.down()
            try:
                expect(equals).to_have_css("background-color", "rgb(41, 32, 94)")
                self.assert_text_contrast(equals)
            finally:
                page.mouse.up()
            expect(equals).to_have_css("background-color", "rgb(32, 76, 176)")
            self.assert_text_contrast(page.get_by_role("status", name="Calculator display"))

    def test_calculator_keyboard_focus_and_selected_operator_feedback(self):
        with self.browser.new_context(reduced_motion="reduce", color_scheme="light") as context:
            page = context.new_page()
            page.goto(f"{self.site}/calculator.html")
            nav = page.get_by_role("navigation", name="Main navigation")
            for name in ("Home", "About", "Contact", "Calculator"):
                page.keyboard.press("Tab")
                expect(nav.get_by_role("link", name=name, exact=True)).to_be_focused()

            page.keyboard.press("Tab")
            expect(nav.get_by_role("button", name="Switch to dark mode", exact=True)).to_be_focused()
            clear = page.get_by_role("button", name="AC (All clear)", exact=True)
            page.keyboard.press("Tab")
            expect(clear).to_be_focused()
            expect(clear).to_have_css("outline-style", "solid")
            expect(clear).to_have_css("outline-width", "2px")
            expect(clear).to_have_css("outline-color", "rgb(32, 76, 176)")

            add = page.get_by_role("button", name="Add", exact=True)
            page.get_by_role("button", name="6", exact=True).click()
            add.click()
            expect(add).to_have_attribute("aria-pressed", "true")
            add.hover()
            expect(add).to_have_css("background-color", "rgb(32, 76, 176)")
            page.mouse.down()
            try:
                expect(add).to_have_attribute("aria-pressed", "true")
                expect(add).to_have_css("background-color", "rgb(41, 32, 94)")
                self.assert_text_contrast(add)
            finally:
                page.mouse.up()
            expect(add).to_have_css("background-color", "rgb(32, 76, 176)")
