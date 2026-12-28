"""`run_mode` and the setting it drives (secure cookies).

`start.py` has exported LAUNCHPAD_RUN_MODE into its children since before this
setting existed; these tests pin that the env var is actually consumed now, and
that the derived helper is read through its accessor rather than off the raw field.
"""

import pytest

from app.core.config import Settings, get_settings
from app.routers.auth import cookie_secure


@pytest.fixture
def clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class TestRunMode:
    def test_defaults_to_dev(self):
        assert Settings().run_mode == "dev"

    def test_reads_the_env_var_start_py_already_exports(
        self, monkeypatch, clear_settings_cache
    ):
        # start.py:_service_definitions puts this in the child environment.
        monkeypatch.setenv("LAUNCHPAD_RUN_MODE", "prod")
        assert get_settings().run_mode == "prod"

    def test_rejects_an_unknown_mode(self, monkeypatch, clear_settings_cache):
        monkeypatch.setenv("LAUNCHPAD_RUN_MODE", "staging")
        with pytest.raises(ValueError):
            Settings()


class TestCookieSecure:
    def test_off_in_dev(self):
        assert cookie_secure(Settings()) is False

    def test_on_in_prod_without_being_configured(self):
        assert cookie_secure(Settings(run_mode="prod")) is True

    def test_yaml_can_still_force_it_on_in_dev(self):
        assert cookie_secure(Settings(auth_cookie_secure=True)) is True
