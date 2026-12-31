"""Path normalisation and strict YAML loading shared by the private rules and company config."""

import unicodedata

import yaml


class ConfigError(Exception):
    """A config file is malformed. The message names the offending entry or key."""


def normalise(path: str) -> str:
    """NFC, casefold, NFC: the form in which every path and pattern is compared."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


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
