"""Derived AI-authorship label for served jokes (COPY-015, D-18).

A joke is AI-generated when it was imported as ``ai_screened`` or when its
``source`` is the "AI Generated" source. Eleven legacy English fixture jokes
carry that source with ``editorial_status = 'legacy'``, so labelling only
``ai_screened`` left them unlabelled.

``ai_source_ids()`` is cached per process so the list serializers add no query
per joke: ``source_id`` is a local column. Sources are reference data that only
change through admin or fixtures; a new "AI Generated" source is picked up on
the next process start (Cloud Run revision). Tests that create sources call
``ai_source_ids.cache_clear()``.
"""
from functools import lru_cache

AI_SOURCE_NAME = 'AI Generated'
AI_SCREENED_STATUS = 'ai_screened'


@lru_cache(maxsize=1)
def ai_source_ids():
    """Frozenset of ``Source`` ids whose name is "AI Generated" (case-insensitive)."""
    from jokes.models import Source  # lazy: keeps this module import-cheap

    return frozenset(
        Source.objects.filter(name__iexact=AI_SOURCE_NAME).values_list('id', flat=True)
    )


def is_ai_generated(joke):
    """True when the joke was written with AI (screened import or AI source)."""
    if getattr(joke, 'editorial_status', None) == AI_SCREENED_STATUS:
        return True
    source_id = getattr(joke, 'source_id', None)
    if source_id is None:
        return False
    # When the serving queryset already select_related('source') (the feed and
    # detail views do), read the loaded row: no query at all, not even the
    # one-off cache fill.
    fields_cache = getattr(getattr(joke, '_state', None), 'fields_cache', {})
    if 'source' in fields_cache and fields_cache['source'] is not None:
        return fields_cache['source'].name.strip().lower() == AI_SOURCE_NAME.lower()
    return source_id in ai_source_ids()
