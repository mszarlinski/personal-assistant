import pytest

from kb.settings import load_settings

GOOD = {
    "KB_DATABASE_URL": "postgresql://x",
    "KB_OPENSEARCH_URL": "http://x",
    "KB_TOKEN_SECRET": "s" * 32,
}


def _env(monkeypatch, **overrides):
    for k in ("KB_INDEX_NAME", "KB_CONFIG_DIR", *GOOD):
        monkeypatch.delenv(k, raising=False)
    for k, v in {**GOOD, **overrides}.items():
        monkeypatch.setenv(k, v)


def test_defaults(monkeypatch):
    _env(monkeypatch)
    s = load_settings()
    assert s.index_name == "kb" and str(s.config_dir) == "config"
    assert s.database_url == "postgresql://x"


def test_overrides(monkeypatch):
    _env(monkeypatch, KB_INDEX_NAME="other", KB_CONFIG_DIR="/etc/kb")
    s = load_settings()
    assert s.index_name == "other" and str(s.config_dir) == "/etc/kb"


def test_short_secret_is_an_error(monkeypatch):
    _env(monkeypatch, KB_TOKEN_SECRET="s" * 31)
    with pytest.raises(ValueError, match="32"):
        load_settings()


@pytest.mark.parametrize("name", list(GOOD))
def test_missing_required_is_an_error(monkeypatch, name):
    _env(monkeypatch)
    monkeypatch.delenv(name)
    with pytest.raises(ValueError, match=name):
        load_settings()
