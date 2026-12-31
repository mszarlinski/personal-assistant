"""Path normalisation shared by the private rules and the company config."""

import unicodedata


class ConfigError(Exception):
    """A config file is malformed. The message names the offending entry or key."""


def normalise(path: str) -> str:
    """NFC, casefold, NFC: the form in which every path and pattern is compared."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())
