"""``POST /api/v1/auth/logout-all/`` — sign the user out of every device.

The web "Sign out" (``/auth/logout/``) blacklists only the refresh token held by
the current browser. Every other browser and every native (iOS) install keeps
its own refresh token and stays signed in. This endpoint revokes all of them.

How it works
------------
Every refresh token simplejwt issues is recorded as an ``OutstandingToken``
row: web logins, native logins (``jokes.native_auth.issue_native_tokens``) and
every rotation (``TokenRefreshSerializer`` calls ``outstand()``). Blacklisting
all of the user's rows makes every refresh token they hold fail its blacklist
check, so each device is signed out at its next refresh.

**No ``expires_at`` filter.** Native refresh tokens are outstanded with the
global 1-day ``expires_at`` and only then extended to 30 days in the JWT itself,
so the column understates how long a native token really lives. Filtering on it
would silently leave a still-valid native token alive (decisions.md D-12).

**Access tokens are not revoked.** They are stateless and expire within 15
minutes (``SIMPLE_JWT['ACCESS_TOKEN_LIFETIME']``); a device that is open right
now stops at its next refresh. The caller's own JWT cookies are cleared in the
response so this browser is signed out immediately.

Authentication is the project default (``JWTCookieAuthentication``): a Bearer
header for native clients, or the JWT cookie for the SPA — which is CSRF-checked,
so a third-party page cannot sign a victim out of everything.
"""
from dj_rest_auth.jwt_auth import unset_jwt_cookies
from django.db import transaction
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)

from audit.services import record_audit


def revoke_all_refresh_tokens(user) -> int:
    """Blacklist every not-yet-blacklisted refresh token of ``user``.

    Returns how many tokens were newly revoked. Idempotent: a second call
    returns 0. Expired rows are included on purpose (see the module docstring).
    """
    with transaction.atomic():
        pending = list(
            OutstandingToken.objects
            .filter(user=user, blacklistedtoken__isnull=True)
            .values_list('pk', flat=True)
        )
        BlacklistedToken.objects.bulk_create(
            [BlacklistedToken(token_id=pk) for pk in pending],
            ignore_conflicts=True,
        )
    return len(pending)


class LogoutAllView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=None,
        responses={
            200: inline_serializer(
                name='LogoutAllResponse',
                fields={'revoked': serializers.IntegerField()},
            ),
        },
        summary='Sign out of all devices',
        description=(
            'Revokes every refresh token of the authenticated user (all browsers '
            'and native apps) and clears this browser\'s JWT cookies. Other '
            'devices stop at their next refresh, within the 15-minute access '
            'token lifetime. Idempotent: a repeat call returns revoked=0.'
        ),
    )
    def post(self, request):
        user = request.user
        revoked = revoke_all_refresh_tokens(user)
        record_audit(
            request,
            'auth.logout_all',
            actor=user,
            target_type='user',
            target_id=str(user.pk),
            metadata={'revoked': revoked},
        )
        response = Response({'revoked': revoked})
        unset_jwt_cookies(response)
        return response
