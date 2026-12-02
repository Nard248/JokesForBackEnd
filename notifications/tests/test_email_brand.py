"""Brand, footer and config regression tests (overnight DWP-05).

- Every new env-driven setting is declared in settings.py and .env.example.
"""
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase


class NewSettingsDeclaredTests(SimpleTestCase):
    def test_settings_are_declared_with_safe_defaults(self):
        self.assertTrue(hasattr(settings, 'CONTENT_LANGUAGES'))
        self.assertTrue(hasattr(settings, 'COMPANY_POSTAL_ADDRESS'))
        rates = settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']
        self.assertIn('login_email', rates)
        self.assertTrue(rates['login_email'])
        self.assertEqual(settings.SPECTACULAR_SETTINGS['TITLE'], 'JokesFor API')

    def test_env_example_lists_every_new_setting(self):
        env_example = (Path(settings.BASE_DIR) / '.env.example').read_text()
        for name in (
            'CONTENT_LANGUAGES=', 'THROTTLE_LOGIN_EMAIL=', 'THROTTLE_ANON=',
            'THROTTLE_NATIVE_LOGIN=', 'THROTTLE_NATIVE_REFRESH=',
            'COMPANY_POSTAL_ADDRESS=',
        ):
            self.assertIn(name, env_example)
