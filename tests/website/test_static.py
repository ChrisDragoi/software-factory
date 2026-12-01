import re
import unittest
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import html5lib
import tinycss2


ROOT = Path(__file__).resolve().parents[2] / "website"
ORIGIN = "https://website.test"
URL_ATTRIBUTES = {"href", "src", "poster", "action", "formaction", "cite", "background"}
# Collect the URL token before consuming its optional descriptors.
SRCSET_CANDIDATE = re.compile(r"[\s,]*(\S+)")


def srcset_urls(value):
    while match := SRCSET_CANDIDATE.match(value):
        reference = match[1]
        yield reference.rstrip(",")
        value = value[match.end():]
        if not reference.endswith(","):
            _, _, value = value.partition(",")


def css_urls(nodes):
    for node in nodes:
        if node.type == "error":
            raise ValueError(f"{node.source_line}:{node.source_column}: {node.message}")
        if node.type == "url":
            yield node.value
        elif node.type == "function" and node.lower_name == "url":
            arguments = [item for item in node.arguments if item.type not in {"whitespace", "comment"}]
            if len(arguments) != 1 or arguments[0].type != "string":
                raise ValueError(f"{node.source_line}:{node.source_column}: invalid url()")
            yield arguments[0].value
        elif node.type == "at-rule" and node.lower_at_keyword == "import":
            value = next((item for item in node.prelude if item.type not in {"whitespace", "comment"}), None)
            if value is not None and value.type == "string":
                yield value.value
        for attribute in ("prelude", "arguments"):
            children = getattr(node, attribute, None)
            if isinstance(children, list):
                yield from css_urls(children)
        content = getattr(node, "content", None)
        if content is not None:
            if node.type in {"qualified-rule", "at-rule"}:
                content = tinycss2.parse_blocks_contents(content)
            yield from css_urls(content)
        if node.type == "declaration":
            yield from css_urls(node.value)


class StaticSiteTests(unittest.TestCase):
    def setUp(self):
        self.documents = {}
        for path in sorted(ROOT.rglob("*.html")):
            parser = html5lib.HTMLParser(namespaceHTMLElements=False)
            tree = parser.parse(path.read_text(encoding="utf-8"))
            self.documents[path] = (tree, parser.errors)

    def check_reference(self, base, reference, stylesheet=False):
        target = urlsplit(urljoin(base, reference))
        if (target.scheme, target.netloc) != ("https", "website.test"):
            return
        path = (ROOT / unquote(target.path).lstrip("/")).resolve()
        self.assertTrue(path.is_relative_to(ROOT), f"Reference escapes website: {reference}")
        if path.is_dir() and target.path.endswith("/"):
            path = path / "index.html"
        self.assertTrue(path.is_file(), f"Missing resource: {reference}")
        if stylesheet:
            self.assertEqual(path.suffix.lower(), ".css", f"Expected CSS file: {reference}")
        if target.fragment and path in self.documents:
            tree, _ = self.documents[path]
            fragment = unquote(target.fragment)
            targets = {element.get("id") for element in tree.iter()}
            targets.update(element.get("name") for element in tree.iter("a"))
            if fragment.lower() != "top":
                self.assertIn(fragment, targets, f"Missing fragment: {reference}")

    def check_css(self, base, nodes):
        for reference in css_urls(nodes):
            self.check_reference(base, reference)

    def test_index_exists(self):
        self.assertTrue((ROOT / "index.html").is_file())

    def test_html_parses_and_references_resolve(self):
        self.assertTrue(self.documents, "No HTML documents found")
        for path, (tree, errors) in self.documents.items():
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertFalse(errors, errors)
                base = ORIGIN + "/" + path.relative_to(ROOT).as_posix()
                base_element = tree.find(".//base[@href]")
                if base_element is not None:
                    base = urljoin(base, base_element.get("href"))
                for element in tree.iter():
                    for attribute, reference in element.attrib.items():
                        if (attribute in URL_ATTRIBUTES and element.tag != "base") or (
                            attribute == "data" and element.tag == "object"
                        ):
                            stylesheet = (
                                element.tag == "link" and attribute == "href"
                                and "stylesheet" in element.get("rel", "").lower().split()
                            )
                            with self.subTest(tag=element.tag, reference=reference):
                                self.check_reference(base, reference, stylesheet)
                    for attribute in ("srcset", "imagesrcset"):
                        candidates = element.get(attribute, "")
                        for reference in srcset_urls(candidates):
                            with self.subTest(tag=element.tag, reference=reference):
                                self.check_reference(base, reference)
                    if element.tag == "style":
                        self.check_css(base, tinycss2.parse_stylesheet(element.text or ""))
                    if "style" in element.attrib:
                        self.check_css(base, tinycss2.parse_declaration_list(element.get("style")))

    def test_css_parses_and_references_resolve(self):
        for path in sorted(ROOT.rglob("*.css")):
            relative = path.relative_to(ROOT).as_posix()
            with self.subTest(path=relative):
                self.check_css(
                    ORIGIN + "/" + relative,
                    tinycss2.parse_stylesheet(path.read_text(encoding="utf-8")),
                )
