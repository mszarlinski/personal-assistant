"""Path normalisation and strict YAML loading shared by the private rules and company config."""

import posixpath
import unicodedata

import yaml


class ConfigError(Exception):
    """A config file is malformed. The message names the offending entry or key."""


def normalise(path: str) -> str:
    """NFC, casefold, NFC: the form in which every path and pattern is compared."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


def is_under(path: str, folder: str) -> bool:
    """True at or beneath the folder. A plain comparison: normalise both first where it matters."""
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def has_control(text: str) -> bool:
    """True if the text holds a control, surrogate or line/paragraph separator character."""
    return any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in text)


_DATA_VOLUME = "/System/Volumes/Data"


def canon(path: str, strip_data_volume: bool = True) -> str:
    """Collapse repeated slashes and '.' segments; optionally treat the macOS data volume
    (any letter case) as the root."""
    path = posixpath.normpath("/" + path.lstrip("/"))
    head = path[: len(_DATA_VOLUME)].casefold()
    if strip_data_volume and head == _DATA_VOLUME.casefold():
        rest = path[len(_DATA_VOLUME) :]
        if not rest or rest.startswith("/"):
            path = rest or "/"
    return path


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses a mapping with the same key twice, at any level."""

    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            try:
                duplicate = key in seen
                seen.add(key)
            except TypeError:
                continue  # unhashable: the parent class reports it
            if duplicate:
                raise ConfigError(f"duplicate key {key!r} (line {key_node.start_mark.line + 1})")
        return super().construct_mapping(node, deep)


def load_yaml(text: str) -> object:
    """Parse one YAML document. Every YAML or value error becomes a ConfigError."""
    try:
        return yaml.load(text, Loader=_StrictLoader)
    except ConfigError:
        raise
    except Exception as e:
        raise ConfigError(f"not valid YAML: {e}") from e
