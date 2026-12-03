"""Per-account login throttle on the web and native login endpoints (AUTH-5, D-15).

The per-IP limits cannot protect one account from a guesser who rotates IPs,
and they must stay generous for a classroom behind one NAT. ``LoginEmailThrottle``
counts attempts per normalised email instead. These tests pin:

- the email is normalised (NFKC, trimmed, lower-cased) before it is counted,
  so ``'Sam@Showcase.invalid '`` and ``'sam@showcase.invalid'`` share a bucket;
- the limit applies to both ``/auth/login/`` and ``/auth/native/login/``;
- a different email from the same IP is not affected;
- a request with no email is left to the per-IP throttles;
- the default is 20/hour, overridable by ``THROTTLE_LOGIN_EMAIL`` and by a
  ``login_email`` entry in ``DEFAULT_THROTTLE_RATES``;
- no email address is written into the cache key.
"""
import copy
import os
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, APITestCase

from JokesForProject.throttles import (
    DEFAULT_LOGIN_EMAIL_RATE,
    LoginEmailThrottle,
    normalise_login_email,
)

User = get_user_model()

WEB_LOGIN_URL = '/api/v1/auth/login/'
NATIVE_LOGIN_URL = '/api/v1/auth/native/login/'

PASSWORD = 'sup3rsecret!'
WRONG = 'not-the-password'


def _rest_framework_with(login_email_rate):
    """REST_FRAMEWORK with ``login_email`` set to the given rate (or removed if None)."""
    conf = copy.deepcopy(settings.REST_FRAMEWORK)
    rates = conf['DEFAULT_THROTTLE_RATES']
    rates.pop('login_email', None)
    if login_email_rate is not None:
        rates['login_email'] = login_email_rate
    return conf


class _ThrottleCase(APITestCase):
    url = WEB_LOGIN_URL

    def setUp(self):
        cache.clear()  # throttle history lives in the cache; isolate every test
        self.user = User.objects.create_user(
            username='sam@showcase.invalid', email='sam@showcase.invalid', password=PASSWORD,
        )

    def tearDown(self):
        cache.clear()

    def login(self, email, password=WRONG):
        payload = {'password': password}
        if email is not None:
            payload['email'] = email
        return self.client.post(self.url, payload, format='json')

    def assertNotThrottled(self, resp):
        self.assertNotEqual(resp.status_code, 429, resp.content)


@override_settings(REST_FRAMEWORK=_rest_framework_with('3/hour'))
class WebLoginEmailThrottleTests(_ThrottleCase):
    url = WEB_LOGIN_URL

    def test_fourth_attempt_for_the_same_normalised_email_is_429(self):
        for i in range(3):
            resp = self.login('Sam@Showcase.invalid ')
            self.assertIn(resp.status_code, (400, 401), f'attempt {i + 1}: {resp.content}')
        resp = self.login('sam@showcase.invalid')
        self.assertEqual(resp.status_code, 429, resp.content)
        self.assertTrue(resp.has_header('Retry-After'))
        self.assertGreater(int(resp['Retry-After']), 0)

    def test_a_different_email_from_the_same_ip_is_not_throttled(self):
        for _ in range(3):
            self.login('sam@showcase.invalid')
        self.assertEqual(self.login('sam@showcase.invalid').status_code, 429)
        self.assertNotThrottled(self.login('someone-else@showcase.invalid'))

    def test_a_missing_email_is_not_throttled_by_this_class(self):
        for _ in range(5):
            self.assertNotThrottled(self.login(None))

    def test_correct_password_still_signs_in_under_the_limit(self):
        resp = self.login('sam@showcase.invalid', PASSWORD)
        self.assertEqual(resp.status_code, 200, resp.content)


@override_settings(REST_FRAMEWORK=_rest_framework_with('3/hour'))
class NativeLoginEmailThrottleTests(_ThrottleCase):
    url = NATIVE_LOGIN_URL

    def test_fourth_attempt_for_the_same_normalised_email_is_429(self):
        for i in range(3):
            resp = self.login('Sam@Showcase.invalid ')
            self.assertIn(resp.status_code, (400, 401), f'attempt {i + 1}: {resp.content}')
        resp = self.login('sam@showcase.invalid')
        self.assertEqual(resp.status_code, 429, resp.content)
        self.assertTrue(resp.has_header('Retry-After'))

    def test_a_different_email_from_the_same_ip_is_not_throttled(self):
        for _ in range(3):
            self.login('sam@showcase.invalid')
        self.assertEqual(self.login('sam@showcase.invalid').status_code, 429)
        self.assertNotThrottled(self.login('someone-else@showcase.invalid'))

    def test_a_missing_email_is_not_throttled_by_this_class(self):
        for _ in range(4):
            self.assertNotThrottled(self.login(None))

    def test_correct_password_still_signs_in_under_the_limit(self):
        resp = self.login('sam@showcase.invalid', PASSWORD)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIn('refresh', resp.json())

    def test_web_and_native_attempts_share_one_bucket_per_email(self):
        self.client.post(WEB_LOGIN_URL, {'email': 'sam@showcase.invalid', 'password': WRONG}, format='json')
        self.client.post(WEB_LOGIN_URL, {'email': 'sam@showcase.invalid', 'password': WRONG}, format='json')
        self.login('sam@showcase.invalid')
        self.assertEqual(self.login('sam@showcase.invalid').status_code, 429)


@override_settings(REST_FRAMEWORK=_rest_framework_with(None))
class DefaultRateTests(_ThrottleCase):
    """No settings entry and no env var: 20/hour."""

    url = WEB_LOGIN_URL

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('THROTTLE_LOGIN_EMAIL', None)

    def test_default_rate_is_twenty_per_hour(self):
        self.assertEqual(DEFAULT_LOGIN_EMAIL_RATE, '20/hour')
        self.assertEqual(LoginEmailThrottle().get_rate(), '20/hour')

    def test_twentieth_attempt_allowed_twenty_first_is_429(self):
        for i in range(20):
            resp = self.login('sam@showcase.invalid')
            self.assertNotThrottled(resp)
            self.assertIn(resp.status_code, (400, 401), f'attempt {i + 1}: {resp.content}')
        resp = self.login('sam@showcase.invalid')
        self.assertEqual(resp.status_code, 429, resp.content)
        self.assertTrue(resp.has_header('Retry-After'))

    def test_env_var_overrides_the_default(self):
        os.environ['THROTTLE_LOGIN_EMAIL'] = '2/hour'
        self.assertEqual(LoginEmailThrottle().get_rate(), '2/hour')
        self.login('sam@showcase.invalid')
        self.login('sam@showcase.invalid')
        self.assertEqual(self.login('sam@showcase.invalid').status_code, 429)


class SettingsEntryWinsTests(SimpleTestCase):
    def test_settings_entry_takes_precedence_over_env(self):
        with mock.patch.dict(os.environ, {'THROTTLE_LOGIN_EMAIL': '2/hour'}):
            with override_settings(REST_FRAMEWORK=_rest_framework_with('7/minute')):
                self.assertEqual(LoginEmailThrottle().get_rate(), '7/minute')


class CacheKeyTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()

    def _key(self, data):
        from rest_framework.parsers import JSONParser
        from rest_framework.request import Request

        request = Request(self.factory.post('/x', data, format='json'), parsers=[JSONParser()])
        return LoginEmailThrottle().get_cache_key(request, view=None)

    def test_key_is_hashed_and_carries_no_email(self):
        key = self._key({'email': 'Sam@Showcase.invalid', 'password': 'x'})
        self.assertTrue(key.startswith('throttle_login_email_'))
        self.assertNotIn('sam', key.lower())
        self.assertNotIn('showcase', key.lower())
        self.assertEqual(len(key), len('throttle_login_email_') + 64)

    def test_normalised_variants_share_a_key(self):
        variants = [
            'sam@showcase.invalid',
            '  SAM@Showcase.Invalid\t',
            # Fullwidth letters NFKC-fold to ASCII.
            'ｓａｍ@showcase.invalid',
        ]
        keys = {self._key({'email': v}) for v in variants}
        self.assertEqual(len(keys), 1)

    def test_blank_non_string_or_non_object_bodies_are_not_keyed(self):
        self.assertIsNone(self._key({'password': 'x'}))
        self.assertIsNone(self._key({'email': '   '}))
        self.assertIsNone(self._key({'email': ['a@b.c']}))
        self.assertIsNone(self._key({'email': None}))
        self.assertIsNone(self._key(['a@b.c']))

    def test_normalise_helper(self):
        self.assertEqual(normalise_login_email(' A@B.C '), 'a@b.c')
        self.assertEqual(normalise_login_email(42), '')
