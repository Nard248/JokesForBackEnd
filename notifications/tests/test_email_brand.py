"""Brand, footer and config regression tests (overnight DWP-05).

- Every new env-driven setting is declared in settings.py and .env.example.
- Every email says "JokesFor" (never the two-word spelling) and never renders a
  placeholder ('[COMPANY POSTAL ADDRESS]') or a leaked template comment.
- The postal-address footer line renders only when COMPANY_POSTAL_ADDRESS is set.
- The password-reset email is branded '[JokesFor]' with no example.com.
- The moderation_notice (takedown) email is registered and renders cleanly.
"""
import datetime
from pathlib import Path

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sites.models import Site
from django.core import mail
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APITestCase

from notifications.templates_registry import render_template

# The retired two-word spelling, split so a repo grep for it stays clean.
OLD_BRAND = 'Jokes' + ' For'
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
    'moderation_notice': {
        'excerpt': "My boss told me to have a good day, so I went home. It's fine.",
        'reason': 'Harassment',
        'appeal_deadline': datetime.date(2026, 12, 17),
        'appeal_url': 'https://jokesforfront.web.app/notifications',
        'support_email': 'support@jokesfor.net',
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
            self.assertNotIn(OLD_BRAND, part, name)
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
            self.assertNotIn(OLD_BRAND, body)


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    FRONTEND_URL='https://jokesforfront.web.app',
)
class PasswordResetEmailBrandTests(APITestCase):
    def setUp(self):
        # The default Site row a fresh database gets: the reset email used to
        # read "[example.com] Password Reset Email" from it.
        Site.objects.update_or_create(
            id=1, defaults={'domain': 'example.com', 'name': 'example.com'},
        )
        user = get_user_model().objects.create_user(
            username='brand-reset', email='brand-reset@example.org', password='pw',
        )
        EmailAddress.objects.create(
            user=user, email=user.email, primary=True, verified=True,
        )

    def test_reset_email_is_branded_with_no_site_name_or_username(self):
        resp = self.client.post(
            '/api/v1/auth/password/reset/',
            {'email': 'brand-reset@example.org'}, format='json',
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.subject, '[JokesFor] Password Reset Email')
        self.assertNotIn('example.com', msg.body)
        self.assertNotIn('brand-reset', msg.body)
        self.assertNotIn('username', msg.body)
        self.assertIn('Hi from JokesFor!', msg.body)
        self.assertIn('The JokesFor team', msg.body)
        self.assertIn('https://jokesforfront.web.app/reset-password?uid=', msg.body)


class ModerationNoticeTemplateTests(SimpleTestCase):
    def test_registry_has_moderation_notice(self):
        from notifications.templates_registry import TEMPLATES

        self.assertIn('moderation_notice', TEMPLATES)
        self.assertEqual(
            TEMPLATES['moderation_notice']['subject'], 'We removed one of your jokes',
        )

    @override_settings(COMPANY_POSTAL_ADDRESS='')
    def test_renders_statement_of_reasons_and_appeal_route(self):
        ctx = SAMPLE_CONTEXTS['moderation_notice']
        subject, html, text = render_template('moderation_notice', ctx)
        self.assertEqual(subject, 'We removed one of your jokes')
        for body in (html, text):
            for leak in ('[', '{{', '{%', '{#', OLD_BRAND):
                self.assertNotIn(leak, body)
            self.assertIn('Statement of reasons', body)
            self.assertIn('Harassment', body)
            self.assertIn('17 December 2026', body)
            self.assertIn('14 days', body)
            self.assertIn('https://jokesforfront.web.app/notifications', body)
            self.assertIn('support@jokesfor.net', body)
        # The plain-text part is not HTML-escaped; the HTML part is.
        self.assertIn("It's fine.", text)
        self.assertIn('It&#x27;s fine.', html)

    def test_string_deadline_and_missing_support_email_still_render(self):
        ctx = dict(SAMPLE_CONTEXTS['moderation_notice'])
        ctx['appeal_deadline'] = '2026-12-17T00:00:00+00:00'
        ctx.pop('support_email')
        _subject, html, text = render_template('moderation_notice', ctx)
        for body in (html, text):
            self.assertIn('2026-12-17', body)
            self.assertIn('support@jokesfor.net', body)
