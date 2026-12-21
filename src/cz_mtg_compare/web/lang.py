"""Language of what the backend addresses to a person: e-mails and the website
pages it sends the browser to. The site has a Czech version at the root and an
English one under ``/en/``; the caller names its language in ``?lang=``."""

from __future__ import annotations

from typing import Literal

Lang = Literal["cs", "en"]


def parse_lang(value: str | None) -> Lang:
    """Anything but ``en`` is Czech: a bad value must never fail a sign-up."""
    return "en" if value == "en" else "cs"


def site_prefix(lang: Lang) -> str:
    """Path prefix of the website version in ``lang``."""
    return "/en" if lang == "en" else ""
