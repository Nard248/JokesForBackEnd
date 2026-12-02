"""Brand, footer and config regression tests (overnight DWP-05).

- Every new env-driven setting is declared in settings.py and .env.example.
- Every email says "JokesFor" (never "Jokes For") and never renders a
  placeholder ('[COMPANY POSTAL ADDRESS]') or a leaked template comment.
- The postal-address footer line renders only when COMPANY_POSTAL_ADDRESS is set.
"""
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase, override_settings

from notifications.templates_registry import render_template

POSTAL = '1 Example St, Yerevan'
SAMPLE_CONTEXTS = {
    'verification_code': {'code': '123456', 'ttl_minutes': 10},
    'daily_digest': {
        'setup': 'Why did the chicken cross the road?',
        'reveal_url': 'https://jokesforfront.web.app/jokes/1',
        'unsubscribe_url': 'https://api.example.test/u?t=x',
    },
    'creator_milestone': {
        'new_reaction_count': 5,
        'profile_url': 'https://jokesforfront.web.app/creators/1',
        'unsubscribe_url': 'https://api.example.test/u?t=x',
    },
}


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


class EmailBrandTests(SimpleTestCase):
    def _assert_clean(self, name, *parts):
        for part in parts:
            self.assertNotIn('Jokes For', part, name)
            self.assertNotIn('[', part, name)
            self.assertNotIn('{{', part, name)
            self.assertNotIn('{#', part, name)
            self.assertNotIn('#}', part, name)
            self.assertNotIn('{%', part, name)

    @override_settings(COMPANY_POSTAL_ADDRESS='')
    def test_verification_code_says_jokesfor_with_no_placeholder(self):
        subject, html, text = render_template(
            'verification_code', SAMPLE_CONTEXTS['verification_code'],
        )
        self.assertEqual(subject, 'Your JokesFor verification code')
        self.assertIn('JokesFor', html)
        self.assertIn('JokesFor', text)
        self._assert_clean('verification_code', subject, html, text)

    @override_settings(COMPANY_POSTAL_ADDRESS='')
    def test_every_email_is_branded_and_has_no_footer_line_when_unset(self):
        for name, ctx in SAMPLE_CONTEXTS.items():
            subject, html, text = render_template(name, ctx)
            self._assert_clean(name, subject, html, text)
            self.assertNotIn('JokesFor &middot;', html, name)
            self.assertNotIn('JokesFor - ', text, name)
            self.assertNotIn('POSTAL', html + text, name)

    @override_settings(COMPANY_POSTAL_ADDRESS=POSTAL)
    def test_footer_shows_the_postal_address_when_set(self):
        for name, ctx in SAMPLE_CONTEXTS.items():
            _subject, html, text = render_template(name, ctx)
            self.assertIn(f'JokesFor &middot; {POSTAL}', html, name)
        for name in ('daily_digest', 'creator_milestone'):
            _subject, _html, text = render_template(name, SAMPLE_CONTEXTS[name])
            self.assertIn(f'JokesFor - {POSTAL}', text, name)

    @override_settings(COMPANY_POSTAL_ADDRESS='<b>x</b> & Co')
    def test_postal_address_is_escaped_in_html(self):
        _subject, html, _text = render_template(
            'verification_code', SAMPLE_CONTEXTS['verification_code'],
        )
        self.assertIn('&lt;b&gt;x&lt;/b&gt; &amp; Co', html)

    def test_age_gate_message_on_the_google_path_uses_the_brand(self):
        from JokesForProject.adapters import UNDER_MIN_AGE_MESSAGE

        self.assertEqual(
            UNDER_MIN_AGE_MESSAGE,
            'You must be at least 13 years old to use JokesFor.',
        )

    def test_unsubscribe_pages_say_jokesfor(self):
        from notifications.views import _confirm_page, _html_page

        page = _html_page('Done', 'You are unsubscribed.')
        confirm = _confirm_page('the daily digest', 'tok', '/api/v1/email/unsubscribe/')
        for body in (page, confirm):
            self.assertIn('JokesFor', body)
            self.assertNotIn('Jokes For', body)
