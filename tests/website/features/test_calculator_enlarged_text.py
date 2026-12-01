import functools
import itertools
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


class TestCalculatorEnlargedText(unittest.TestCase):
    def test_mobile_key_labels_fit_at_double_text_size(self):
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
        width = 320
        page = browser.new_page(viewport={"width": width, "height": 800})
        page.goto(f"http://127.0.0.1:{server.server_port}/calculator.html")
        panel = page.get_by_role("region", name="Calculator")
        buttons = panel.get_by_role("button")
        expect(buttons).to_have_count(20)
        clear = buttons.filter(has_text="AC")
        font_size = "node => parseFloat(getComputedStyle(node).fontSize)"
        default_size = clear.evaluate(font_size)
        page.add_style_tag(content="html { font-size: 200%; }")
        self.assertGreaterEqual(clear.evaluate(font_size), 2 * default_size)
        self.assertEqual(page.locator("html").evaluate("node => node.scrollWidth"), width)

        panel_box = panel.bounding_box()
        self.assertIsNotNone(panel_box)
        keys = []
        for button in buttons.all():
            expect(button).to_be_visible()
            geometry = button.evaluate("""node => {
                const key = node.getBoundingClientRect();
                const style = getComputedStyle(node);
                const range = document.createRange();
                range.selectNodeContents(node);
                return {
                    key: key.toJSON(),
                    content: {
                        left: key.left + parseFloat(style.borderLeftWidth) + parseFloat(style.paddingLeft),
                        right: key.right - parseFloat(style.borderRightWidth) - parseFloat(style.paddingRight),
                    },
                    fragments: Array.from(range.getClientRects(), rect => rect.toJSON()),
                    label: node.textContent,
                };
            }""")
            key = geometry["key"]
            content = geometry["content"]
            with self.subTest(label=geometry["label"]):
                self.assertGreaterEqual(key["left"], panel_box["x"])
                self.assertLessEqual(key["right"], panel_box["x"] + panel_box["width"])
                fragments = geometry["fragments"]
                self.assertEqual(len(fragments), 1, fragments)
                label = fragments[0]
                self.assertGreater(label["width"], 0)
                self.assertGreaterEqual(label["left"], content["left"] - 0.5)
                self.assertLessEqual(label["right"], content["right"] + 0.5)
                self.assertGreaterEqual(label["top"], key["top"])
                self.assertLessEqual(label["bottom"], key["bottom"])
            keys.append(key)

        for first, second in itertools.combinations(keys, 2):
            overlap_x = min(first["right"], second["right"]) - max(first["left"], second["left"])
            overlap_y = min(first["bottom"], second["bottom"]) - max(first["top"], second["top"])
            self.assertTrue(overlap_x <= 0 or overlap_y <= 0, (first, second))
