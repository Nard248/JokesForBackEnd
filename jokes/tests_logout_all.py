"""``POST /api/v1/auth/logout-all/`` — "Sign out of all devices" (COPY-013, D-12).

The Settings row promised "everywhere" but only cleared this browser. The
endpoint blacklists every refresh token of the user, so every browser and every
native install is signed out at its next refresh.

What these tests pin:

* Web logins, native logins and rotated tokens are all revoked; each refresh
  path (web cookie refresh, native refresh) then answers 401.
* A native token whose ``OutstandingToken.expires_at`` already lies in the past
  is still revoked: native tokens are outstanded with the 1-day web expiry and
  then extended to 30 days, so filtering on ``expires_at`` would leave a live
  token behind.
* Other users are untouched; anonymous callers get 401; a repeat call is a
  no-op (``revoked: 0``); an ``auth.logout_all`` audit row is written.
* The cookie path is CSRF-checked: a third-party page cannot sign a victim out
  of everything.
"""
from datetime import timedelta

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.utils import timezone
from freezegun import freeze_time
from rest_framework.test import APIClient, APITestCase
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)
from rest_framework_simplejwt.tokens import RefreshToken

from audit.models import AuditLog

User = get_user_model()

LOGOUT_ALL_URL = '/api/v1/auth/logout-all/'
WEB_LOGIN_URL = '/api/v1/auth/login/'
WEB_REFRESH_URL = '/api/v1/auth/token/refresh/'
NATIVE_LOGIN_URL = '/api/v1/auth/native/login/'
NATIVE_REFRESH_URL = '/api/v1/auth/native/refresh/'
CSRF_URL = '/api/v1/auth/csrf/'
ACCESS_COOKIE = 'jokes-access-token'
REFRESH_COOKIE = 'jokes-refresh-token'

PASSWORD = 'sup3rsecret!'


def _make_user(email):
    user = User.objects.create_user(username=email, email=email, password=PASSWORD)
    EmailAddress.objects.create(user=user, email=email, primary=True, verified=True)
    return user


def _native_login(email):
    resp = APIClient().post(
        NATIVE_LOGIN_URL, {'email': email, 'password': PASSWORD}, format='json',
    )
    assert resp.status_code == 200, resp.content
    return resp.json()


def _native_refresh(refresh):
    return APIClient().post(NATIVE_REFRESH_URL, {'refresh': refresh}, format='json')


def _bearer_client(access):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')
    return client


def _live_tokens(user):
    return OutstandingToken.objects.filter(user=user, blacklistedtoken__isnull=True).count()


class LogoutAllRevokesEverySessionTests(APITestCase):
    def setUp(self):
        self.user = _make_user('everywhere@example.com')

        # Browser: log in, then rotate once so the browser holds a rotated token.
        self.web = APIClient()
        login = self.web.post(
            WEB_LOGIN_URL, {'email': self.user.email, 'password': PASSWORD}, format='json',
        )
        self.assertEqual(login.status_code, 200, login.content)
        rotated = self.web.post(WEB_REFRESH_URL, {}, format='json')
        self.assertEqual(rotated.status_code, 200, rotated.content)

        # Two native installs.
        self.phone = _native_login(self.user.email)
        self.tablet = _native_login(self.user.email)

    def test_every_refresh_path_is_rejected_afterwards(self):
        resp = _bearer_client(self.phone['access']).post(LOGOUT_ALL_URL)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertGreaterEqual(resp.json()['revoked'], 3)
        self.assertEqual(_live_tokens(self.user), 0)

        web_refresh = self.web.post(WEB_REFRESH_URL, {}, format='json')
        self.assertEqual(web_refresh.status_code, 401, web_refresh.content)
        for device in (self.phone, self.tablet):
            native = _native_refresh(device['refresh'])
            self.assertEqual(native.status_code, 401, native.content)

    def test_other_users_sessions_are_untouched(self):
        other = _make_user('bystander@example.com')
        other_tokens = _native_login(other.email)

        resp = _bearer_client(self.phone['access']).post(LOGOUT_ALL_URL)
        self.assertEqual(resp.status_code, 200, resp.content)

        self.assertEqual(_live_tokens(other), 1)
        refreshed = _native_refresh(other_tokens['refresh'])
        self.assertEqual(refreshed.status_code, 200, refreshed.content)

    def test_second_call_is_idempotent(self):
        client = _bearer_client(self.phone['access'])
        first = client.post(LOGOUT_ALL_URL)
        self.assertEqual(first.status_code, 200, first.content)
        blacklisted = BlacklistedToken.objects.count()

        # The access token stays valid until it expires (<= 15 min), so the
        # same device can call again; nothing is left to revoke.
        second = client.post(LOGOUT_ALL_URL)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(second.json(), {'revoked': 0})
        self.assertEqual(BlacklistedToken.objects.count(), blacklisted)

    def test_writes_an_audit_row(self):
        resp = _bearer_client(self.phone['access']).post(LOGOUT_ALL_URL)
        revoked = resp.json()['revoked']

        row = AuditLog.objects.get(action='auth.logout_all', actor=self.user)
        self.assertEqual(row.outcome, 'success')
        self.assertEqual(row.target_type, 'user')
        self.assertEqual(row.target_id, str(self.user.pk))
        self.assertEqual(row.metadata, {'revoked': revoked})


class LogoutAllIgnoresStaleExpiresAtTests(APITestCase):
    def test_native_token_outstanded_more_than_a_day_ago_is_revoked(self):
        user = _make_user('longlived@example.com')
        start = timezone.now()
        with freeze_time(start) as frozen:
            old = _native_login(user.email)
            frozen.tick(timedelta(days=2))

            # The row claims the token expired a day ago, yet the JWT itself is
            # still valid for ~28 more days: exactly why there is no
            # expires_at filter.
            row = OutstandingToken.objects.get(jti=RefreshToken(old['refresh'])['jti'])
            self.assertLess(row.expires_at, timezone.now())

            fresh = _native_login(user.email)
            resp = _bearer_client(fresh['access']).post(LOGOUT_ALL_URL)
            self.assertEqual(resp.status_code, 200, resp.content)
            self.assertEqual(resp.json()['revoked'], 2)

            with self.assertRaises(TokenError):
                RefreshToken(old['refresh'])
            replay = _native_refresh(old['refresh'])
            self.assertEqual(replay.status_code, 401, replay.content)


class LogoutAllAuthTests(APITestCase):
    def setUp(self):
        self.user = _make_user('cookie@example.com')
        RefreshToken.for_user(self.user)  # one outstanding session to revoke

    def test_anonymous_is_401(self):
        resp = APIClient().post(LOGOUT_ALL_URL)
        self.assertEqual(resp.status_code, 401, resp.content)

    def test_cookie_call_without_csrf_token_is_rejected(self):
        client = APIClient(enforce_csrf_checks=True)
        client.cookies[ACCESS_COOKIE] = str(RefreshToken.for_user(self.user).access_token)

        resp = client.post(LOGOUT_ALL_URL)

        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertIn('CSRF', resp.content.decode())
        self.assertEqual(_live_tokens(self.user), 2, 'a rejected call must revoke nothing')
        self.assertFalse(AuditLog.objects.filter(action='auth.logout_all').exists())

    def test_cookie_call_with_csrf_token_revokes_and_clears_cookies(self):
        client = APIClient(enforce_csrf_checks=True)
        csrf = client.get(CSRF_URL).json()['csrfToken']
        client.cookies[ACCESS_COOKIE] = str(RefreshToken.for_user(self.user).access_token)

        resp = client.post(LOGOUT_ALL_URL, HTTP_X_CSRFTOKEN=csrf)

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json(), {'revoked': 2})
        self.assertEqual(_live_tokens(self.user), 0)
        for name in (ACCESS_COOKIE, REFRESH_COOKIE):
            self.assertIn(name, resp.cookies)
            self.assertEqual(resp.cookies[name].value, '')
            self.assertEqual(resp.cookies[name]['max-age'], 0)
