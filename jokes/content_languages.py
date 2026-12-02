"""Which content languages readers are served (the English-only MVP switch, D-01).

One setting, ``CONTENT_LANGUAGES``, read at request time:

* ``en`` (the default, also used when the value is empty): English only.
* a comma-separated list such as ``en,hy``: exactly those languages.
* ``all`` or ``*``: every language (no restriction).

The switch hides content from *readers* only. It is composed into the existing
reader chokepoints (``visible_jokes``, ``filter_discovery``, the saved/favorite/
collection/recently-viewed lists, packs, the share page, the sitemap and public
creator profiles). It deliberately does not touch ``JokeManager``, owner-scoped
paths (studio, insights, library), admin, the importer or the GDPR export, so no
data is deleted or hidden from its author and re-enabling is one env change.

``settings.CONTENT_LANGUAGES`` wins when declared; otherwise the environment
variable of the same name is read, so this module does not depend on the
settings change landing first.
"""
import os

from django.conf import settings
from django.db.models import Q

DEFAULT_CONTENT_LANGUAGES = 'en'
UNRESTRICTED_VALUES = frozenset({'all', '*'})
PREFERRED_DEFAULT = 'en'


def parse_content_languages(raw):
    """``None`` for unrestricted, else the frozenset of enabled ISO codes."""
    tokens = [t.strip() for t in str(raw or '').lower().split(',')]
    tokens = [t for t in tokens if t]
    if any(t in UNRESTRICTED_VALUES for t in tokens):
        return None
    return frozenset(tokens or [DEFAULT_CONTENT_LANGUAGES])


def _raw_setting():
    configured = getattr(settings, 'CONTENT_LANGUAGES', None)
    if configured:
        return configured
    return os.environ.get('CONTENT_LANGUAGES', DEFAULT_CONTENT_LANGUAGES)


def enabled_languages():
    """Frozenset of language codes readers may be served, or ``None`` for all."""
    return parse_content_languages(_raw_setting())


def reader_language_q(prefix=''):
    """Q restricting jokes (addressed through ``prefix``) to enabled languages."""
    codes = enabled_languages()
    if codes is None:
        return Q()
    return Q(**{f'{prefix}language__code__in': sorted(codes)})


def is_language_enabled(code):
    codes = enabled_languages()
    if codes is None:
        return True
    return str(code or '').strip().lower() in codes


def international_enabled():
    """Country/culture discovery and language choice only make sense with 2+ languages."""
    codes = enabled_languages()
    return codes is None or len(codes) >= 2


def default_content_language():
    """The language a viewer falls back to when theirs is switched off."""
    codes = enabled_languages()
    if codes is None or PREFERRED_DEFAULT in codes:
        return PREFERRED_DEFAULT
    return sorted(codes)[0]


def without_switched_off_language_packs(packs):
    """Drop packs whose every entry is in a switched-off language.

    Such a pack would open with no jokes. Packs with no entries at all are left
    as they were; with no restriction the queryset is returned unchanged.
    """
    if enabled_languages() is None:
        return packs
    from jokes.models import JokePackEntry  # lazy: avoids an import cycle via moderation

    with_entries = JokePackEntry.objects.values('pack_id')
    with_served_entry = JokePackEntry.objects.filter(reader_language_q('joke__')).values('pack_id')
    return packs.exclude(Q(pk__in=with_entries) & ~Q(pk__in=with_served_entry))
