"""Per-account login throttle (decision D-15, finding AUTH-5).

Every other login limit is keyed on the client IP: ``anon`` for the web login,
``native_login`` for the iOS login. That is the wrong key twice over. A
classroom or office behind one NAT shares a single IP, so the per-IP limits
have to be generous (the owner raises them after deploy), and a password
guesser spreading attempts over many IPs is never slowed down for any one
account. OWASP's authentication cheat sheet says to count attempts per
account, which is what :class:`LoginEmailThrottle` does.

The key is the normalised email from the request body, hashed so that no
address is written into a cache key (the cache is a Postgres table).

Accepted risk (D-15): anyone who knows an address can lock that account out of
password login for up to the throttle window. Password reset still works.
"""
import hashlib
import os
import unicodedata

from rest_framework.settings import api_settings
from rest_framework.throttling import SimpleRateThrottle

#: Used when neither the settings entry nor ``THROTTLE_LOGIN_EMAIL`` is set.
DEFAULT_LOGIN_EMAIL_RATE = '20/hour'


def normalise_login_email(value):
    """NFKC, trim, lower-case. Returns ``''`` for anything that is not a string."""
    if not isinstance(value, str):
        return ''
    return unicodedata.normalize('NFKC', value).strip().lower()


class LoginEmailThrottle(SimpleRateThrottle):
    """Limit login attempts per email address, whatever IP they come from.

    Counts every attempt that reaches the view (DRF throttles run before the
    credentials are checked), so a successful login also uses one slot.
    A request without an email is not throttled by this class; the per-IP
    throttles still apply to it.
    """

    scope = 'login_email'

    def get_rate(self):
        # Read at call time, not via the class-level THROTTLE_RATES snapshot,
        # so the settings entry (declared by the settings owner) and the env
        # fallback both take effect without this module depending on it.
        rates = api_settings.DEFAULT_THROTTLE_RATES or {}
        if self.scope in rates:
            return rates[self.scope]
        return os.environ.get('THROTTLE_LOGIN_EMAIL') or DEFAULT_LOGIN_EMAIL_RATE

    def get_cache_key(self, request, view):
        data = getattr(request, 'data', None)
        if not hasattr(data, 'get'):
            return None
        email = normalise_login_email(data.get('email'))
        if not email:
            return None
        digest = hashlib.sha256(email.encode('utf-8')).hexdigest()
        return self.cache_format % {'scope': self.scope, 'ident': digest}
