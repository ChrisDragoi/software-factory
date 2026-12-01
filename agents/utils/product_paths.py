"""Shared product path boundaries for coding proposals and review diffs."""

import re
from pathlib import PurePosixPath


WEBSITE = "website"
FEATURES = "tests/website/features"
PRODUCT_ROOTS = (WEBSITE, FEATURES)
_FILENAME = re.compile(r"[A-Za-z0-9_.@+ -]+")
_WINDOWS_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", re.IGNORECASE)


def safe_component(name: str) -> bool:
    lower = name.lower()
    return bool(_FILENAME.fullmatch(name)) and not (
        name.endswith((".", " "))
        or _WINDOWS_DEVICE.fullmatch(name.split(".")[0].rstrip())
        or (lower.startswith(".git") and lower != ".gitkeep")
        or lower in {"agents.md", "auth.json", ".codex"}
        or lower.startswith(".env")
    )


def product_root(path: str) -> str | None:
    return next((root for root in PRODUCT_ROOTS if path.startswith(root + "/")), None)


def is_feature_test(path: str) -> bool:
    file = PurePosixPath(path)
    return (
        product_root(path) == FEATURES
        and file.name.startswith("test_")
        and file.suffix == ".py"
        and file.stem.isidentifier()
    )
