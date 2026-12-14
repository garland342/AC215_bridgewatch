from app.settings import Settings


def test_settings_read_the_prefixed_environment(monkeypatch):
    monkeypatch.setenv("APP_DEBUG", "true")
    assert Settings().debug is True
