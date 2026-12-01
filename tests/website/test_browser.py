import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import unquote, urljoin, urlsplit

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[2] / "website"


class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = partial(SimpleHTTPRequestHandler, directory=ROOT)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.addClassCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(server.shutdown)
        cls.url = f"http://127.0.0.1:{server.server_port}/"
        playwright = cls.enterClassContext(sync_playwright())
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def check_homepage(self, **context_options):
        context = self.browser.new_context(**context_options)
        self.addCleanup(context.close)
        page = context.new_page()
        page.set_default_timeout(5000)
        errors = []
        stylesheets = []

        def observe_response(response):
            if response.status >= 400:
                errors.append(f"HTTP {response.status}: {response.url}")
            if response.ok and response.request.resource_type == "stylesheet":
                stylesheets.append(response.url)

        page.on("response", observe_response)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
        page.on("requestfailed", lambda request: errors.append(f"{request.failure}: {request.url}"))

        response = page.goto(self.url)
        self.assertTrue(response and response.ok)
        self.assertTrue(page.locator("main").is_visible())
        self.assertIn(urljoin(self.url, "styles.css"), stylesheets)
        self.assertEqual(page.locator("body").evaluate("(body) => getComputedStyle(body).display"), "flex")
        self.assert_no_overflow(page)

        links = page.locator("nav a[href]")
        self.assertGreater(links.count(), 0)
        home = urlsplit(self.url)
        sections = set()
        for link in links.all():
            href = link.get_attribute("href")
            url = urljoin(self.url, href)
            target = urlsplit(url)
            self.assertEqual((target.scheme, target.netloc), (home.scheme, home.netloc), href)
            if target.path == home.path:
                self.assertTrue(target.fragment, href)
                link.click()
                sections.add(unquote(target.fragment))
            else:
                document_url = target._replace(fragment="").geturl()
                with page.expect_response(
                    lambda response: response.url == document_url
                    and response.request.is_navigation_request()
                    and response.frame == page.main_frame
                ) as navigation:
                    link.click()
                self.assertTrue(navigation.value.ok, href)
            page.wait_for_url(url, timeout=5000)
            if target.fragment:
                self.assertTrue(page.evaluate("(id) => !!document.getElementById(id)", unquote(target.fragment)), href)
            self.assert_no_overflow(page)
            if target.path != home.path:
                response = page.goto(self.url)
                self.assertTrue(response and response.ok)
        self.assertTrue({"home", "about", "contact"} <= sections, sections)
        self.assertFalse(errors, "\n".join(errors))

    def assert_no_overflow(self, page):
        viewport, document = page.evaluate(
            "() => [document.documentElement.clientWidth, document.documentElement.scrollWidth]"
        )
        self.assertLessEqual(document, viewport)

    def test_desktop(self):
        self.check_homepage(viewport={"width": 1280, "height": 800})

    def test_mobile(self):
        self.check_homepage(
            viewport={"width": 360, "height": 800},
            is_mobile=True,
            has_touch=True,
        )
