"""
API views for the Jokes API.

Provides viewsets for all models:
- JokeViewSet: Search, list, retrieve, and random joke endpoints
- Lookup viewsets: Format, AgeRating, Tone, ContextTag, Language, CultureTag
- GoogleLogin: Google OAuth2 authentication endpoint
- joke_share_page: Public share page with OG meta tags
"""
import io
import json
import zipfile
import zlib
from datetime import timedelta

from allauth.socialaccount.providers.google.views import GoogleOAuth2Adapter
from allauth.socialaccount.providers.oauth2.client import OAuth2Client
from dj_rest_auth.app_settings import api_settings as rest_auth_settings
from dj_rest_auth.jwt_auth import set_jwt_cookies
from dj_rest_auth.registration.views import RegisterView, SocialLoginView
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Count, Max, Min, Q, Sum
from django.db.models.functions import ExtractHour
from django.http import HttpResponse
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.dateparse import parse_time
from django.utils.safestring import mark_safe
from django.utils.text import Truncator
from django.views.decorators.http import require_GET
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import generics, mixins, status, viewsets
from rest_framework.decorators import (
    action,
    api_view,
    authentication_classes,
    permission_classes,
)
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from JokesForProject.auth_views import CREDENTIAL_ENDPOINT_AUTHENTICATION
from notifications.models import EmailMessageLog, EmailVerification

from .achievements import evaluate_for as evaluate_achievements_for
from .content_languages import (
    enabled_languages,
    international_enabled,
    is_language_enabled,
    reader_language_q,
    without_switched_off_language_packs,
)
from .discovery import (
    ALL_LANGUAGES,
    DISCOVERY_PARAMETERS,
    default_language_code,
    discovery_pool,
    discovery_selectors,
    filter_discovery,
    locale_catalog,
    servable_jokes,
)
from .identity import (
    has_visible_text,
    is_reserved_handle,
    is_valid_handle,
    normalize_handle,
    public_display_name,
    public_handle,
)
from .managers import HUMAN_EDITORIAL_STATUSES, human_first_rank, live_joke_q, prefer_human
from .media_processing import (
    MediaBusyError,
    MediaValidationError,
    process_audio,
    process_image,
    process_video,
)
from .media_screening import get_matcher, screen_image
from .models import (
    Achievement,
    AgeRating,
    Appeal,
    Collection,
    ContentReport,
    ContextTag,
    Country,
    CultureTag,
    DailyJoke,
    Favorite,
    Format,
    Joke,
    JokeImpression,
    JokePack,
    JokePackProgress,
    JokeRating,
    JokeReaction,
    JokeSubmission,
    JokeView,
    Language,
    MediaAsset,
    MysteryBoxRoll,
    SavedJoke,
    ShareEvent,
    Streak,
    StreakDay,
    Tone,
    UserAchievement,
    UserBlock,
    UserPreference,
    UserProfile,
    UserVibe,
    Vibe,
)
from .moderation import hidden_user_ids, visible_jokes
from .pagination import ClientSizedPagination
from .paywall import paywall_state
from .recommendations import get_personalized_joke, get_recently_shown_joke_ids
from .search import normalize_search_query
from .serializers import (
    AgeRatingSerializer,
    AppealCreateSerializer,
    AppealSerializer,
    CollectionCreateSerializer,
    CollectionSerializer,
    ContentReportSerializer,
    ContextTagSerializer,
    CountrySerializer,
    CultureTagSerializer,
    DailyJokeSerializer,
    DiscoveryLocalesResponseSerializer,
    FavoriteCreateSerializer,
    FavoriteSerializer,
    FormatSerializer,
    JokePackDetailSerializer,
    JokePackListSerializer,
    JokePackProgressUpdateSerializer,
    JokeRatingSerializer,
    JokeSerializer,
    JokeSubmissionCreateSerializer,
    JokeSubmissionListSerializer,
    JokeViewSerializer,
    LanguageSerializer,
    MediaAssetSerializer,
    MysteryBoxRollResponseSerializer,
    MysteryBoxStatusSerializer,
    SavedJokeCreateSerializer,
    SavedJokeSerializer,
    StreakSerializer,
    ToneSerializer,
    UserPreferenceSerializer,
    UserPreferenceUpdateSerializer,
    UserVibeSerializer,
    UserVibesUpdateSerializer,
    VibeSerializer,
)
from .serving import allowed_tiers
from .submission_rules import FORMAT_RULES, validate_per_format


class JokeViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Joke viewset with search, filtering, and random joke endpoints.

    list:
    Return a paginated list of jokes with optional search and filtering.

    retrieve:
    Return a single joke with full details and nested relations.

    random:
    Return a random joke (useful for "Joke of the Day" features).
    """

    serializer_class = JokeSerializer
    pagination_class = ClientSizedPagination  # default 10; ?page_size= up to 100

    def get_queryset(self):
        """Optimized queryset with eager loading for nested serializer."""
        qs = Joke.objects.filter(
            content_tier__in=allowed_tiers(self.request)
        ).select_related(
            'format', 'age_rating', 'language', 'source', 'origin_country', 'creator', 'creator__profile'
        ).prefetch_related('tones', 'context_tags', 'culture_tags', 'countries', 'media__asset')
        # Moderation: hide removed jokes (global) + blocked users' jokes (per-viewer).
        return visible_jokes(qs, self.request)

    def get_serializer_context(self):
        """Preserve the legacy serializer contract with unlimited reader access."""
        ctx = super().get_serializer_context()
        ctx['paywall_state'] = paywall_state(self.request)
        return ctx

    def retrieve(self, request, *args, **kwargs):
        """Return free content and keep the debounced operational reading history."""
        response = super().retrieve(request, *args, **kwargs)
        if request.user.is_authenticated and response.status_code == 200:
            # Defensive for any future unavailable-content serializer: only
            # record activity for a response that actually delivered content.
            if response.data.get('is_locked'):
                return response
            from datetime import timedelta

            from django.utils import timezone
            joke_id = response.data.get('id')
            if joke_id:
                source = request.query_params.get('source', JokeView.SOURCE_OTHER)
                if source not in dict(JokeView.SOURCE_CHOICES):
                    source = JokeView.SOURCE_OTHER
                # Debounce: skip if same user+joke logged within 60s
                cutoff = timezone.now() - timedelta(seconds=60)
                recent = JokeView.objects.filter(
                    user=request.user, joke_id=joke_id, viewed_at__gte=cutoff
                ).exists()
                if not recent:
                    JokeView.objects.create(
                        user=request.user, joke_id=joke_id, source=source
                    )
        return response

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name='q',
                type=str,
                description=(
                    'Search joke text, setup, punchline, dialogue, categories, themes, '
                    'and public metadata. Supports quoted phrases, OR, and -exclusions. '
                    'Maximum 200 characters and 32 terms; relevance is the default order.'
                ),
                required=False,
            ),
            OpenApiParameter(
                name='joke_format',
                type=str,
                description='Filter by format slug (e.g., one-liner, setup-punchline). Note: named joke_format to avoid conflict with DRF content negotiation.',
                required=False,
            ),
            OpenApiParameter(
                name='age_rating',
                type=str,
                description='Filter by age rating slug (e.g., kid-safe, family-friendly)',
                required=False,
            ),
            OpenApiParameter(
                name='tones',
                type=str,
                description='Filter by tone slugs, comma-separated (e.g., clean,dad-jokes)',
                required=False,
            ),
            OpenApiParameter(
                name='context_tags',
                type=str,
                description='Filter by context tag slugs, comma-separated (e.g., wedding,icebreaker)',
                required=False,
            ),
            OpenApiParameter(
                name='categories', type=str,
                description='Category slugs, comma-separated. Preferred alias for tones; takes precedence when present.',
                required=False,
            ),
            OpenApiParameter(
                name='themes', type=str,
                description='Theme slugs, comma-separated. Preferred alias for context_tags; takes precedence when present.',
                required=False,
            ),
            OpenApiParameter(
                name='culture_tags',
                type=str,
                description='Filter by culture tag slugs, comma-separated (e.g., american,universal)',
                required=False,
            ),
            OpenApiParameter(
                name='language',
                type=str,
                description=(
                    "Language code (e.g., en). Omitted: browsing uses the viewer's preferred "
                    "language (English by default) and a q search spans every language; "
                    "'all' selects every language."
                ),
                required=False,
            ),
            OpenApiParameter(
                name='country', type=str,
                description='ISO alpha-2 country setting, independent of language.',
                required=False,
            ),
            OpenApiParameter(
                name='vibe',
                type=str,
                description="Filter to jokes matching a curated vibe's recipe (e.g., 'office', 'puns'). Resolves the vibe's M2M filter recipe to themes/categories/formats.",
                required=False,
            ),
            OpenApiParameter(
                name='ordering',
                type=str,
                description='Sort order: -created_at (newest), popularity (by likes/saves), relevance (default when q is present)',
                required=False,
            ),
        ],
        description='List jokes with optional full-text search and filtering.',
    )
    def list(self, request, *args, **kwargs):
        """
        List jokes with optional full-text search and filtering.

        Query Parameters:
        - q: Full-text search query
        - joke_format: Filter by format slug (named to avoid DRF format param conflict)
        - age_rating: Filter by age rating slug
        - tones: Filter by tone slugs (comma-separated)
        - context_tags: Filter by context tag slugs (comma-separated)
        - culture_tags: Filter by culture tag slugs (comma-separated)
        - language: Filter by language code

        Examples:
        - /api/v1/jokes/?q=chicken
        - /api/v1/jokes/?joke_format=one-liner
        - /api/v1/jokes/?tones=clean,dad-jokes
        - /api/v1/jokes/?q=why&age_rating=kid-safe
        """
        # Extract query parameters
        query_text = normalize_search_query(request.query_params.get('q', ''))
        format_slug = request.query_params.get('joke_format', '').strip()  # named joke_format to avoid DRF conflict
        age_rating_slug = request.query_params.get('age_rating', '').strip()
        tones_param = request.query_params.get(
            'categories', request.query_params.get('tones', ''),
        ).strip()
        context_tags_param = request.query_params.get(
            'themes', request.query_params.get('context_tags', ''),
        ).strip()
        culture_tags_param = request.query_params.get('culture_tags', '').strip()
        language_code = request.query_params.get('language', '').strip()
        ordering = request.query_params.get('ordering', '').strip()
        # CONTENT_LANGUAGES: a switched-off language reads as omitted (the
        # reader gets the default language, not an empty page), and country /
        # culture selectors mean nothing with fewer than two languages.
        language_omitted = 'language' not in request.query_params or (
            bool(language_code)
            and language_code.lower() != ALL_LANGUAGES
            and not is_language_enabled(language_code)
        )
        international = international_enabled()
        if not international:
            culture_tags_param = ''

        # Build filters dict
        filters = {}
        if format_slug:
            filters['format'] = format_slug
        if age_rating_slug:
            filters['age_rating'] = age_rating_slug
        if tones_param:
            filters['tones'] = [t.strip() for t in tones_param.split(',') if t.strip()]
        if context_tags_param:
            filters['context_tags'] = [t.strip() for t in context_tags_param.split(',') if t.strip()]
        if culture_tags_param:
            filters['culture_tags'] = [t.strip() for t in culture_tags_param.split(',') if t.strip()]
        if language_omitted:
            # A browse with no language selector is served in the viewer's
            # default language; a text search spans every (enabled) language.
            if not query_text:
                filters['language'] = default_language_code(request)
        elif language_code and language_code.lower() != ALL_LANGUAGES:
            filters['language'] = language_code.lower()
        country_code = request.query_params.get('country', '').strip().upper()
        if country_code and international:
            filters['country'] = country_code

        # Use JokeManager.search() for combined search and filtering
        queryset = Joke.objects.search(
            query_text=query_text if query_text else None,
            filters=filters if filters else None,
            ordering=ordering if ordering else None,
            allowed_tiers=allowed_tiers(request),
        ).filter(reader_language_q())

        # Vibe filter (P2): resolves to the vibe's M2M filter recipe.
        # Applied AFTER search() so it composes with all other filters.
        vibe_slug = request.query_params.get('vibe', '').strip()
        if vibe_slug:
            try:
                vibe = Vibe.objects.get(slug=vibe_slug, is_active=True)
            except Vibe.DoesNotExist:
                return Response(
                    {'detail': f"Unknown vibe '{vibe_slug}'."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            queryset = vibe.filter_jokes(queryset)

        # Moderation: hide jokes by users blocked-by/blocking the viewer (removed
        # jokes are already excluded by the default manager).
        hidden = hidden_user_ids(request.user)
        if hidden:
            queryset = queryset.exclude(creator_id__in=hidden)

        # N+1 guard: this queryset came from Joke.objects.search() (JokeManager),
        # NOT self.get_queryset() -- so it never got that method's eager loading.
        # Without this, JokeSerializer's nested fields (format/age_rating/
        # language/source FKs; tones/context_tags/culture_tags/media__asset
        # M2M) each re-hit the DB once per joke on the page.
        queryset = queryset.select_related(
            'format', 'age_rating', 'language', 'source', 'origin_country', 'creator', 'creator__profile'
        ).prefetch_related('tones', 'context_tags', 'culture_tags', 'countries', 'media__asset')

        # Paginate results
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(
        description='Return a random joke within the selected language, country and culture.',
        parameters=DISCOVERY_PARAMETERS,
        responses={200: JokeSerializer, 404: None},
    )
    @action(detail=False, methods=['get'])
    def random(self, request):
        """
        Return a random joke.

        Useful for "Joke of the Day" or random joke button features.
        Returns 404 if no jokes exist in the database.
        """
        # Human-written/reviewed jokes are preferred whenever the pool has any.
        qs = prefer_human(discovery_pool(request))
        joke = qs.order_by('?').first()
        if joke is None:
            return Response(
                {'detail': 'No jokes found.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        serializer = JokeSerializer(
            joke,
            context={'request': request, 'paywall_state': paywall_state(request)},
        )
        return Response(serializer.data)

    @extend_schema(
        description=(
            'Legacy daily-read quota shape. Reading is free for everyone: '
            'limit=null, remaining=null, over=false and used=0.'
        ),
        responses={200: {'type': 'object', 'properties': {
            'limit': {'type': 'integer', 'nullable': True},
            'used': {'type': 'integer'},
            'remaining': {'type': 'integer', 'nullable': True},
            'over': {'type': 'boolean'},
            'reset_at': {'type': 'string', 'format': 'date-time'},
        }}},
    )
    @action(
        detail=False, methods=['get'],
        permission_classes=[AllowAny], url_path='daily-reads',
    )
    def daily_reads(self, request):
        """Legacy quota contract: reading is unlimited for every viewer."""
        state = paywall_state(request)
        return Response({
            'limit': state.limit,           # null == unlimited for everyone
            'used': state.used,
            'remaining': state.remaining,   # null == unlimited
            'over': state.over,
            'reset_at': state.reset_at,
        })

    @extend_schema(
        description='Rate a joke with thumbs up (1) or thumbs down (-1). Updates existing rating if present.',
        request={'application/json': {'type': 'object', 'properties': {'rating': {'type': 'integer', 'enum': [1, -1]}}}},
        responses={200: {'type': 'object', 'properties': {
            'rating': {'type': 'integer'},
            'created': {'type': 'boolean'},
            'joke_score': {'type': 'integer'}
        }}},
    )
    @action(detail=True, methods=['post'], permission_classes=[IsAuthenticated])
    def rate(self, request, pk=None):
        """Rate a joke: POST /api/v1/jokes/{id}/rate/ with {"rating": 1} or {"rating": -1}"""
        joke = self.get_object()
        rating_value = request.data.get('rating')

        if rating_value not in [1, -1]:
            return Response(
                {'error': 'Rating must be 1 (like) or -1 (dislike)'},
                status=status.HTTP_400_BAD_REQUEST
            )

        rating, created = JokeRating.objects.update_or_create(
            user=request.user,
            joke=joke,
            defaults={'rating': rating_value}
        )

        # Calculate aggregate score
        score = joke.ratings.aggregate(score=Sum('rating'))['score'] or 0

        return Response({
            'rating': rating.rating,
            'created': created,
            'joke_score': score
        })

    @extend_schema(
        description='Get current user\'s rating for this joke, or null if not rated.',
        responses={200: JokeRatingSerializer},
    )
    @action(detail=True, methods=['get'], permission_classes=[IsAuthenticated], url_path='my-rating')
    def get_rating(self, request, pk=None):
        """Get user's rating for a joke: GET /api/v1/jokes/{id}/my-rating/"""
        joke = self.get_object()
        score = joke.ratings.aggregate(score=Sum('rating'))['score'] or 0
        try:
            rating = JokeRating.objects.get(user=request.user, joke=joke)
            data = JokeRatingSerializer(rating).data
            data['joke_score'] = score
            return Response(data)
        except JokeRating.DoesNotExist:
            return Response({'rating': None, 'joke_score': score})

    @extend_schema(
        description=(
            'React to a joke with one of 4 emoji reactions (P4 of Pivot Plan). '
            'Posting the same reaction toggles it off; posting a different one '
            'switches. Returns my current reaction + aggregated counts.'
        ),
        request={
            'application/json': {
                'type': 'object',
                'properties': {
                    'reaction': {
                        'type': 'string',
                        'enum': [r[0] for r in JokeReaction.REACTION_CHOICES],
                    },
                },
                'required': ['reaction'],
            },
        },
        responses={200: {'type': 'object', 'properties': {
            'my_reaction': {'type': 'string', 'nullable': True},
            'counts': {'type': 'object', 'additionalProperties': {'type': 'integer'}},
        }}},
    )
    @action(detail=True, methods=['post'], permission_classes=[IsAuthenticated])
    def react(self, request, pk=None):
        """React to a joke: POST /api/v1/jokes/{id}/react/ {"reaction": "lol"}"""
        joke = self.get_object()
        value = request.data.get('reaction')
        valid = {r[0] for r in JokeReaction.REACTION_CHOICES}
        if value not in valid:
            return Response(
                {'error': f'reaction must be one of {sorted(valid)}'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            existing = JokeReaction.objects.filter(user=request.user, joke=joke).first()
            if existing and existing.reaction == value:
                # Toggle off
                existing.delete()
                my_reaction = None
            elif existing:
                # Switch
                existing.reaction = value
                existing.save(update_fields=['reaction', 'updated_at'])
                my_reaction = value
            else:
                JokeReaction.objects.create(user=request.user, joke=joke, reaction=value)
                my_reaction = value

        # Aggregate counts
        counts = dict.fromkeys([r[0] for r in JokeReaction.REACTION_CHOICES], 0)
        for row in joke.reactions_v2.values('reaction').annotate(c=Count('id')):
            counts[row['reaction']] = row['c']

        return Response({'my_reaction': my_reaction, 'counts': counts})

    @extend_schema(
        description='Get aggregated reaction counts + the current user\'s reaction (if any).',
        responses={200: {'type': 'object', 'properties': {
            'my_reaction': {'type': 'string', 'nullable': True},
            'counts': {'type': 'object', 'additionalProperties': {'type': 'integer'}},
        }}},
    )
    @action(detail=True, methods=['get'])
    def reactions(self, request, pk=None):
        """Reactions summary: GET /api/v1/jokes/{id}/reactions/"""
        joke = self.get_object()
        counts = dict.fromkeys([r[0] for r in JokeReaction.REACTION_CHOICES], 0)
        for row in joke.reactions_v2.values('reaction').annotate(c=Count('id')):
            counts[row['reaction']] = row['c']
        my_reaction = None
        if request.user.is_authenticated:
            my = JokeReaction.objects.filter(user=request.user, joke=joke).first()
            if my:
                my_reaction = my.reaction
        return Response({'my_reaction': my_reaction, 'counts': counts})

    @extend_schema(
        parameters=[
            *DISCOVERY_PARAMETERS,
            OpenApiParameter(name='period', type=str, description='Time window: today, week (default), month'),
        ],
        description='Get jokes ranked by recent popularity.',
    )
    @action(detail=False, methods=['get'], permission_classes=[AllowAny])
    def trending(self, request):
        """GET /jokes/trending/ — Jokes ranked by recent popularity."""
        from datetime import timedelta

        period = request.query_params.get('period', 'week')
        period_map = {'today': 1, 'week': 7, 'month': 30}
        days = period_map.get(period, 7)
        since = timezone.now() - timedelta(days=days)

        # Selectors are applied through a pk subquery: joining culture_tags into
        # this grouped query would multiply each aggregate by the matched slugs.
        jokes = Joke.objects.filter(
            pk__in=discovery_pool(request).values('pk'),
        ).select_related(
            'format', 'age_rating', 'language', 'source', 'origin_country'
        ).prefetch_related('tones', 'context_tags', 'culture_tags', 'countries').annotate(
            recent_likes=Count('ratings', filter=Q(ratings__rating=1, ratings__created_at__gte=since)),
            recent_shares=Count('share_events', filter=Q(share_events__created_at__gte=since)),
            recent_saves=Count('saved_by', filter=Q(saved_by__created_at__gte=since)),
            score=Count('ratings', filter=Q(ratings__rating=1, ratings__created_at__gte=since))
                  + Count('share_events', filter=Q(share_events__created_at__gte=since)) * 2
                  + Count('saved_by', filter=Q(saved_by__created_at__gte=since)),
        ).filter(
            Q(recent_likes__gt=0) | Q(recent_shares__gt=0) | Q(recent_saves__gt=0)
        ).annotate(human_rank=human_first_rank()).order_by('-score', 'human_rank', '-created_at', '-pk')

        page = self.paginate_queryset(jokes)
        results = []
        pw_state = paywall_state(request)  # compute once for the whole page
        for rank, joke in enumerate(page or jokes[:20], 1):
            data = JokeSerializer(
                joke, context={'request': request, 'paywall_state': pw_state},
            ).data
            results.append({
                'rank': rank,
                'joke': data,
                'likes': joke.recent_likes,
                'shares': joke.recent_shares,
                'comments': 0,
                'trending_since': since.isoformat(),
            })

        if page is not None:
            return self.get_paginated_response(results)
        return Response({'count': len(results), 'next': None, 'previous': None, 'results': results})

    def get_permissions(self):
        """Allow unauthenticated access to share and trending endpoints."""
        if self.action in ('share', 'trending'):
            return [AllowAny()]
        return super().get_permissions()

    @extend_schema(
        description='Record a share event for analytics. Platform: copy, twitter, facebook, whatsapp, other.',
        request={'application/json': {'type': 'object', 'properties': {
            'platform': {'type': 'string', 'enum': ['copy', 'twitter', 'facebook', 'whatsapp', 'other']}
        }}},
        responses={201: {'type': 'object', 'properties': {
            'status': {'type': 'string'},
            'share_url': {'type': 'string'},
            'joke_id': {'type': 'integer'}
        }}},
    )
    @action(detail=True, methods=['post'])
    def share(self, request, pk=None):
        """
        Record share event: POST /api/v1/jokes/{id}/share/ with {"platform": "twitter"}

        Returns the shareable URL for the joke.
        Authentication optional - tracks user if authenticated.
        """
        joke = self.get_object()
        platform = request.data.get('platform', 'other')

        # Validate platform
        valid_platforms = [choice[0] for choice in ShareEvent.PLATFORM_CHOICES]
        if platform not in valid_platforms:
            platform = 'other'

        # Create share event
        ShareEvent.objects.create(
            joke=joke,
            user=request.user if request.user.is_authenticated else None,
            platform=platform
        )

        # Build share URL
        share_url = request.build_absolute_uri(f'/jokes/{joke.pk}/share/')

        return Response({
            'status': 'recorded',
            'share_url': share_url,
            'joke_id': joke.pk,
        }, status=status.HTTP_201_CREATED)


class JokeRevealView(APIView):
    """Compatibility endpoint for old clients; no anonymous quota is recorded."""

    permission_classes = [AllowAny]

    @extend_schema(
        description=(
            'Returns unlimited reading status for anonymous callers without setting a '
            'cookie. Authenticated callers remain a no-op (204). Takes no request body.'
        ),
        request=None,
        responses={
            200: {'type': 'object', 'properties': {
                'limit': {'type': 'integer', 'nullable': True, 'description': 'Null: unlimited.'},
                'used': {'type': 'integer', 'description': 'Legacy quota field; always zero.'},
                'remaining': {'type': 'integer', 'nullable': True},
                'over': {'type': 'boolean', 'description': 'Always false.'},
                'reset_at': {'type': 'string', 'format': 'date-time',
                             'description': 'Next midnight UTC, ISO 8601.'},
            }},
            204: None,
            404: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        },
    )
    def post(self, request, pk):
        if request.user.is_authenticated:
            return Response(status=status.HTTP_204_NO_CONTENT)

        get_object_or_404(
            visible_jokes(
                Joke.objects.filter(content_tier__in=allowed_tiers(request)),
                request,
            ),
            pk=pk,
        )
        state = paywall_state(request)
        return Response({
            'limit': state.limit,
            'used': state.used,
            'remaining': state.remaining,
            'over': state.over,
            'reset_at': state.reset_at,
        })


# =============================================================================
# Lookup Model Viewsets
# =============================================================================

class FormatViewSet(viewsets.ReadOnlyModelViewSet):
    """Viewset for joke formats (one-liner, setup-punchline, etc.)."""
    queryset = Format.objects.all().order_by('name')
    serializer_class = FormatSerializer
    # Bounded reference table read once to populate client pickers -- never
    # paginated. Inheriting the feed's PAGE_SIZE=10 (with no
    # page_size_query_param) silently truncated the catalogue and made the
    # remaining rows unreachable in the UI. Matches VibeViewSet.
    pagination_class = None


class AgeRatingViewSet(viewsets.ReadOnlyModelViewSet):
    """Viewset for age ratings (kid-safe, teen, adult, family-friendly)."""
    queryset = AgeRating.objects.all().order_by('min_age', 'name')
    serializer_class = AgeRatingSerializer
    # Bounded reference table read once to populate client pickers -- never
    # paginated. Inheriting the feed's PAGE_SIZE=10 (with no
    # page_size_query_param) silently truncated the catalogue and made the
    # remaining rows unreachable in the UI. Matches VibeViewSet.
    pagination_class = None


class ToneViewSet(viewsets.ReadOnlyModelViewSet):
    """Viewset for humor tones (clean, dark, dad-jokes, puns, sarcasm)."""
    queryset = Tone.objects.all().order_by('name')
    serializer_class = ToneSerializer
    # Bounded reference table read once to populate client pickers -- never
    # paginated. Inheriting the feed's PAGE_SIZE=10 (with no
    # page_size_query_param) silently truncated the catalogue and made the
    # remaining rows unreachable in the UI. Matches VibeViewSet.
    pagination_class = None


class ContextTagViewSet(viewsets.ReadOnlyModelViewSet):
    """Viewset for context/situation tags (wedding, work, school, etc.)."""
    queryset = ContextTag.objects.all().order_by('name')
    serializer_class = ContextTagSerializer
    # Bounded reference table read once to populate client pickers -- never
    # paginated. Inheriting the feed's PAGE_SIZE=10 (with no
    # page_size_query_param) silently truncated the catalogue and made the
    # remaining rows unreachable in the UI. Matches VibeViewSet.
    pagination_class = None


class LanguageViewSet(viewsets.ReadOnlyModelViewSet):
    """Viewset for languages (ISO 639-1 codes): only those served to readers
    (``CONTENT_LANGUAGES``), so clients hide language choice with fewer than 2."""
    queryset = Language.objects.all().order_by('name')
    serializer_class = LanguageSerializer

    def get_queryset(self):
        codes = enabled_languages()
        qs = super().get_queryset()
        return qs if codes is None else qs.filter(code__in=codes)

    # Bounded reference table read once to populate client pickers -- never
    # paginated. Inheriting the feed's PAGE_SIZE=10 (with no
    # page_size_query_param) silently truncated the catalogue and made the
    # remaining rows unreachable in the UI. Matches VibeViewSet.
    pagination_class = None


class CountryViewSet(viewsets.ReadOnlyModelViewSet):
    """Countries describe a joke's setting, independently from its language."""
    queryset = Country.objects.all()
    serializer_class = CountrySerializer
    permission_classes = [AllowAny]
    pagination_class = None

    def get_queryset(self):
        # Country discovery is switched off with the international content.
        return super().get_queryset() if international_enabled() else Country.objects.none()


class DiscoveryLocalesView(APIView):
    permission_classes = [AllowAny]

    @extend_schema(
        description='Available languages, geographic settings and cultural collections, with visible joke counts.',
        responses={200: DiscoveryLocalesResponseSerializer},
    )
    def get(self, request):
        return Response(locale_catalog(request))


class CultureTagViewSet(viewsets.ReadOnlyModelViewSet):
    """Viewset for cultural context tags (American, British, universal)."""
    queryset = CultureTag.objects.all().order_by('name')
    serializer_class = CultureTagSerializer

    def get_queryset(self):
        # Cultural context is switched off with the international content.
        return super().get_queryset() if international_enabled() else CultureTag.objects.none()

    # Bounded reference table read once to populate client pickers -- never
    # paginated. Inheriting the feed's PAGE_SIZE=10 (with no
    # page_size_query_param) silently truncated the catalogue and made the
    # remaining rows unreachable in the UI. Matches VibeViewSet.
    pagination_class = None


# =============================================================================
# User Preferences ViewSet
# =============================================================================

class UserPreferenceViewSet(viewsets.GenericViewSet):
    """
    User preference management.

    Endpoints:
    - GET /api/v1/preferences/me/ - Get current user's preferences
    - PATCH /api/v1/preferences/me/ - Update current user's preferences
    - POST /api/v1/preferences/complete-onboarding/ - Mark onboarding as complete
    """

    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        """Return appropriate serializer based on action."""
        if self.action == 'me' and self.request.method == 'PATCH':
            return UserPreferenceUpdateSerializer
        return UserPreferenceSerializer

    @extend_schema(
        description='Get or update current user preferences.',
        responses={200: UserPreferenceSerializer},
    )
    @action(detail=False, methods=['get', 'patch'], url_path='me')
    def me(self, request):
        """Get or update current user's preferences."""
        preference = request.user.preference

        if request.method == 'GET':
            serializer = UserPreferenceSerializer(preference)
            return Response(serializer.data)

        # PATCH
        serializer = UserPreferenceUpdateSerializer(
            preference, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        # Return updated preferences with nested serializer
        return Response(UserPreferenceSerializer(preference).data)

    @extend_schema(
        description='Mark user onboarding as complete.',
        responses={200: {'type': 'object', 'properties': {
            'status': {'type': 'string'},
            'onboarding_completed': {'type': 'boolean'}
        }}},
    )
    @action(detail=False, methods=['post'], url_path='complete-onboarding')
    def complete_onboarding(self, request):
        """Mark onboarding as complete."""
        preference = request.user.preference
        preference.onboarding_completed = True
        preference.save(update_fields=['onboarding_completed', 'updated_at'])
        return Response({
            'status': 'onboarding_completed',
            'onboarding_completed': True
        })


# =============================================================================
# CSRF token endpoint
# =============================================================================

@extend_schema(
    description=(
        'NOT part of the client-facing API surface for a native app — this exists for '
        'the browser SPA, which cannot read the SameSite=None CSRF cookie via '
        'document.cookie. It sets that cookie and returns its value so the SPA can echo '
        'it in the X-CSRFToken header. A native client using bearer tokens never needs it.'
    ),
    responses={200: {'type': 'object', 'properties': {
        'csrfToken': {'type': 'string'},
    }}},
)
@api_view(['GET'])
@authentication_classes([])  # never cookie-authenticate; usable pre- and post-login
@permission_classes([AllowAny])
def csrf_token_view(request):
    """GET /api/v1/auth/csrf/ — issue the CSRF cookie and return its token value.

    The SPA lives on a different origin than this API, so it cannot read the
    SameSite=None CSRF cookie via document.cookie. Instead it reads the token
    VALUE from this JSON body and echoes it back in the X-CSRFToken header on
    every mutating request; the browser sends the matching cookie automatically
    and Django's double-submit check compares the two.

    Calling get_token() flags request.META['CSRF_COOKIE_NEEDS_UPDATE'], which
    CsrfViewMiddleware.process_response reads to set the cookie on the way out —
    this is exactly what the @ensure_csrf_cookie decorator does internally, but
    without the decorator-from-middleware wrapping that composes awkwardly with
    DRF's @api_view. authentication_classes=[] keeps this endpoint free of the
    JWT-cookie authenticator so it never depends on a token the caller is trying
    to obtain (a GET would pass enforce_csrf anyway, but this removes all doubt).
    """
    return Response({'csrfToken': get_token(request)})


# =============================================================================
# OAuth Authentication Views
# =============================================================================

class CookieRegisterView(RegisterView):
    """Registration with two modes, switched by EMAIL_VERIFICATION_REQUIRED.

    Gated (True): create an inactive user, issue + email a 6-digit code, return
    201 {detail, email} with NO tokens. The user authenticates only after
    POST /auth/verify-email/.

    Legacy (False): original behavior — active user, JWT cookies on 201. Kept so
    the feature can be deployed before a real email provider is live.
    """

    # A stale access cookie (expired, or for a deleted account) must not 401 a
    # sign-up; CSRF is still enforced when the cookie is present.
    authentication_classes = CREDENTIAL_ENDPOINT_AUTHENTICATION

    def create(self, request, *args, **kwargs):
        import logging as _logging
        _reg_metrics = _logging.getLogger('jokesfor.metrics')

        if not settings.EMAIL_VERIFICATION_REQUIRED:
            response = super().create(request, *args, **kwargs)
            if (
                response.status_code == status.HTTP_201_CREATED
                and rest_auth_settings.USE_JWT
                and getattr(self, 'access_token', None)
                and getattr(self, 'refresh_token', None)
            ):
                set_jwt_cookies(response, self.access_token, self.refresh_token)
            if response.status_code == status.HTTP_201_CREATED:
                from audit.services import record_audit
                actor = getattr(self, 'user', None)
                record_audit(request, 'registration', outcome='success', actor=actor)
                _reg_metrics.info('metric', extra={
                    'event': 'registration', 'mode': 'legacy', 'outcome': 'created',
                })
            return response

        # Gated flow.
        from audit.services import record_audit
        from notifications import verification
        from notifications.service import EmailSendError

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save(request)
        user.is_active = False
        user.save(update_fields=['is_active'])

        try:
            verification.issue_and_send(user)
        except EmailSendError:
            # Provider down. The user row exists (inactive) and a verification
            # row was issued, so the account is recoverable via
            # POST /auth/resend-verification/. Surface a 502 instead of a 500.
            record_audit(request, 'registration', outcome='failure', actor=user,
                         metadata={'reason': 'email_send_failed'})
            _reg_metrics.info('metric', extra={
                'event': 'registration', 'mode': 'gated', 'outcome': 'email_send_failed',
            })
            return Response(
                {'detail': "We couldn't send your code right now. "
                           'Please use "Resend code" in a moment.',
                 'email': user.email},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        record_audit(request, 'registration', outcome='success', actor=user)
        _reg_metrics.info('metric', extra={
            'event': 'registration', 'mode': 'gated', 'outcome': 'created',
        })
        return Response(
            {'detail': 'Verification code sent to your email.', 'email': user.email},
            status=status.HTTP_201_CREATED,
        )


class GoogleLogin(SocialLoginView):
    """
    Google OAuth2 login endpoint.

    Accepts authorization code from frontend OAuth flow and returns JWT tokens.
    Frontend should redirect user to Google OAuth, receive code, then POST it here.

    Request body:
    {
        "code": "authorization_code_from_google",
        "date_of_birth": "2000-01-01"  # ISO yyyy-mm-dd; required for NEW users
    }

    COPPA age gate (SocialAccountAdapter.pre_social_login):
    - Existing/linked user: logs in, date_of_birth ignored, existing DOB kept.
    - New user, no date_of_birth: 400 {"code": "dob_required", ...}, no account.
    - New user, age < 13: 400 {"date_of_birth": ["...at least 13..."]}, no account.
    - New user, age >= 13: account created with DOB persisted to the profile.

    Response (success):
    {
        "access": "jwt_access_token",  # Also set as HttpOnly cookie
        "refresh": "jwt_refresh_token",  # Also set as HttpOnly cookie
        "user": { ... }
    }
    """
    # Same as CookieRegisterView: a stale access cookie must not block sign-in.
    authentication_classes = CREDENTIAL_ENDPOINT_AUTHENTICATION
    adapter_class = GoogleOAuth2Adapter
    callback_url = settings.GOOGLE_OAUTH_CALLBACK_URL
    client_class = OAuth2Client

    def post(self, request, *args, **kwargs):
        # allauth hands the SocialAccountAdapter the unwrapped Django
        # HttpRequest, whose .POST is empty for a JSON body. Stash the raw DOB
        # from the parsed DRF body onto it so pre_social_login can read it.
        from JokesForProject.adapters import DOB_REQUEST_ATTR
        setattr(request._request, DOB_REQUEST_ATTR, request.data.get('date_of_birth'))
        return super().post(request, *args, **kwargs)


# =============================================================================
# Collection and SavedJoke ViewSets
# =============================================================================

class CollectionViewSet(viewsets.ModelViewSet):
    """
    Collection management for authenticated users.

    Endpoints:
    - GET /api/v1/collections/ - List user's collections
    - POST /api/v1/collections/ - Create a new collection
    - GET /api/v1/collections/{id}/ - Get collection details
    - PATCH /api/v1/collections/{id}/ - Update collection
    - DELETE /api/v1/collections/{id}/ - Delete collection (except default)
    - GET /api/v1/collections/{id}/jokes/ - List jokes in collection
    """

    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        """Return collections belonging to the current user."""
        return Collection.objects.filter(user=self.request.user)

    def get_serializer_class(self):
        """Return appropriate serializer based on action."""
        if self.action in ['create', 'update', 'partial_update']:
            return CollectionCreateSerializer
        return CollectionSerializer

    def perform_create(self, serializer):
        """Set the user when creating a collection."""
        serializer.save(user=self.request.user)

    def destroy(self, request, *args, **kwargs):
        """Prevent deletion of default collection."""
        instance = self.get_object()
        if instance.is_default:
            return Response(
                {'detail': 'Cannot delete the default Favorites collection.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)

    @extend_schema(
        description='List jokes saved in this collection.',
        responses={200: SavedJokeSerializer(many=True)},
    )
    @action(detail=True, methods=['get'])
    def jokes(self, request, pk=None):
        """List jokes in this collection."""
        collection = self.get_object()
        saved_jokes = SavedJoke.objects.filter(
            live_joke_q('joke__'),  # taken-down/held jokes vanish (FK bypasses JokeManager)
            reader_language_q('joke__'),
            collection=collection,
            joke__content_tier__in=allowed_tiers(request),
        ).select_related('joke', 'joke__origin_country', 'collection')

        # Paywall flows into the nested JokeSerializer via the root context.
        ctx = {'request': request, 'paywall_state': paywall_state(request)}
        page = self.paginate_queryset(saved_jokes)
        if page is not None:
            serializer = SavedJokeSerializer(page, many=True, context=ctx)
            return self.get_paginated_response(serializer.data)

        serializer = SavedJokeSerializer(saved_jokes, many=True, context=ctx)
        return Response(serializer.data)

    @action(detail=False, methods=['get'], permission_classes=[AllowAny])
    def trending(self, request):
        """GET /collections/trending/ — Public collections gaining traction."""
        from datetime import timedelta

        week_ago = timezone.now() - timedelta(days=7)
        collections = (
            Collection.objects.filter(is_public=True)
            .annotate(
                saves_this_week=Count('saved_jokes', filter=Q(saved_jokes__created_at__gte=week_ago)),
                joke_count=Count('saved_jokes'),
            )
            .filter(saves_this_week__gt=0)
            .order_by('-saves_this_week')[:10]
        )

        results = []
        for c in collections:
            results.append({
                'id': c.id,
                'name': c.name,
                'joke_count': c.joke_count,
                'saves_this_week': c.saves_this_week,
                # public_display_name never exposes the email (chosen name →
                # real name → opaque user_<pk>); this endpoint is AllowAny.
                'creator_name': public_display_name(c.user),
            })

        return Response({'results': results})


def visible_saved_jokes(request):
    """The caller's saves that the Saved list shows: live, in an enabled content
    language and within the viewer's tiers. Profile and taste-profile "saved"
    counts use this too, so every screen reports the same number."""
    return SavedJoke.objects.filter(
        live_joke_q('joke__'),
        reader_language_q('joke__'),
        user=request.user,
        # A save outlives the viewer's tier (show_mature switched off, a
        # tier_2 row saved before the gate): never serialize it back.
        joke__content_tier__in=allowed_tiers(request),
    )


class SavedJokeViewSet(
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    """
    Save and unsave jokes for authenticated users.

    Endpoints:
    - GET /api/v1/saved-jokes/ - List user's saved jokes
    - POST /api/v1/saved-jokes/ - Save a joke
    - DELETE /api/v1/saved-jokes/{id}/ - Unsave a joke
    - GET /api/v1/saved-jokes/search/?q=... - Search within saved jokes
    """

    permission_classes = [IsAuthenticated]
    pagination_class = ClientSizedPagination  # default 10; ?page_size= up to 100

    def get_queryset(self):
        """Return saved jokes for the current user with related data.

        Removed (taken-down) and editorially held jokes vanish from the list
        entirely: the FK traversal bypasses JokeManager's gate, and post
        quarantine-rework the JokeMedia links (and quarantine-path URLs)
        still exist — so the filter must be explicit here.
        """
        qs = visible_saved_jokes(self.request).select_related(
            'joke', 'joke__format', 'joke__age_rating', 'joke__language', 'joke__source',
            'joke__origin_country', 'collection'
        ).prefetch_related(
            'joke__tones', 'joke__context_tags', 'joke__culture_tags', 'joke__countries', 'joke__media__asset'
        )

        # Optional ?joke=<id>: "is this joke saved?" for one detail page,
        # without paging through the whole library. A non-integer is ignored.
        joke_param = self.request.query_params.get('joke', '').strip()
        if joke_param.isdigit():
            qs = qs.filter(joke_id=int(joke_param))

        ordering = self.request.query_params.get('ordering', '-saved_at')
        ordering_map = {
            '-saved_at': '-created_at',
            'saved_at': 'created_at',
            '-created_at': '-created_at',
            'created_at': 'created_at',
        }
        qs = qs.order_by(ordering_map.get(ordering, '-created_at'))
        return qs

    @extend_schema(
        parameters=[
            OpenApiParameter(name='joke', type=int, description=(
                'Only the save(s) of this joke id. A non-integer value is ignored.'
            )),
            OpenApiParameter(name='ordering', type=str, description='-saved_at (default) | saved_at'),
        ],
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def get_serializer_class(self):
        """Return appropriate serializer based on action."""
        if self.action == 'create':
            return SavedJokeCreateSerializer
        return SavedJokeSerializer

    def get_serializer_context(self):
        """Inject the once-per-request paywall decision so the nested
        JokeSerializer can lock/strip the payoff (mirrors JokeViewSet)."""
        ctx = super().get_serializer_context()
        ctx['paywall_state'] = paywall_state(self.request)
        return ctx

    def get_serializer(self, *args, **kwargs):
        serializer = super().get_serializer(*args, **kwargs)
        if self.action == 'create':
            # Only a joke the viewer may be served can be saved. Anything else
            # (tier_2 without opt-in, tier_3, held or taken down, or in a
            # content language switched off for readers) fails exactly like a
            # missing id, so the response does not reveal it exists.
            serializer.fields['joke'].queryset = self._saveable_jokes()
        return serializer

    def _saveable_jokes(self):
        """Jokes this viewer may save: the same tier and language gates as the list."""
        return Joke.objects.filter(
            reader_language_q(),
            content_tier__in=allowed_tiers(self.request),
        )

    @extend_schema(
        request=SavedJokeCreateSerializer,
        responses={
            200: OpenApiResponse(
                response=OpenApiTypes.OBJECT,
                description=(
                    'The joke was already saved without a collection: the existing '
                    'row is returned as {id, joke, collection: null} and nothing is created.'
                ),
            ),
            201: OpenApiResponse(
                response=SavedJokeCreateSerializer,
                description='Saved. The body carries the new row id.',
            ),
            400: OpenApiResponse(
                response=OpenApiTypes.OBJECT,
                description=(
                    '{"joke": ["Invalid pk ..."]} for a missing joke or one the viewer '
                    'may not be served; field errors otherwise.'
                ),
            ),
        },
    )
    def create(self, request, *args, **kwargs):
        """Save a joke. Idempotent for unfiled saves (collection null).

        Postgres treats NULLs as distinct, so ``unique_together`` cannot stop a
        second unfiled row: a repeat POST returns the existing row with 200.
        """
        data = request.data
        collection = data.get('collection') if hasattr(data, 'get') else None
        joke_raw = data.get('joke') if hasattr(data, 'get') else None
        if collection in (None, '') and joke_raw is not None:
            try:
                joke_id = int(joke_raw)
            except (TypeError, ValueError):
                joke_id = None
            if joke_id is not None:
                existing = SavedJoke.objects.filter(
                    user=request.user,
                    joke_id=joke_id,
                    collection__isnull=True,
                    joke__in=self._saveable_jokes(),
                ).order_by('created_at').first()
                if existing is not None:
                    return Response(
                        {'id': existing.id, 'joke': existing.joke_id, 'collection': None},
                        status=status.HTTP_200_OK,
                    )

        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        body = dict(serializer.data)
        body['id'] = serializer.instance.id
        headers = self.get_success_headers(body)
        return Response(body, status=status.HTTP_201_CREATED, headers=headers)

    def perform_create(self, serializer):
        """Set the user when saving a joke."""
        serializer.save(user=self.request.user)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name='q',
                type=str,
                description='Search saved jokes by content and public metadata; maximum 200 characters and 32 terms.',
                required=False,
            ),
        ],
        description='Search visible jokes saved by the current user using content and public metadata.',
        responses={200: SavedJokeSerializer(many=True)},
    )
    @action(detail=False, methods=['get'])
    def search(self, request):
        """Search only the caller's saved, currently visible jokes."""
        query = normalize_search_query(request.query_params.get('q', ''))

        if not query:
            return Response(
                {'detail': 'Search query "q" is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Get joke IDs matching the search (within allowed tiers)
        tiers = allowed_tiers(request)
        matching_joke_ids = visible_jokes(
            Joke.objects.search(query_text=query, allowed_tiers=tiers), request,
        ).values_list('id', flat=True)

        # Filter saved jokes to those matching (also filter by tier for belt-and-suspenders)
        saved_jokes = self.get_queryset().filter(
            joke_id__in=matching_joke_ids,
            joke__content_tier__in=tiers,
        )

        ctx = self.get_serializer_context()
        page = self.paginate_queryset(saved_jokes)
        if page is not None:
            serializer = SavedJokeSerializer(page, many=True, context=ctx)
            return self.get_paginated_response(serializer.data)

        serializer = SavedJokeSerializer(saved_jokes, many=True, context=ctx)
        return Response(serializer.data)


# =============================================================================
# Daily Joke ViewSet
# =============================================================================

class DailyJokeViewSet(viewsets.GenericViewSet):
    """
    ViewSet for daily joke functionality.

    Endpoints:
    - GET /api/v1/daily-jokes/today/ - Get today's joke (personalized for auth, editorial pick for anon)
    - GET /api/v1/daily-jokes/history/ - Get last 30 days of jokes (auth required)
    """

    serializer_class = DailyJokeSerializer

    def get_permissions(self):
        """Allow anonymous access to today's joke, require auth for history."""
        if self.action == 'today':
            return [AllowAny()]
        return [IsAuthenticated()]

    def get_queryset(self):
        """Return daily jokes for the current user."""
        if self.request.user.is_authenticated:
            # History is the viewer's own record: only explicit selectors narrow
            # it, never the default content language.
            return DailyJoke.objects.filter(
                user=self.request.user,
                joke_id__in=discovery_pool(self.request, default_language=False).values('pk'),
            )
        return DailyJoke.objects.none()

    @staticmethod
    def _selection_pick(request, day):
        """A stable per-(viewer, day, selection) pick that is never stored.

        Served when the stored daily pick is still valid but outside the
        requested selection, so changing selectors cannot reroll the pick.
        """
        pool = discovery_pool(request)
        recent = get_recently_shown_joke_ids(request.user, days=30)
        fresh = pool.exclude(id__in=recent)
        if fresh.exists():
            pool = fresh
        pool = prefer_human(pool).select_related(
            'format', 'age_rating', 'language', 'source', 'origin_country',
        ).prefetch_related(
            'tones', 'context_tags', 'culture_tags', 'countries', 'media__asset',
        ).order_by('id')
        total = pool.count()
        if not total:
            return None
        selectors = discovery_selectors(request.query_params, request)
        seed = f"{request.user.pk}:{day.isoformat()}:{selectors['language']}:" \
               f"{selectors['country']}:{','.join(sorted(selectors['culture_tags']))}"
        return pool[zlib.crc32(seed.encode('utf-8')) % total]

    def _resolve_daily(self, request, day):
        """Return ``(daily, stored)`` for ``day``, or ``(None, False)`` if nothing fits.

        The stored (user, day) row is the stable pick. It is replaced only when
        its joke can no longer be served to this viewer (taken down, tier or
        block change); a selector that merely excludes it gets an unstored
        selection pick instead.
        """
        stored = DailyJoke.objects.filter(user=request.user, date=day).select_related(
            'joke', 'joke__format', 'joke__age_rating', 'joke__language', 'joke__origin_country',
        ).prefetch_related(
            'joke__tones', 'joke__context_tags', 'joke__culture_tags', 'joke__countries',
        ).first()
        if stored is not None and servable_jokes(request).filter(pk=stored.joke_id).exists():
            if discovery_pool(request).filter(pk=stored.joke_id).exists():
                return stored, True
            joke = self._selection_pick(request, day)
            if joke is None:
                return None, False
            return DailyJoke(user=request.user, date=day, joke=joke), False

        return self._generate_daily(request, day)

    def _generate_daily(self, request, day):
        """Pick and store ``day``'s joke, one generation per user at a time.

        Home asks for today/ and tomorrow/ at once. Unserialised, both requests
        excluded the same (empty) recent set and stored the same top joke, so a
        new reader's teaser repeated today's joke (r1a: 136 on Dec 3 and Dec 4,
        rows written 10 ms apart). The user-row lock makes the second request
        see the first one's row: a usable row for this day is returned as-is,
        and a row for another day is excluded as recently shown.
        """
        with transaction.atomic():
            list(type(request.user).objects.select_for_update().filter(pk=request.user.pk).values_list('pk'))
            stored = DailyJoke.objects.filter(user=request.user, date=day).first()
            if (
                stored is not None
                and servable_jokes(request).filter(pk=stored.joke_id).exists()
                and discovery_pool(request).filter(pk=stored.joke_id).exists()
            ):
                return stored, True
            # No usable stored pick: generate on demand (respecting allowed
            # tiers and the current selection) and store it.
            joke = get_personalized_joke(
                request.user,
                exclude_joke_ids=get_recently_shown_joke_ids(request.user, days=30),
                allowed_tiers=allowed_tiers(request),
                selectors=discovery_selectors(request.query_params, request),
            )
            if joke is None:
                return None, False
            # update_or_create, not create: a stale row for (user, day) may
            # exist (the unservable-joke case above) and (user, date) is unique.
            daily, _ = DailyJoke.objects.update_or_create(
                user=request.user, date=day, defaults={'joke': joke, 'delivered_at': None},
            )
            return daily, True

    @extend_schema(
        description='Get today\'s joke. Personalized for authenticated users, editorial pick for anonymous.',
        parameters=DISCOVERY_PARAMETERS,
        responses={200: DailyJokeSerializer, 404: None},
    )
    @action(detail=False, methods=['get'])
    def today(self, request):
        """
        Get today's joke.

        For authenticated users: personalized based on preferences.
        For anonymous users: an editorial pick (random curated joke).
        """
        today_date = timezone.now().date()

        # Anonymous users get an editorial pick (tier_1 only — always fail-safe
        # for anon). The pick is DERIVED FROM THE DATE, not random: order_by('?')
        # re-rolled on every request, so a logged-out reader saw a different joke
        # on each refresh and a shared "today's joke" link showed something
        # different to every recipient. Authenticated users already get a stable
        # per-day pick via DailyJoke; this gives anonymous readers the same
        # promise without needing a row per visitor.
        if not request.user.is_authenticated:
            # Human-written/reviewed jokes are preferred whenever any qualify.
            pool = prefer_human(discovery_pool(request)).select_related(
                'format', 'age_rating', 'language', 'source', 'origin_country'
            ).prefetch_related(
                'tones', 'context_tags', 'culture_tags', 'countries'
            ).order_by('id')

            total = pool.count()
            joke = pool[today_date.toordinal() % total] if total else None

            if not joke:
                return Response(
                    {'detail': 'No jokes available.'},
                    status=status.HTTP_404_NOT_FOUND
                )
            return Response({
                'joke': JokeSerializer(joke, context={'request': request}).data,
                'date': today_date.isoformat(),
            })

        # Authenticated users get a personalized daily joke. A taken-down
        # joke never serves as the daily: such a stored row is regenerated.
        daily, stored = self._resolve_daily(request, today_date)
        if daily is None:
            return Response(
                {'detail': 'No jokes available. Please try again later.'},
                status=status.HTTP_404_NOT_FOUND
            )

        # Mark the stored pick as delivered on first access
        if stored and not daily.delivered_at:
            daily.delivered_at = timezone.now()
            daily.save(update_fields=['delivered_at'])

        # P9: include newspaper-style issue label
        data = DailyJokeSerializer(daily, context={'request': request}).data
        data['issue_label'] = _issue_label_for(daily.date)
        return Response(data)

    @extend_schema(
        description="Tomorrow's daily joke (lazy-generated), truncated to 12 words for the blurred teaser. P9 of Pivot Plan.",
        parameters=DISCOVERY_PARAMETERS,
        responses={200: {'type': 'object'}, 404: None},
    )
    @action(detail=False, methods=['get'], permission_classes=[IsAuthenticated])
    def tomorrow(self, request):
        """GET /api/v1/daily-jokes/tomorrow/ — preview tomorrow's joke."""
        from datetime import timedelta
        tomorrow_date = timezone.now().date() + timedelta(days=1)
        # Lazy-generate (replaces the Celery beat task); a stored pick is kept.
        daily, _ = self._resolve_daily(request, tomorrow_date)
        if daily is None:
            return Response(
                {'detail': 'No jokes available for tomorrow yet.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        full_text = daily.joke.text or daily.joke.setup or ''
        words = full_text.split()
        preview = ' '.join(words[:12]) + ('…' if len(words) > 12 else '')
        return Response({
            'date': daily.date,
            'issue_label': _issue_label_for(daily.date),
            'preview': preview,
            'format': daily.joke.format.slug if daily.joke.format else None,
        })

    @extend_schema(
        description=(
            'Get the user\'s available daily joke history. Reading history has no '
            'subscription-based window; content safety and removal rules still apply.'
        ),
        responses={200: DailyJokeSerializer(many=True)},
        parameters=DISCOVERY_PARAMETERS,
    )
    @action(detail=False, methods=['get'])
    def history(self, request):
        """Get all available daily joke history, independent of paid plans."""
        queryset = self.get_queryset().filter(
            live_joke_q('joke__'),  # a taken-down or held joke drops out of history
            # tomorrow/ persists tomorrow's pick for the teaser; the archive must
            # not show it (in full) before its day.
            date__lte=timezone.now().date(),
        ).select_related(
            'joke',
            'joke__format',
            'joke__age_rating',
            'joke__language',
            'joke__origin_country',
        ).prefetch_related(
            'joke__tones',
            'joke__context_tags', 'joke__culture_tags', 'joke__countries'
        )

        serializer = DailyJokeSerializer(queryset, many=True)
        return Response(serializer.data)


# =============================================================================
# Public Share Page View
# =============================================================================

# Same three characters Django's own `json_script` filter escapes (see
# django.utils.html._json_script_escapes) -- prevents joke text containing
# "</script>" or "&" from breaking out of the <script> tag. We can't use
# json_script itself: it hardcodes type="application/json", but schema.org
# JSON-LD requires exactly type="application/ld+json".
_JSON_LD_ESCAPES = {ord('<'): '\\u003C', ord('>'): '\\u003E', ord('&'): '\\u0026'}


def _ld_json_script(data):
    """Serialize `data` as a schema.org <script type="application/ld+json">
    block, HTML-safely escaped so embedded joke text can't break the tag."""
    json_str = json.dumps(data, cls=DjangoJSONEncoder).translate(_JSON_LD_ESCAPES)
    return mark_safe(f'<script type="application/ld+json">{json_str}</script>')


@require_GET
def joke_share_page(request, pk):
    """
    Public share page for a joke: real Open Graph/Twitter/JSON-LD metadata so
    the joke preview looks great when shared, but a *human* landing here gets
    bounced straight to the SPA's joke page -- this Django template is not the
    actual joke experience, just a crawler-facing shell. Social scrapers read
    the meta tags and ignore the meta-refresh/JS redirect; browsers do the
    opposite.

    The joke is fetched WITHOUT a content_tier filter -- `Joke.objects` (the
    default manager) already excludes is_removed=True, so this 404s only for
    genuinely missing/removed jokes. If the requester isn't allowed this
    joke's tier (e.g. an anon or minor hitting a tier_2/mature share link),
    we don't 404 -- a 404 would be a dead link for an otherwise-real joke,
    handing scrapers no preview and humans a raw backend error instead of
    the app's own age-gate. Instead we render a minimal, content-free
    redirect shell (share_redirect.html) that bounces the human to the SPA
    -- which enforces the age-gate itself -- while exposing zero joke
    content (no text, no image, no JSON-LD) to anon/scraper eyes.

    The default manager also excludes editorially held jokes, so an unscreened
    AI draft 404s like a removed one. Published AI-authored jokes (ai_screened)
    render normally but carry `noindex` until a native speaker reviews them.
    """
    joke = get_object_or_404(
        # A joke in a switched-off content language is gone for readers: 404.
        Joke.objects.filter(reader_language_q())
        .select_related('format', 'age_rating', 'language').prefetch_related('tones'),
        pk=pk,
    )

    frontend_origin = settings.FRONTEND_URL.rstrip('/')
    frontend_joke_url = f'{frontend_origin}/jokes/{joke.id}'

    if joke.content_tier not in allowed_tiers(request):
        # Tier-gated for this requester: content-free redirect only, no
        # og:image/description/JSON-LD, no joke text of any kind.
        return render(request, 'jokes/share_redirect.html', {
            'frontend_joke_url': frontend_joke_url,
        })

    # Build absolute URLs
    share_image_url = ''
    if joke.share_image:
        share_image_url = request.build_absolute_uri(joke.share_image.url)

    # Teaser for the title/JSON-LD `name` and the description meta tags: the
    # setup for two-part jokes, else the joke text itself. NEVER the
    # punchline -- this page advertises the joke, it must not spoil it.
    teaser_source = joke.setup or joke.text or ''
    title = Truncator(teaser_source).chars(60, truncate='…')
    description = Truncator(teaser_source).chars(160, truncate='…')

    # Get badge text from primary tone
    tone = joke.tones.first()
    badge_text = tone.name if tone else None

    # schema.org CreativeWork. The joke serializer never exposes the
    # individual creator's identity on this surface, so attribute to the
    # JokesFor org rather than fabricate a Person.
    language_code = joke.language.code if joke.language_id else 'en'
    json_ld = {
        '@context': 'https://schema.org',
        '@type': 'CreativeWork',
        'name': title,
        'headline': title,
        'inLanguage': language_code,
        'url': frontend_joke_url,
        'author': {
            '@type': 'Organization',
            'name': 'JokesFor',
        },
    }
    if share_image_url:
        json_ld['image'] = share_image_url

    return render(request, 'jokes/share.html', {
        'joke': joke,
        'share_image_url': share_image_url,
        'frontend_origin': frontend_origin,
        'frontend_joke_url': frontend_joke_url,
        'title': title,
        'description': description,
        'badge_text': badge_text,
        'json_ld_script': _ld_json_script(json_ld),
        'lang': language_code,
        # Only human-written or native-reviewed jokes are offered to search engines.
        'noindex': joke.editorial_status not in HUMAN_EDITORIAL_STATUSES,
    })


# =============================================================================
# Media Uploads (image, video, audio, GIF)
# =============================================================================

def _sweep_orphan_assets(user):
    """Request-triggered orphan cleanup (no cron exists): on each upload,
    delete this user's own unattached assets older than 24h."""
    cutoff = timezone.now() - timedelta(hours=24)
    orphans = MediaAsset.objects.filter(
        owner=user, created_at__lt=cutoff,
        submission_links__isnull=True, joke_links__isnull=True,
    )
    for asset in orphans:
        asset.delete_with_files()


def _finalize_media_upload(request, asset):
    """Shared tail for every upload kind: persist the row, clean up storage
    on a DB failure, sweep orphans, audit, and serialize the response.

    Callers build an unsaved `asset` with its file (and, for video, poster)
    already written via `.save(..., save=False)`, then hand it here. Kept as
    ONE block rather than duplicated per kind so the DB-failure cleanup (and
    everything else in the tail) can't drift between image/video/audio.
    """
    from audit.services import record_audit

    try:
        asset.save()
    except Exception:
        # The row never landed, so the orphan sweep (which queries
        # MediaAsset) could never reclaim these files — delete them now.
        asset.file.delete(save=False)
        if asset.poster:
            asset.poster.delete(save=False)
        raise

    _sweep_orphan_assets(request.user)
    from .quarantine import purge_lapsed_quarantine
    purge_lapsed_quarantine()
    record_audit(
        request, 'media_upload', outcome='success', actor=request.user,
        target_type='media_asset', target_id=str(asset.pk),
    )
    serializer = MediaAssetSerializer(asset, context={'request': request})
    return Response(serializer.data, status=status.HTTP_201_CREATED)


class MediaUploadView(APIView):
    """POST /media/uploads/ — validate, screen, and store one media file.

    The returned asset id is what the editor attaches to a draft via
    `media_asset_ids`. The whole pipeline is synchronous and in-request
    (single-app constraint): normalize (Pillow / ffmpeg) → SafeSearch →
    hash-matcher → GCS write.

    `kind` selects the pipeline (image/video/audio), but a `.gif` upload is
    always routed through the video pipeline regardless of which `kind` was
    submitted — a GIF is video-shaped (multi-frame, no audio), and accepting
    it under `kind=image` too keeps older frontend callers working.
    """

    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'media-upload'

    @extend_schema(
        description=(
            'Upload one media file (multipart/form-data). Synchronous: normalize → '
            'SafeSearch → hash-match → store. A `.gif` always goes through the video '
            'pipeline whichever `kind` was sent. 422 means the file was rejected by '
            'content screening; 429 means the encoder concurrency guard is saturated '
            '(honour the Retry-After header).'
        ),
        request={'multipart/form-data': {
            'type': 'object',
            'properties': {
                'file': {'type': 'string', 'format': 'binary'},
                'kind': {'type': 'string', 'enum': ['image', 'video', 'audio'],
                         'default': 'image'},
            },
            'required': ['file'],
        }},
        responses={
            201: MediaAssetSerializer,
            # NOTE the two shapes here: this view's own guards emit DRF-style
            # {"field": ["msg"]} lists, while MediaValidationError.errors is a
            # {"field": "msg"} single-string dict. Both reach the client as 400.
            400: {'type': 'object', 'properties': {
                'file': {'oneOf': [
                    {'type': 'string'},
                    {'type': 'array', 'items': {'type': 'string'}},
                ]},
                'kind': {'type': 'array', 'items': {'type': 'string'}},
            }},
            422: {'type': 'object', 'properties': {
                'file': {'type': 'array', 'items': {'type': 'string'}},
            }},
            429: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        },
    )
    def post(self, request):
        from audit.services import record_audit

        kind = (request.data.get('kind') or 'image').strip()
        if kind not in ('image', 'video', 'audio'):
            return Response(
                {'kind': ["Unsupported kind."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        uploaded = request.FILES.get('file')
        if uploaded is None:
            return Response(
                {'file': ['This field is required.']},
                status=status.HTTP_400_BAD_REQUEST,
            )

        content_type = (uploaded.content_type or '').lower()
        name = (uploaded.name or '').lower()
        is_gif = content_type == 'image/gif' or name.endswith('.gif')

        if kind == 'image' and not is_gif:
            try:
                processed = process_image(uploaded)
            except MediaValidationError as exc:
                return Response(exc.errors, status=status.HTTP_400_BAD_REQUEST)

            verdict = screen_image(processed.data)
            if verdict.get('status') == 'blocked':
                record_audit(
                    request, 'safesearch_block', outcome='blocked',
                    actor=request.user, target_type='media_upload', target_id='',
                )
                return Response(
                    {'file': ['This image was rejected by automated content screening.']},
                    status=status.HTTP_422_UNPROCESSABLE_ENTITY,
                )

            hit = get_matcher().match(processed.phash)
            if hit:
                record_audit(
                    request, 'hash_match_hit', outcome='blocked',
                    actor=request.user, target_type='media_upload', target_id='',
                )
                return Response(
                    {'file': ['This image cannot be uploaded.']},
                    status=status.HTTP_422_UNPROCESSABLE_ENTITY,
                )

            asset = MediaAsset(
                owner=request.user, kind='image',
                width=processed.width, height=processed.height,
                phash=processed.phash, safesearch=verdict,
            )
            asset.file.save('image.webp', ContentFile(processed.data), save=False)

        elif kind == 'audio':
            try:
                processed = process_audio(uploaded)
            except MediaValidationError as exc:
                return Response(exc.errors, status=status.HTTP_400_BAD_REQUEST)
            except MediaBusyError:
                return Response(
                    {'detail': 'Media processing is busy — try again in a moment.'},
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                    headers={'Retry-After': '30'},
                )

            verdict = {'status': 'not_applicable'}   # no visual to screen
            asset = MediaAsset(
                owner=request.user, kind='audio',
                duration_ms=processed.duration_ms, safesearch=verdict,
            )
            asset.file.save('audio.m4a', ContentFile(processed.data), save=False)

        else:   # kind == 'video', or a GIF submitted under either kind
            try:
                processed = process_video(uploaded, is_gif=is_gif)
            except MediaValidationError as exc:
                return Response(exc.errors, status=status.HTTP_400_BAD_REQUEST)
            except MediaBusyError:
                return Response(
                    {'detail': 'Media processing is busy — try again in a moment.'},
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                    headers={'Retry-After': '30'},
                )

            frame_verdicts = [screen_image(processed.poster)] + [
                screen_image(frame) for frame in processed.sample_frames
            ]
            if any(v.get('status') == 'blocked' for v in frame_verdicts):
                record_audit(
                    request, 'safesearch_block', outcome='blocked',
                    actor=request.user, target_type='media_upload', target_id='',
                )
                return Response(
                    {'file': ['This clip was rejected by automated content screening.']},
                    status=status.HTTP_422_UNPROCESSABLE_ENTITY,
                )

            hit = get_matcher().match(processed.phash)
            if hit:
                record_audit(
                    request, 'hash_match_hit', outcome='blocked',
                    actor=request.user, target_type='media_upload', target_id='',
                )
                return Response(
                    {'file': ['This clip cannot be uploaded.']},
                    status=status.HTTP_422_UNPROCESSABLE_ENTITY,
                )

            verdict = {
                'status': 'ok' if all(v.get('status') in ('ok', 'skipped') for v in frame_verdicts) else 'error',
                'frames': frame_verdicts,
            }
            asset = MediaAsset(
                owner=request.user, kind='video',
                width=processed.width, height=processed.height,
                duration_ms=processed.duration_ms, is_gif=is_gif,
                phash=processed.phash, safesearch=verdict,
            )
            asset.file.save('video.mp4', ContentFile(processed.data), save=False)
            asset.poster.save('poster.jpg', ContentFile(processed.poster), save=False)

        return _finalize_media_upload(request, asset)


# =============================================================================
# Phase 2: Joke Submission & Drafts
# =============================================================================

# Shown when a creator submits in a content language readers are not served
# (CONTENT_LANGUAGES). Drafts stay free to save in any language.
LANGUAGE_NOT_ACCEPTED_MESSAGE = (
    'Only English jokes can be submitted right now. Change the joke language '
    'to English, or keep it as a draft.'
)


class JokeSubmitView(generics.CreateAPIView):
    """POST /jokes/submit/ — Submit a new joke for moderation."""

    permission_classes = [IsAuthenticated]
    serializer_class = JokeSubmissionCreateSerializer

    def perform_create(self, serializer):
        serializer.save(user=self.request.user, status='pending')

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        language = serializer.validated_data.get('language')
        if language is not None and not is_language_enabled(language.code):
            return Response(
                {'language': [LANGUAGE_NOT_ACCEPTED_MESSAGE]}, status=status.HTTP_400_BAD_REQUEST,
            )
        self.perform_create(serializer)
        return Response(
            {'id': serializer.instance.id, 'status': 'pending', 'created_at': serializer.instance.created_at},
            status=status.HTTP_201_CREATED,
        )


class JokeDraftListView(generics.ListCreateAPIView):
    """GET/POST /jokes/my-drafts/

    GET: List the user's drafts and submissions.
    POST: Create a minimal draft for the user from a `format` slug. Drafts are
    allowed to be incomplete — FORMAT_RULES validation only runs at submit
    (JokeDraftSubmitView), not here. Returns the same shape the list returns so
    the frontend's fromDTO works.
    """

    permission_classes = [IsAuthenticated]
    serializer_class = JokeSubmissionListSerializer
    pagination_class = ClientSizedPagination  # default 10; ?page_size= up to 100

    def get_queryset(self):
        return JokeSubmission.objects.filter(
            user=self.request.user
        ).select_related('format', 'age_rating', 'language', 'published_joke').prefetch_related(
            'tones', 'context_tags', 'culture_tags', 'countries', 'media__asset',
        )

    def create(self, request, *args, **kwargs):
        """Create a minimal draft owned by the user from a `format` slug.

        The `format` is required (a Format looked up by slug). The non-null
        age_rating/language FKs are backfilled with sensible defaults (an
        optional `age_rating` slug is honored if supplied). No content/format
        validation is enforced — drafts may be incomplete.
        """
        format_slug = (request.data.get('format') or '').strip()
        if not format_slug:
            return Response(
                {'format': ['This field is required.']},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            fmt = Format.objects.get(slug=format_slug)
        except Format.DoesNotExist:
            return Response(
                {'format': [f"Unknown format '{format_slug}'."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # age_rating is a non-null FK; honor a supplied slug, else default.
        age_rating = None
        age_rating_slug = (request.data.get('age_rating') or '').strip()
        if age_rating_slug:
            age_rating = AgeRating.objects.filter(slug=age_rating_slug).first()
            if age_rating is None:
                return Response(
                    {'age_rating': [f"Unknown age rating '{age_rating_slug}'."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        if age_rating is None:
            age_rating = AgeRating.objects.order_by('min_age', 'name').first()

        # language is a non-null FK; default to English, fall back to any.
        language = (
            Language.objects.filter(code='en').first()
            or Language.objects.order_by('code').first()
        )

        if age_rating is None or language is None:
            return Response(
                {'detail': 'Server is missing default age rating / language lookups.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        draft = JokeSubmission.objects.create(
            user=request.user,
            format=fmt,
            age_rating=age_rating,
            language=language,
            status='draft',
        )
        serializer = self.get_serializer(draft)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class JokeDraftDetailView(generics.RetrieveUpdateDestroyAPIView):
    """
    GET/PATCH/DELETE /jokes/my-drafts/{id}/

    PATCH: Only allowed when status is 'draft' or 'rejected'.
    DELETE: Always allowed for the owner.
    """

    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return JokeSubmission.objects.filter(user=self.request.user)

    def get_serializer_class(self):
        if self.request.method == 'PATCH':
            return JokeSubmissionCreateSerializer
        return JokeSubmissionListSerializer

    def get_serializer_context(self):
        # Draft autosave: a partial PATCH of an in-progress draft may still be
        # missing required per-format fields. Skip that validation here so the
        # editor's 800ms autosave persists (returns 200) instead of 400ing and
        # losing typed text. Format validation is enforced at submit instead.
        context = super().get_serializer_context()
        if self.request.method == 'PATCH':
            context['skip_format_validation'] = True
        return context

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.status not in ('draft', 'rejected'):
            return Response(
                {'detail': 'Can only edit drafts or rejected submissions.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().update(request, *args, **kwargs)

    def perform_destroy(self, instance):
        assets = [link.asset for link in instance.media.select_related('asset')]
        super().perform_destroy(instance)
        for asset in assets:
            still_used = (
                asset.submission_links.exists() or asset.joke_links.exists()
            )
            if not still_used:
                asset.delete_with_files()


class JokeDraftSubmitView(APIView):
    """POST /jokes/my-drafts/{id}/submit/ — Submit a draft for review."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        description=(
            'Move one of the caller\'s own drafts (or a rejected submission) into the '
            'moderation queue. Takes no request body. The 400 body is either '
            '{"detail": ...} for a wrong-status submission, or a per-format field-error '
            'map (e.g. {"punchline": ["..."]}) when the draft is incomplete.'
        ),
        request=None,
        responses={
            200: {'type': 'object', 'properties': {
                'id': {'type': 'integer'},
                'status': {'type': 'string', 'enum': ['pending']},
            }},
            400: {'type': 'object', 'properties': {'detail': {'type': 'string'}},
                  'additionalProperties': {'type': 'array', 'items': {'type': 'string'}}},
            404: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        },
    )
    def post(self, request, pk):
        submission = get_object_or_404(JokeSubmission, pk=pk, user=request.user)
        if submission.status not in ('draft', 'rejected'):
            return Response(
                {'detail': 'Can only submit drafts or rejected submissions for review.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Draft PATCH skips per-format validation so autosave never loses work;
        # enforce it HERE so an incomplete draft can't reach moderation.
        #
        # `text` is DERIVED, not a creator input, for any format that forbids it
        # (setup/anti/knock): the serializer backfills "<setup> <punchline>" on
        # save for previews/search. Validating that derived value as if it were
        # typed made those drafts permanently unsubmittable — the creator filled
        # in exactly the required fields and still got
        # {"text": "Not allowed for setup format."}. Only the creator's own
        # inputs are validated here.
        _rule = FORMAT_RULES.get(submission.format.slug, {})
        _text_is_derived = 'text' in _rule.get('forbidden', [])
        errors = validate_per_format(
            submission.format.slug,
            {
                'text': '' if _text_is_derived else submission.text,
                'setup': submission.setup,
                'punchline': submission.punchline,
                'lines': submission.lines,
                'media': [
                    {'kind': m.asset.kind, 'duration_ms': m.asset.duration_ms}
                    for m in submission.media.all()
                ],
            },
        )
        if submission.language_id and not is_language_enabled(submission.language.code):
            errors = {**(errors or {}), 'language': [LANGUAGE_NOT_ACCEPTED_MESSAGE]}
        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        submission.status = 'pending'
        submission.save(update_fields=['status', 'updated_at'])
        return Response({'id': submission.id, 'status': 'pending'})


# =============================================================================
# Phase 3: Favorites
# =============================================================================

class FavoriteViewSet(
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    """
    Favorite management for authenticated users.

    Endpoints:
    - GET /api/v1/favorites/ — List favorited jokes
    - POST /api/v1/favorites/ — Favorite a joke
    - DELETE /api/v1/favorites/{id}/ — Unfavorite
    - GET /api/v1/favorites/stats/ — Favorite statistics
    """

    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        # live_joke_q: same explicit gate as SavedJokeViewSet — the FK
        # traversal bypasses JokeManager, and a taken-down or held joke must
        # vanish from favorites (its quarantined media URLs would serialize).
        qs = Favorite.objects.filter(
            live_joke_q('joke__'),
            reader_language_q('joke__'),
            user=self.request.user,
            joke__content_tier__in=allowed_tiers(self.request),
        ).select_related(
            'joke', 'joke__format', 'joke__age_rating', 'joke__language', 'joke__source',
            'joke__origin_country',
        ).prefetch_related(
            'joke__tones', 'joke__context_tags', 'joke__culture_tags', 'joke__countries', 'joke__media__asset'
        )

        # Filter by tones
        tones_param = self.request.query_params.get('tones', '').strip()
        if tones_param:
            tone_slugs = [t.strip() for t in tones_param.split(',')]
            qs = qs.filter(joke__tones__slug__in=tone_slugs).distinct()

        # Ordering
        ordering = self.request.query_params.get('ordering', '-favorited_at')
        if ordering == '-popularity':
            qs = qs.annotate(
                popularity=Count('joke__ratings', filter=Q(joke__ratings__rating=1))
            ).order_by('-popularity')
        elif ordering == 'favorited_at':
            qs = qs.order_by('created_at')
        else:  # -favorited_at (default)
            qs = qs.order_by('-created_at')

        return qs

    def get_serializer_class(self):
        if self.action == 'create':
            return FavoriteCreateSerializer
        return FavoriteSerializer

    def get_serializer_context(self):
        """Inject the once-per-request paywall decision so the nested
        JokeSerializer can lock/strip the payoff (mirrors JokeViewSet)."""
        ctx = super().get_serializer_context()
        ctx['paywall_state'] = paywall_state(self.request)
        return ctx

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    def create(self, request, *args, **kwargs):
        """Override to return full Favorite object (not just joke id) after creation."""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        # Return full Favorite shape (id, joke, favorited_at) via FavoriteSerializer
        full_data = FavoriteSerializer(
            serializer.instance, context=self.get_serializer_context()
        ).data
        return Response(full_data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['get'])
    def stats(self, request):
        """GET /favorites/stats/ — Favorite statistics."""
        from datetime import timedelta

        favorites = Favorite.objects.filter(live_joke_q('joke__'), user=request.user)
        total = favorites.count()

        week_ago = timezone.now() - timedelta(days=7)
        this_week = favorites.filter(created_at__gte=week_ago).count()

        # Top tone: most common tone among favorited jokes
        top_tone_data = (
            Tone.objects.filter(live_joke_q('jokes__'), jokes__favorited_by__user=request.user)
            .annotate(fav_count=Count('jokes__favorited_by'))
            .order_by('-fav_count')
            .first()
        )
        top_tone = top_tone_data.name if top_tone_data else None

        return Response({
            'total_count': total,
            'top_tone': top_tone,
            'this_week_count': this_week,
        })


# =============================================================================
# Phase 4: User Profile, Activity, Achievements, Preferences
# =============================================================================

# GET and PATCH on /users/me/profile/ return the identical body (PATCH ends by
# delegating to get()), so both statuses point at this one schema.
_USER_PROFILE_SCHEMA = {
    'type': 'object',
    'properties': {
        'name': {'type': 'string', 'description': 'Public display name — never the email.'},
        'username': {'type': 'string', 'description': 'Public @handle, e.g. "@someone".'},
        'display_name': {'type': 'string', 'description': 'Raw stored value; empty string when unset.'},
        'handle': {'type': 'string', 'nullable': True, 'description': 'Raw stored value, no leading "@".'},
        'email': {'type': 'string', 'format': 'email', 'description': "Own email — this is the caller's own profile."},
        'bio': {'type': 'string'},
        'avatar_url': {'type': 'string', 'format': 'uri', 'nullable': True},
        'member_since': {'type': 'string', 'format': 'date'},
        'is_premium': {'type': 'boolean'},
        'stats': {'type': 'object', 'properties': {
            'jokes_saved': {'type': 'integer'},
            'jokes_shared': {'type': 'integer'},
            'collections': {'type': 'integer'},
            'days_active': {'type': 'integer', 'description': 'Days since signup, not days with activity.'},
        }},
        # Top 4 tones across the user's positive interactions; percentages are
        # rounded independently so they need not total exactly 100.
        'humor_dna': {'type': 'array', 'items': {'type': 'object', 'properties': {
            'type': {'type': 'string', 'description': 'Tone name.'},
            'percentage': {'type': 'integer'},
        }}},
    },
}

_PREFERENCES_SCHEMA = {
    'type': 'object',
    'properties': {
        'humor_types': {'type': 'array', 'items': {'type': 'string'},
                        'description': 'Tone slugs.'},
        'notifications': {'type': 'object', 'properties': {
            'daily_joke': {'type': 'boolean'},
            'trending_alerts': {'type': 'boolean'},
            'collection_updates': {'type': 'boolean'},
            'email_digest': {'type': 'boolean'},
        }},
        'privacy': {'type': 'object', 'properties': {
            'public_profile': {'type': 'boolean'},
            'show_activity': {'type': 'boolean'},
            'share_analytics': {'type': 'boolean'},
        }},
        'theme': {'type': 'string'},
        'notification_enabled': {'type': 'boolean'},
        'notification_time': {'type': 'string', 'nullable': True,
                              'description': 'HH:MM:SS, or null when unset.'},
        'notification_days': {'type': 'array', 'items': {
            'type': 'string', 'enum': ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'],
        }},
        'streak_saver_enabled': {'type': 'boolean'},
        'onboarding_completed': {'type': 'boolean'},
    },
}

# PUT and PATCH share one handler, so both are partial updates: only the keys
# present in the body are touched. Any key outside this set is a 400, never a
# silent no-op.
_PREFERENCES_REQUEST_SCHEMA = {
    'type': 'object',
    'properties': {
        'humor_types': {'type': 'array', 'items': {'type': 'string'},
                        'description': 'Tone slugs; every slug must exist or the whole call 400s.'},
        'notifications': {'type': 'object', 'properties': {
            'daily_joke': {'type': 'boolean'},
            'trending_alerts': {'type': 'boolean'},
            'collection_updates': {'type': 'boolean'},
            'email_digest': {'type': 'boolean'},
        }},
        'privacy': {'type': 'object', 'properties': {
            'public_profile': {'type': 'boolean'},
            'show_activity': {'type': 'boolean'},
            'share_analytics': {'type': 'boolean'},
        }},
        'theme': {'type': 'string'},
        'notification_enabled': {'type': 'boolean'},
        'notification_time': {'type': 'string', 'nullable': True,
                              'description': 'HH:MM or HH:MM:SS; null or "" clears it.'},
        'notification_days': {'type': 'array', 'items': {
            'type': 'string', 'enum': ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'],
        }},
        'streak_saver_enabled': {'type': 'boolean'},
        'onboarding_completed': {'type': 'boolean'},
    },
    'additionalProperties': False,
}

# Field-error map returned for an unknown key or a malformed value.
_PREFERENCES_ERROR_SCHEMA = {
    'type': 'object',
    'additionalProperties': {'type': 'array', 'items': {'type': 'string'}},
}


class UserProfileView(APIView):
    """GET/PATCH /users/me/profile/ — User profile with stats and humor DNA."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        description="The caller's own profile: identity, stats and derived humor DNA.",
        responses={200: _USER_PROFILE_SCHEMA},
    )
    def get(self, request):
        user = request.user
        profile = user.profile

        # Compute stats
        stats = {
            'jokes_saved': visible_saved_jokes(request).count(),
            'jokes_shared': ShareEvent.objects.filter(user=user).count(),
            'collections': Collection.objects.filter(user=user).count(),
            'days_active': (timezone.now().date() - user.date_joined.date()).days,
        }

        # Compute humor DNA from interaction history
        humor_dna = self._compute_humor_dna(user)

        return Response({
            'name': public_display_name(user),
            'username': public_handle(user),
            'display_name': profile.display_name,
            'handle': profile.handle,
            'email': user.email,
            'bio': profile.bio,
            'avatar_url': request.build_absolute_uri(profile.avatar.url) if profile.avatar else None,
            'member_since': user.date_joined.date().isoformat(),
            'is_premium': profile.is_premium,
            'stats': stats,
            'humor_dna': humor_dna,
        })

    @extend_schema(
        description=(
            'Partial update of the caller\'s profile. Every field is optional; unknown '
            'keys are ignored. Sending handle="" clears it. Responds with the full '
            'profile body, identical to GET.'
        ),
        request={'application/json': {
            'type': 'object',
            'properties': {
                'first_name': {'type': 'string', 'maxLength': 150},
                'last_name': {'type': 'string', 'maxLength': 150},
                'bio': {'type': 'string', 'maxLength': 500},
                'display_name': {'type': 'string', 'maxLength': 50, 'description': (
                    'Trimmed; "" clears it. Over 50 characters (code points, after '
                    'trimming) or whitespace-only is rejected (400), never truncated.'
                )},
                'handle': {'type': 'string', 'description': (
                    '3-30 chars [a-z0-9_]; "" clears it. Reserved staff/platform '
                    'handles (admin, support, jokesfor*, ...) are rejected (400).'
                )},
            },
        }},
        responses={
            200: _USER_PROFILE_SCHEMA,
            400: {'type': 'object', 'properties': {
                'handle': {'type': 'array', 'items': {'type': 'string'}},
                'display_name': {'type': 'array', 'items': {'type': 'string'}},
                'bio': {'type': 'array', 'items': {'type': 'string'}},
                'first_name': {'type': 'array', 'items': {'type': 'string'}},
                'last_name': {'type': 'array', 'items': {'type': 'string'}},
            }},
        },
    )
    def patch(self, request):
        user = request.user
        profile = user.profile

        if 'share_analytics' in request.data:
            return Response(
                {'share_analytics': ['Update analytics consent through preferences.']},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Length limits (D-14), counted in code points and checked before any
        # field is touched: a 400 names the field and leaves the stored value
        # unchanged (first/last name over 150 used to 500 at the database).
        length_errors = {}
        for key, limit, message in (
            ('first_name', 150, 'First name can be at most 150 characters.'),
            ('last_name', 150, 'Last name can be at most 150 characters.'),
            ('bio', 500, 'Bio can be at most 500 characters.'),
        ):
            if key in request.data and len(str(request.data[key] or '')) > limit:
                length_errors[key] = [message]
        if 'display_name' in request.data and len(str(request.data['display_name'] or '').strip()) > 50:
            length_errors['display_name'] = ['Display name can be at most 50 characters.']
        if length_errors:
            return Response(length_errors, status=status.HTTP_400_BAD_REQUEST)

        if 'first_name' in request.data:
            user.first_name = str(request.data['first_name'] or '')
        if 'last_name' in request.data:
            user.last_name = str(request.data['last_name'] or '')
        if 'bio' in request.data:
            profile.bio = str(request.data['bio'] or '')
        if 'display_name' in request.data:
            raw_name = str(request.data['display_name'] or '')
            name = raw_name.strip()
            # "" (or null) still clears the name -> the public fallback; a
            # name of only whitespace or invisible characters (zero-width
            # spaces, fillers) would render as a blank identity (QA-018).
            if raw_name and not has_visible_text(name):
                return Response(
                    {'display_name': ["Display name can't be blank."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            profile.display_name = name
        if 'handle' in request.data:
            raw = normalize_handle(request.data['handle'])
            if raw == '':
                profile.handle = None
            elif raw == profile.handle:
                # Unchanged: re-sending the current handle (the settings form
                # always sends both fields) never fails a display-name edit.
                pass
            elif is_reserved_handle(raw):
                return Response(
                    {'handle': ['That handle is reserved. Please pick another one.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            elif not is_valid_handle(raw):
                return Response(
                    {'handle': ['Handle must be 3-30 chars: lowercase letters, numbers, or underscore.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            elif UserProfile.objects.exclude(pk=profile.pk).filter(handle=raw).exists():
                return Response(
                    {'handle': ['That handle is already taken.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            else:
                profile.handle = raw

        user_fields = [key for key in ('first_name', 'last_name') if key in request.data]
        if user_fields:
            user.save(update_fields=user_fields)
        profile_fields = [key for key in ('bio', 'display_name', 'handle') if key in request.data]
        if profile_fields:
            # Do not write unrelated cached privacy fields: another device may
            # have withdrawn analytics consent since this profile was loaded.
            profile.save(update_fields=[*profile_fields, 'updated_at'])

        return self.get(request)

    def _compute_humor_dna(self, user):
        """Distribution of tones across user's positive interactions."""
        tone_counts = (
            Tone.objects.filter(
                live_joke_q('jokes__'),
                Q(jokes__ratings__user=user, jokes__ratings__rating=1)
                | Q(jokes__favorited_by__user=user)
                | Q(jokes__saved_by__user=user)
            )
            .annotate(interaction_count=Count('id'))
            .order_by('-interaction_count')[:4]
        )
        total = sum(t.interaction_count for t in tone_counts) or 1
        return [
            {'type': t.name, 'percentage': round(t.interaction_count / total * 100)}
            for t in tone_counts
        ]


class UserActivityView(APIView):
    """GET /users/me/activity/ — Recent activity feed."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        description=(
            "Merged, newest-first feed of the caller's own ratings, saves, favourites "
            'and shares. Unpaginated — `limit` caps the merged result.'
        ),
        parameters=[
            OpenApiParameter(name='limit', type=int, description='Max rows (default 10).'),
        ],
        responses={200: {'type': 'object', 'properties': {
            'results': {'type': 'array', 'items': {'type': 'object', 'properties': {
                # Prefixed composite id (e.g. "rating_12", "save_3"), not an integer:
                # rows come from four different tables.
                'id': {'type': 'string'},
                'type': {'type': 'string', 'enum': ['like', 'dislike', 'save', 'share']},
                'description': {'type': 'string', 'description': 'Pre-rendered human copy.'},
                'created_at': {'type': 'string', 'format': 'date-time'},
            }}},
        }}},
    )
    def get(self, request):
        limit = int(request.query_params.get('limit', 10))
        activities = []

        # Recent ratings
        for r in (JokeRating.objects.filter(live_joke_q('joke__'), user=request.user)
                  .select_related('joke').order_by('-created_at')[:limit]):
            verb = 'Liked' if r.rating == 1 else 'Disliked'
            activities.append({
                'id': f'rating_{r.id}',
                'type': 'like' if r.rating == 1 else 'dislike',
                'description': f"{verb} '{r.joke.text[:40]}...'",
                'created_at': r.created_at,
            })

        # Recent saves
        for s in (SavedJoke.objects.filter(live_joke_q('joke__'), user=request.user)
                  .select_related('joke').order_by('-created_at')[:limit]):
            activities.append({
                'id': f'save_{s.id}',
                'type': 'save',
                'description': f"Saved '{s.joke.text[:40]}...'",
                'created_at': s.created_at,
            })

        # Recent favorites
        for f in (Favorite.objects.filter(live_joke_q('joke__'), user=request.user)
                  .select_related('joke').order_by('-created_at')[:limit]):
            activities.append({
                'id': f'fav_{f.id}',
                'type': 'save',
                'description': f"Favorited '{f.joke.text[:40]}...'",
                'created_at': f.created_at,
            })

        # Recent shares
        for e in ShareEvent.objects.filter(user=request.user).order_by('-created_at')[:limit]:
            activities.append({
                'id': f'share_{e.id}',
                'type': 'share',
                'description': f"Shared a joke via {e.get_platform_display()}",
                'created_at': e.created_at,
            })

        # Sort and limit
        activities.sort(key=lambda x: x['created_at'], reverse=True)
        return Response({'results': activities[:limit]})


class UserAchievementsView(APIView):
    """GET /users/me/achievements/ — All achievement badges with unlock status."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        description=(
            'Every achievement in the catalogue with the caller\'s unlock state. '
            'Reading this endpoint also (idempotently) re-evaluates the caller\'s '
            'achievements — this app has no workers, so the read is the trigger.'
        ),
        responses={200: {'type': 'object', 'properties': {
            'results': {'type': 'array', 'items': {'type': 'object', 'properties': {
                'id': {'type': 'string', 'description': 'Achievement slug.'},
                'title': {'type': 'string'},
                'description': {'type': 'string'},
                'icon': {'type': 'string'},
                'unlocked': {'type': 'boolean'},
                'unlocked_at': {'type': 'string', 'format': 'date-time', 'nullable': True},
            }}},
        }}},
    )
    def get(self, request):
        user = request.user
        # Evaluate inline: this project has no workers/cron, so a read is the
        # trigger. Idempotent and scoped to the requesting user — see
        # jokes/achievements.py.
        evaluate_achievements_for(user)
        unlocked = dict(
            UserAchievement.objects.filter(user=user).values_list('achievement__slug', 'unlocked_at')
        )

        results = []
        for ach in Achievement.objects.all():
            results.append({
                'id': ach.slug,
                'title': ach.title,
                'description': ach.description,
                'icon': ach.icon,
                'unlocked': ach.slug in unlocked,
                'unlocked_at': unlocked.get(ach.slug),
            })

        return Response({'results': results})


class UserPreferencesView(APIView):
    """GET/PUT/PATCH /users/me/preferences/ — Composite preferences from UserPreference + UserProfile."""

    permission_classes = [IsAuthenticated]

    #: Every key this endpoint understands. Anything else is a 400 rather than a
    #: silent no-op -- the onboarding flow spent months POSTing six fields that
    #: were quietly dropped behind a 200 OK, which is exactly the failure mode a
    #: whitelist prevents.
    ALLOWED_KEYS = frozenset({
        'humor_types', 'notifications', 'privacy', 'theme',
        'notification_enabled', 'notification_time', 'notification_days',
        'streak_saver_enabled', 'onboarding_completed',
    })

    @extend_schema(
        description='Composite preferences read from UserPreference + UserProfile.',
        responses={200: _PREFERENCES_SCHEMA},
    )
    def get(self, request):
        pref = request.user.preference
        profile = request.user.profile
        return Response({
            'humor_types': list(pref.preferred_tones.values_list('slug', flat=True)),
            'notifications': {
                'daily_joke': pref.notification_daily_joke,
                'trending_alerts': pref.notification_trending_alerts,
                'collection_updates': pref.notification_collection_updates,
                'email_digest': pref.notification_email_digest,
            },
            'privacy': {
                'public_profile': profile.public_profile,
                'show_activity': profile.show_activity,
                'share_analytics': profile.share_analytics,
            },
            'theme': profile.theme,
            # The daily ritual chosen during onboarding. Read back so the client
            # can show what it actually saved.
            'notification_enabled': pref.notification_enabled,
            'notification_time': (
                pref.notification_time.isoformat() if pref.notification_time else None
            ),
            'notification_days': pref.notification_days or [],
            'streak_saver_enabled': pref.streak_saver_enabled,
            'onboarding_completed': pref.onboarding_completed,
        })

    @extend_schema(
        description=(
            'Update preferences. Despite the verb this is a PARTIAL update — identical '
            'to PATCH — so omitted keys keep their current value. Responds with the full '
            'preferences body, identical to GET.'
        ),
        request={'application/json': _PREFERENCES_REQUEST_SCHEMA},
        responses={200: _PREFERENCES_SCHEMA, 400: _PREFERENCES_ERROR_SCHEMA},
    )
    def put(self, request):
        return self._update(request)

    @extend_schema(
        description=(
            'Partial update of preferences. Responds with the full preferences body, '
            'identical to GET.'
        ),
        request={'application/json': _PREFERENCES_REQUEST_SCHEMA},
        responses={200: _PREFERENCES_SCHEMA, 400: _PREFERENCES_ERROR_SCHEMA},
    )
    def patch(self, request):
        return self._update(request)

    @transaction.atomic
    def _update(self, request):
        pref = request.user.preference
        # Preference transitions and optional telemetry use the same row lock.
        # Reading a cached reverse relation here can resurrect a stale consent.
        profile = UserProfile.objects.select_for_update().get(user=request.user)
        request.user.profile = profile
        data = request.data

        # Shape first: `set(data)` over a JSON array raises TypeError and turns a
        # malformed body into a 500. A bad request is the client's error, not the
        # server's.
        if not isinstance(data, dict):
            return Response(
                {'detail': 'Expected a JSON object.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        unknown = sorted(set(data) - self.ALLOWED_KEYS)
        if unknown:
            return Response(
                {k: ['Unrecognized preference field.'] for k in unknown},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if 'privacy' in data:
            privacy = data['privacy']
            privacy_keys = {'public_profile', 'show_activity', 'share_analytics'}
            if (not isinstance(privacy, dict) or set(privacy) - privacy_keys
                    or any(type(value) is not bool for value in privacy.values())):
                return Response(
                    {'privacy': ['Expected boolean values for public_profile, show_activity, or share_analytics.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        pref_dirty = False

        # Update humor_types (TONE slugs).
        # A slug that resolves to no Tone is rejected instead of applied: the
        # old code ran .set() on the empty match and ERASED the user's real
        # preferences with a 200 OK. get_personalized_joke reads these tones, so
        # that silent wipe degraded personalization for anyone who onboarded.
        if 'humor_types' in data:
            tone_slugs = data['humor_types']
            if not isinstance(tone_slugs, (list, tuple)):
                return Response(
                    {'humor_types': ['Expected a list of tone slugs.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            tones = list(Tone.objects.filter(slug__in=tone_slugs))
            missing = sorted(set(tone_slugs) - {t.slug for t in tones})
            if missing:
                return Response(
                    {'humor_types': [f'Unknown tone slug(s): {", ".join(missing)}.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            pref.preferred_tones.set(tones)

        # Daily-ritual fields chosen during onboarding. These were accepted and
        # dropped; each now persists (or 400s) so the client can trust the 200.
        if 'notification_enabled' in data:
            pref.notification_enabled = bool(data['notification_enabled'])
            pref_dirty = True

        if 'notification_time' in data:
            raw = data['notification_time']
            if raw in (None, ''):
                pref.notification_time = None
            else:
                parsed = parse_time(str(raw))
                if parsed is None:
                    return Response(
                        {'notification_time': ['Expected HH:MM or HH:MM:SS.']},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                pref.notification_time = parsed
            pref_dirty = True

        if 'notification_days' in data:
            days = data['notification_days']
            valid = {'mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'}
            if not isinstance(days, (list, tuple)) or not set(days) <= valid:
                return Response(
                    {'notification_days': [
                        'Expected a list of day codes: mon,tue,wed,thu,fri,sat,sun.',
                    ]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            pref.notification_days = list(days)
            pref_dirty = True

        if 'streak_saver_enabled' in data:
            pref.streak_saver_enabled = bool(data['streak_saver_enabled'])
            pref_dirty = True

        if 'onboarding_completed' in data:
            pref.onboarding_completed = bool(data['onboarding_completed'])
            pref_dirty = True

        if pref_dirty:
            pref.save()

        # Update notifications
        if 'notifications' in data:
            notif = data['notifications']
            for key in ('daily_joke', 'trending_alerts', 'collection_updates', 'email_digest'):
                if key in notif:
                    setattr(pref, f'notification_{key}', notif[key])
            pref.save()

        # Update privacy
        if 'privacy' in data:
            priv = data['privacy']
            if 'share_analytics' in priv:
                from jokes.telemetry import change_analytics_consent
                change_analytics_consent(profile, priv['share_analytics'])
            for key in ('public_profile', 'show_activity'):
                if key in priv:
                    setattr(profile, key, priv[key])
            profile.save()

        # Update theme
        if 'theme' in data:
            profile.theme = data['theme']
            profile.save()

        return self.get(request)


# =============================================================================
# Phase 5: Trending & Discovery
# =============================================================================

class TagsTrendingView(APIView):
    """GET /tags/trending/ — Tags ranked by engagement."""

    permission_classes = [AllowAny]

    @extend_schema(
        description=(
            'Top 10 tones by upvotes received in the last 7 days. Unpaginated. '
            'NOTE: `growth_percent` is currently always 0 here — it is a placeholder '
            'kept for shape-compatibility with /tags/rising/, which computes it for real.'
        ),
        responses={200: {'type': 'object', 'properties': {
            'results': {'type': 'array', 'items': {'type': 'object', 'properties': {
                'name': {'type': 'string'},
                'slug': {'type': 'string'},
                'count': {'type': 'integer'},
                'growth_percent': {'type': 'integer'},
            }}},
        }}},
    )
    def get(self, request):
        from datetime import timedelta
        since = timezone.now() - timedelta(days=7)

        results = (
            Tone.objects.annotate(
                count=Count('jokes__ratings', filter=Q(
                    jokes__ratings__rating=1, jokes__ratings__created_at__gte=since
                ) & live_joke_q('jokes__'))
            ).filter(count__gt=0).order_by('-count')[:10]
        )

        return Response({
            'results': [
                {'name': t.name, 'slug': t.slug, 'count': t.count, 'growth_percent': 0}
                for t in results
            ]
        })


class TagsRisingView(APIView):
    """GET /tags/rising/ — Topics with highest growth rate."""

    permission_classes = [AllowAny]

    @extend_schema(
        description=(
            'Top 10 context tags by week-over-week upvote growth. Unpaginated. '
            'Unlike /tags/trending/ these rows carry NO `count` field.'
        ),
        responses={200: {'type': 'object', 'properties': {
            'results': {'type': 'array', 'items': {'type': 'object', 'properties': {
                'name': {'type': 'string'},
                'slug': {'type': 'string'},
                'growth_percent': {'type': 'integer'},
            }}},
        }}},
    )
    def get(self, request):
        from datetime import timedelta
        now = timezone.now()
        this_week = now - timedelta(days=7)
        prev_week = this_week - timedelta(days=7)

        results = []
        for tag in ContextTag.objects.all():
            current = tag.jokes.filter(
                ratings__rating=1, ratings__created_at__gte=this_week
            ).count()
            previous = tag.jokes.filter(
                ratings__rating=1, ratings__created_at__gte=prev_week,
                ratings__created_at__lt=this_week
            ).count()
            if current > 0:
                growth = round((current - previous) / max(previous, 1) * 100)
                results.append({'name': tag.name, 'slug': tag.slug, 'growth_percent': growth})

        results.sort(key=lambda x: x['growth_percent'], reverse=True)
        return Response({'results': results[:10]})


class TopJokestersView(APIView):
    """GET /users/top-jokesters/ — Users ranked by contributions."""

    permission_classes = [AllowAny]

    @extend_schema(
        description='Creators ranked by published-joke count. Unpaginated.',
        parameters=[
            OpenApiParameter(name='period', type=str,
                             description='all_time (default) | week | month; anything else = last 365 days.'),
            OpenApiParameter(name='limit', type=int, description='Max rows (default 5).'),
        ],
        responses={200: {'type': 'object', 'properties': {
            'results': {'type': 'array', 'items': {'type': 'object', 'properties': {
                'id': {'type': 'integer'},
                'name': {'type': 'string'},
                'username': {'type': 'string', 'description': 'Public @handle.'},
                # Always null today: this endpoint does not resolve avatars.
                'avatar_url': {'type': 'string', 'format': 'uri', 'nullable': True},
                'punchline_count': {'type': 'integer'},
                'rank': {'type': 'integer', 'description': '1-based position in this response.'},
                'top_vibes': {'type': 'array', 'items': {'type': 'object', 'properties': {
                    'slug': {'type': 'string'},
                    'label': {'type': 'string'},
                    'icon': {'type': 'string'},
                }}, 'description': "The user's 2 most recently chosen vibes."},
            }}},
        }}},
    )
    def get(self, request):
        from django.contrib.auth import get_user_model
        User = get_user_model()

        period = request.query_params.get('period', 'all_time')
        limit = int(request.query_params.get('limit', 5))

        qs = User.objects.filter(joke_submissions__status='published').select_related('profile')
        # A viewer never sees creators on either side of a block with them
        # (same rule as the feed). Empty set for anonymous viewers.
        hidden = hidden_user_ids(request.user)
        if hidden:
            qs = qs.exclude(pk__in=hidden)

        if period != 'all_time':
            from datetime import timedelta
            days = {'week': 7, 'month': 30}.get(period, 365)
            since = timezone.now() - timedelta(days=days)
            qs = qs.filter(joke_submissions__updated_at__gte=since)

        users = qs.annotate(
            punchline_count=Count('joke_submissions', filter=Q(joke_submissions__status='published'))
        ).order_by('-punchline_count')[:limit]

        results = []
        for rank, u in enumerate(users, 1):
            # Public identity via the shared helper — never derived from email.
            name = public_display_name(u)
            # P10: include this user's top 2 vibes (by recency for now;
            # could weight by submission counts later)
            top_vibes = list(
                UserVibe.objects.filter(user=u)
                .select_related('vibe')
                .order_by('-created_at')[:2]
            )
            results.append({
                'id': u.id,
                'name': name,
                'username': public_handle(u),
                'avatar_url': None,
                'punchline_count': u.punchline_count,
                'rank': rank,
                'top_vibes': [
                    {'slug': uv.vibe.slug, 'label': uv.vibe.label, 'icon': uv.vibe.icon}
                    for uv in top_vibes
                ],
            })

        return Response({'results': results})


class ThemesPopularView(APIView):
    """GET /themes/popular/ — Popular topic labels for discovery."""

    permission_classes = [AllowAny]

    @extend_schema(
        description=(
            'Top 10 context-tag names by total joke count. NOTE: `results` is an array '
            'of plain strings (names only) — not objects, and with no slug.'
        ),
        responses={200: {'type': 'object', 'properties': {
            'results': {'type': 'array', 'items': {'type': 'string'}},
        }}},
    )
    def get(self, request):
        names = list(
            ContextTag.objects.annotate(joke_count=Count('jokes', filter=live_joke_q('jokes__')))
            .order_by('-joke_count')
            .values_list('name', flat=True)[:10]
        )
        return Response({'results': names})


# =============================================================================
# Phase 6: Compliance & Account Management
# =============================================================================

class ContentReportView(generics.CreateAPIView):
    """POST /reports/ — Report content (app store compliance)."""

    permission_classes = [IsAuthenticated]
    serializer_class = ContentReportSerializer

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # Dedup: one pending report per (reporter, joke) — repeat returns the
        # existing one (200) instead of letting users stack the queue.
        existing = ContentReport.objects.filter(
            reporter=request.user, joke=serializer.validated_data['joke'], status='pending',
        ).first()
        if existing:
            return Response(self.get_serializer(existing).data, status=status.HTTP_200_OK)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    def perform_create(self, serializer):
        instance = serializer.save(reporter=self.request.user)
        from audit.services import record_audit
        record_audit(
            self.request, 'content_report',
            outcome='success',
            actor=self.request.user,
            target_type='joke',
            target_id=str(instance.joke_id) if hasattr(instance, 'joke_id') else '',
            metadata={'reason': getattr(instance, 'reason', '')},
        )


class AppealCreateView(generics.CreateAPIView):
    """POST /appeals/ — file an appeal against a takedown (removed own joke)
    or a rejected own submission. See AppealCreateSerializer for the full
    validation matrix (ownership/existence -> 404, window/state/duplicate ->
    400)."""

    permission_classes = [IsAuthenticated]
    serializer_class = AppealCreateSerializer
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'appeals'

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        appeal = serializer.save()

        from audit.services import record_audit
        record_audit(
            request, 'appeal_filed', outcome='success', actor=request.user,
            target_type=appeal.action_type,
            target_id=str(appeal.joke_id or appeal.submission_id),
        )

        # Piggyback the lazy quarantine-expiry sweep on appeal-endpoint hits
        # (spec: "the appeal-create endpoint" is one of the sweep triggers).
        from .quarantine import purge_lapsed_quarantine
        purge_lapsed_quarantine()

        read_serializer = AppealSerializer(appeal, context=self.get_serializer_context())
        headers = self.get_success_headers(read_serializer.data)
        return Response(
            read_serializer.data, status=status.HTTP_201_CREATED, headers=headers,
        )


class MyAppealsView(generics.ListAPIView):
    """GET /users/me/appeals/ — the caller's own appeals with status."""

    permission_classes = [IsAuthenticated]
    serializer_class = AppealSerializer

    def get_queryset(self):
        return Appeal.objects.filter(user=self.request.user).select_related(
            'joke', 'submission',
        )


class UserBlockView(APIView):
    """POST/DELETE /users/{user_id}/block/ — Block/unblock a user."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        description=(
            'Block a user. Idempotent — always 201, even if the block already existed. '
            'Also severs any follow relationship in both directions. No request body.'
        ),
        request=None,
        responses={
            201: {'type': 'object', 'properties': {
                'status': {'type': 'string', 'enum': ['blocked']},
            }},
            400: {'type': 'object', 'properties': {'detail': {'type': 'string'}},
                  'description': 'Attempted to block yourself.'},
            404: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        },
    )
    def post(self, request, user_id):
        from django.contrib.auth import get_user_model
        User = get_user_model()
        blocked_user = get_object_or_404(User, pk=user_id)
        if blocked_user == request.user:
            return Response({'detail': 'Cannot block yourself.'}, status=status.HTTP_400_BAD_REQUEST)
        UserBlock.objects.get_or_create(blocker=request.user, blocked=blocked_user)
        # Blocking severs any follow relationship in both directions.
        from follows.models import Follow
        Follow.objects.filter(follower=request.user, creator=blocked_user).delete()
        Follow.objects.filter(follower=blocked_user, creator=request.user).delete()
        from audit.services import record_audit
        record_audit(request, 'block', outcome='success', actor=request.user,
                     target_type='user', target_id=str(user_id))
        return Response({'status': 'blocked'}, status=status.HTTP_201_CREATED)

    @extend_schema(
        description=(
            'Unblock a user. Idempotent — 204 with no body even if no block existed, '
            'and no 404 for an unknown user_id. Does not restore the severed follows.'
        ),
        request=None,
        responses={204: None},
    )
    def delete(self, request, user_id):
        UserBlock.objects.filter(blocker=request.user, blocked_id=user_id).delete()
        from audit.services import record_audit
        record_audit(request, 'unblock', outcome='success', actor=request.user,
                     target_type='user', target_id=str(user_id))
        return Response(status=status.HTTP_204_NO_CONTENT)


# Shape of one follows.serializers.PublicUserSerializer row. Spelled out rather
# than referencing the serializer because its fields are SerializerMethodFields
# with no return-type hints — avatar_url in particular is nullable and would
# otherwise be typed as a required string.
_PUBLIC_USER_SCHEMA = {
    'type': 'object',
    'properties': {
        'id': {'type': 'integer'},
        'name': {'type': 'string'},
        'username': {'type': 'string', 'description': 'Public @handle.'},
        'avatar_url': {'type': 'string', 'format': 'uri', 'nullable': True},
    },
}


class MyBlocksView(APIView):
    """GET /users/me/blocks/ — the users I've blocked (for self-management UI)."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        description=(
            'Users the caller has blocked (outbound blocks only — not people who '
            'blocked the caller). Unpaginated.'
        ),
        responses={200: {'type': 'object', 'properties': {
            'results': {'type': 'array', 'items': _PUBLIC_USER_SCHEMA},
        }}},
    )
    def get(self, request):
        from django.contrib.auth import get_user_model

        from follows.serializers import PublicUserSerializer
        User = get_user_model()
        blocked_ids = UserBlock.objects.filter(blocker=request.user).values_list('blocked_id', flat=True)
        blocked = User.objects.filter(pk__in=blocked_ids).select_related('profile').order_by('id')
        return Response({'results': PublicUserSerializer(blocked, many=True, context={'request': request}).data})


class UserAccountDeleteView(APIView):
    """DELETE /users/me/ — Re-authenticated hard delete of account (GDPR)."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        description=(
            'Irreversible hard delete of the caller\'s account, gated on re-auth. '
            'Accounts with a usable password must send `password`; OAuth accounts '
            '(no usable password) must instead send confirm="DELETE". Outstanding '
            'refresh tokens are blacklisted and uploaded media is purged.'
        ),
        request={'application/json': {
            'type': 'object',
            'properties': {
                'password': {'type': 'string', 'format': 'password',
                             'description': 'Required for password accounts.'},
                'confirm': {'type': 'string', 'enum': ['DELETE'],
                            'description': 'Required for OAuth / passwordless accounts.'},
            },
        }},
        responses={
            204: None,
            400: {'type': 'object', 'properties': {
                'password': {'type': 'array', 'items': {'type': 'string'}},
                'confirm': {'type': 'array', 'items': {'type': 'string'}},
            }},
        },
    )
    def delete(self, request):
        user = request.user
        # Re-authentication gate — must happen BEFORE any mutation
        if user.has_usable_password():
            password = (request.data or {}).get('password')
            if not password:
                return Response(
                    {'password': ['This field is required.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not user.check_password(password):
                return Response(
                    {'password': ['Incorrect password.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            # OAuth / unusable-password accounts require a typed confirmation
            if (request.data or {}).get('confirm') != 'DELETE':
                return Response(
                    {'confirm': ['Type DELETE to confirm account deletion.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Capture actor identity BEFORE deletion so the audit row has the hash
        from audit.services import record_audit
        from JokesForProject.observability.redaction import hash_email as _hash_email
        actor_id = user.pk
        actor_email_hash = _hash_email(user.email) if user.email else ''

        with transaction.atomic():
            # 1. Blacklist outstanding refresh tokens BEFORE user.delete()
            #    (OutstandingToken.user is SET_NULL; after delete the rows survive
            #    with user_id=NULL and filter(user=user) would miss them)
            if 'rest_framework_simplejwt.token_blacklist' in settings.INSTALLED_APPS:
                from rest_framework_simplejwt.token_blacklist.models import (
                    BlacklistedToken,
                    OutstandingToken,
                )
                for ot in OutstandingToken.objects.filter(user=user):
                    BlacklistedToken.objects.get_or_create(token=ot)

            # 2-3. Media + avatar lifecycle. Object storage is NOT transactional,
            #    so these deletes are DEFERRED to transaction.on_commit(): if any
            #    later step raises, the DB rolls back and the account survives —
            #    and the files must survive with it. Doing them inline destroyed
            #    the user's uploads on a failed erasure, leaving them with all
            #    their personal data and none of their content.
            #    The DB rows still go via the CASCADE on user.delete(); only the
            #    storage objects are removed after the commit succeeds.
            #    The asset ROWS are still deleted here, in-transaction: step 5
            #    below takes down media jokes left empty by that cascade
            #    (media__isnull=True), so deferring the row deletion too would
            #    silently stop emptied jokes from being removed.
            _files_to_purge = []
            for asset in MediaAsset.objects.filter(owner=user):
                _files_to_purge.extend(
                    ff for ff in (asset.file, asset.poster) if ff
                )
                asset.delete()  # row now; its file is purged after commit
            profile = UserProfile.objects.filter(user=user).first()
            if profile and profile.avatar:
                _files_to_purge.append(profile.avatar)

            def _purge_storage(field_files=_files_to_purge):
                import logging as _purge_logging
                _purge_log = _purge_logging.getLogger('jokesfor.audit')
                for field_file in field_files:
                    try:
                        field_file.delete(save=False)
                    except Exception:
                        # A missing/unreachable object must not leave the account
                        # half-deleted — the DB erasure has already committed.
                        _purge_log.warning(
                            'account_delete: storage purge failed',
                            extra={'file': getattr(field_file, 'name', '?')},
                        )

            transaction.on_commit(_purge_storage)

            # 4. Purge email records.
            #    EmailMessageLog.user is SET_NULL, so its rows SURVIVE user.delete()
            #    and MUST be purged explicitly. We match on the user FK OR the
            #    account email; email is immutable in this app (set only at
            #    registration, no change-email feature), so this covers every log.
            #    EmailVerification.user is CASCADE (user.delete() would remove it),
            #    but we purge it explicitly here for immediacy/clarity.
            EmailMessageLog.objects.filter(
                Q(user=user) | Q(to_email__iexact=user.email)
            ).delete()
            EmailVerification.objects.filter(user=user).delete()

            # 5. Media-format jokes are broken without their media (the payoff is the
            #    image); erasure wins over anonymized survival — remove them like a
            #    takedown. Text jokes keep the existing anonymized-survival policy.
            media_slugs = [
                slug for slug, rule in FORMAT_RULES.items()
                if 'media' in rule.get('required', [])
            ]
            Joke.all_objects.filter(
                creator=user, format__slug__in=media_slugs,
                media__isnull=True, is_removed=False,
            ).update(is_removed=True, removed_at=timezone.now())

            # 6. De-identify this user's audit trail BEFORE user.delete() tries to.
            #    AuditLog.actor is SET_NULL, so the cascade issues an UPDATE against
            #    audit_auditlog — which the model's append_only pgtrigger blocks,
            #    making erasure impossible for anyone who has ever produced an audit
            #    row (i.e. anyone who has logged in). The rows must SURVIVE (they are
            #    the compliance trail) but must stop pointing at a person;
            #    actor_email_hash is already stored so events stay correlatable.
            import pgtrigger

            from audit.models import AuditLog
            with pgtrigger.ignore('audit.AuditLog:append_only'):
                AuditLog.objects.filter(actor=user).update(actor=None)

            # 7. Cascade-delete the user (removes all FK=CASCADE rows)
            user.delete()

        # Record audit AFTER delete; actor=None (user gone), hash preserved
        record_audit(
            request, 'account_delete',
            outcome='success',
            actor=None,
            target_type='user',
            target_id=str(actor_id),
            metadata={'actor_email_hash': actor_email_hash},
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class DataExportView(APIView):
    """GET /users/me/data-export/ — Synchronous GDPR data export (zipped JSON)."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        description=(
            'GDPR data export. Responds with a ZIP attachment (NOT JSON) containing a '
            'single file, jokes-for-data-export.json, holding the export object: '
            'export_meta, account, profile, preferences, collections, saved_jokes, '
            'favorites, ratings, reactions, daily_jokes, views (capped at 5000), '
            'streak, streak_days, submissions, media_assets, reports_filed, blocks, '
            'achievements, vibes, pack_progress, mystery_rolls, share_events and '
            'email_logs, audience_events, analytics_consent, impressions, dwell_samples, '
            'watch_samples, analytics_retention, creator_library and community_memberships. Includes physically '
            'retained telemetry awaiting cleanup. Built synchronously in-request.'
        ),
        responses={(200, 'application/zip'): OpenApiTypes.BINARY},
    )
    def get(self, request):
        u = request.user
        data = {
            'export_meta': {
                'generated_at': timezone.now(),
                'format_version': 1,
                'note': "Full export of your JokesFor data. Other users' personal data is excluded.",
            },
            'account': {
                'id': u.id,
                'email': u.email,
                'username': u.username,
                'date_joined': u.date_joined,
                'last_login': u.last_login,
                'is_active': u.is_active,
            },
            'profile': [
                {
                    'display_name': p.display_name,
                    'handle': p.handle,
                    'bio': p.bio,
                    'avatar': p.avatar.name or '',
                    'is_premium': p.is_premium,
                    'public_profile': p.public_profile,
                    'show_activity': p.show_activity,
                    'share_analytics': p.share_analytics,
                    'theme': p.theme,
                    'created_at': p.created_at,
                }
                for p in UserProfile.objects.filter(user=u)
            ],
            'preferences': [
                {
                    'notification_enabled': pr.notification_enabled,
                    'notification_days': pr.notification_days,
                    'onboarding_completed': pr.onboarding_completed,
                    'preferred_tones': list(pr.preferred_tones.values_list('slug', flat=True)),
                    'preferred_contexts': list(pr.preferred_contexts.values_list('slug', flat=True)),
                }
                for pr in UserPreference.objects.filter(user=u)
            ],
            'collections': list(
                Collection.objects.filter(user=u).values('id', 'name', 'description', 'is_public', 'created_at')
            ),
            # Exclude removed jokes: a joke the user saved/favorited that was
            # later taken down must not leak its (another creator's) text back
            # through this export.
            'saved_jokes': [
                {
                    'joke_id': s.joke_id,
                    'joke_text': s.joke.text,
                    'collection': s.collection.name if s.collection else None,
                    'note': s.note,
                    'created_at': s.created_at,
                }
                for s in SavedJoke.objects.filter(live_joke_q('joke__'), user=u)
                .select_related('joke', 'collection')
            ],
            'favorites': [
                {
                    'joke_id': f.joke_id,
                    'joke_text': f.joke.text,
                    'created_at': f.created_at,
                }
                for f in Favorite.objects.filter(live_joke_q('joke__'), user=u)
                .select_related('joke')
            ],
            'ratings': list(
                JokeRating.objects.filter(user=u).values('joke_id', 'rating', 'created_at')
            ),
            'reactions': list(
                JokeReaction.objects.filter(user=u).values('joke_id', 'reaction', 'created_at')
            ),
            'daily_jokes': list(
                DailyJoke.objects.filter(user=u).values('joke_id', 'date', 'delivered_at')
            ),
            'views': list(
                JokeView.objects.filter(user=u)
                .values('joke_id', 'source', 'revealed_punchline', 'viewed_at')[:5000]
            ),
            'streak': list(
                Streak.objects.filter(user=u).values(
                    'current_count', 'longest_count', 'last_active_date',
                    'freeze_days_available', 'freezes_used_total',
                )
            ),
            'streak_days': list(
                StreakDay.objects.filter(user=u).values('date', 'status')
            ),
            'submissions': list(
                JokeSubmission.objects.filter(user=u).values(
                    'id', 'text', 'setup', 'punchline', 'status', 'created_at'
                )
            ),
            # Quarantined assets (of a taken-down joke) must NOT expose a
            # resolvable URL even to their owner — the quarantine path's
            # unguessability is the whole takedown model. Emit a status
            # marker and no URL for those; live assets keep their URL.
            'media_assets': [
                {
                    'id': str(asset.pk),
                    'kind': asset.kind,
                    'url': (
                        None if asset.quarantined_at
                        else (request.build_absolute_uri(asset.file.url) if asset.file else None)
                    ),
                    'status': 'quarantined' if asset.quarantined_at else 'active',
                    'created_at': asset.created_at.isoformat(),
                }
                for asset in MediaAsset.objects.filter(owner=u)
            ],
            'reports_filed': list(
                ContentReport.objects.filter(reporter=u).values(
                    'joke_id', 'reason', 'description', 'status', 'created_at'
                )
            ),
            'blocks': list(
                UserBlock.objects.filter(blocker=u).values('blocked_id', 'created_at')
            ),
            'achievements': list(
                UserAchievement.objects.filter(user=u).values(
                    'achievement__slug', 'achievement__title', 'unlocked_at'
                )
            ),
            'vibes': list(
                UserVibe.objects.filter(user=u).values('vibe__slug', 'weight', 'created_at')
            ),
            'pack_progress': list(
                JokePackProgress.objects.filter(user=u).values(
                    'pack__slug', 'last_read_entry', 'completed_at'
                )
            ),
            'mystery_rolls': list(
                MysteryBoxRoll.objects.filter(user=u).values(
                    'joke_id', 'source_vibe__slug', 'rolled_date'
                )
            ),
            'share_events': list(
                ShareEvent.objects.filter(user=u).values('joke_id', 'platform', 'created_at')
            ),
            'email_logs': list(
                EmailMessageLog.objects.filter(
                    Q(user=u) | Q(to_email__iexact=u.email)
                ).values('to_email', 'template_name', 'subject', 'status', 'created_at', 'sent_at')
            ),
        }
        from jokes.telemetry import export_analytics
        data.update(export_analytics(u))
        from creator_insights.library import export_creator_library
        data['creator_library'] = export_creator_library(u)
        from communities.services import export_memberships
        data['community_memberships'] = export_memberships(u)
        payload = json.dumps(data, cls=DjangoJSONEncoder, indent=2)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('jokes-for-data-export.json', payload)
        buf.seek(0)
        resp = HttpResponse(buf.getvalue(), content_type='application/zip')
        resp['Content-Disposition'] = 'attachment; filename="jokes-for-data-export.zip"'
        resp['Cache-Control'] = 'private, no-store'
        from audit.services import record_audit
        record_audit(request, 'data_export', outcome='success', actor=u)
        return resp


# =============================================================================
# Vibes (P2 of Pivot Plan)
# =============================================================================

class VibeViewSet(viewsets.ReadOnlyModelViewSet):
    """Catalog of curated vibes shown in the onboarding picker.

    Read-only — vibes are seeded by migration 0013 and edited by curators in
    Django admin.
    """
    queryset = Vibe.objects.filter(is_active=True)
    serializer_class = VibeSerializer
    lookup_field = 'slug'
    pagination_class = None  # 12 vibes; pagination would just add noise


class UserVibesView(APIView):
    """The current user's vibe selection — read with GET, replace with PUT.

    GET   /api/v1/users/me/vibes/  → list of {vibe, weight, created_at}
    PUT   /api/v1/users/me/vibes/  → body {"slugs": ["office","puns",…]}
                                      replaces selection atomically; 3-12 slugs
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        description="The caller's selected vibes, most recently chosen first. Unpaginated.",
        responses={200: UserVibeSerializer(many=True)},
    )
    def get(self, request):
        qs = (
            UserVibe.objects.filter(user=request.user)
            .select_related('vibe')
            .order_by('-created_at')
        )
        return Response(UserVibeSerializer(qs, many=True).data)

    @extend_schema(
        request=UserVibesUpdateSerializer,
        responses={200: UserVibeSerializer(many=True)},
        description='Replace the user\'s vibe selection. Body: {"slugs": [...]}.',
    )
    def put(self, request):
        serializer = UserVibesUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        slugs = serializer.validated_data['slugs']

        with transaction.atomic():
            UserVibe.objects.filter(user=request.user).delete()
            vibes = list(
                Vibe.objects.filter(slug__in=slugs, is_active=True)
                .prefetch_related('categories', 'themes')
            )
            UserVibe.objects.bulk_create(
                [UserVibe(user=request.user, vibe=v) for v in vibes]
            )

            # Project the selection onto the axes that actually drive serving.
            # A Vibe is a filter recipe over Format/Theme/Category, and
            # get_personalized_joke() reads preferred_tones/preferred_contexts —
            # which nothing used to populate, so picking vibes changed nothing
            # about what the reader was served. UserVibe alone is inert: it is
            # read by its own CRUD view and the admin, and by no serving path.
            pref, _ = UserPreference.objects.get_or_create(user=request.user)
            pref.preferred_tones.set({t for v in vibes for t in v.categories.all()})
            pref.preferred_contexts.set({c for v in vibes for c in v.themes.all()})

        qs = (
            UserVibe.objects.filter(user=request.user)
            .select_related('vibe')
            .order_by('-created_at')
        )
        return Response(UserVibeSerializer(qs, many=True).data)


# =============================================================================
# Mystery Box (P3 of Pivot Plan) — variable-reward pull from user's vibe pool
# =============================================================================

def _mystery_pool_for_user(user, allowed=frozenset({'tier_1'}), selectors=None):
    """Build the joke pool a user can be served from the Mystery Box.

    Strategy:
      1. Union of jokes matching every vibe the user picked (their "pool").
      2. If no vibes / empty pool → fall back to the global joke pool.
      3. Filter to allowed content tiers (serving lock).
      4. Exclude jokes already rolled today by this user (no same-day repeats).
      5. Exclude jokes the user has already saved (already in their library).

    Returns a 2-tuple `(queryset, source_vibe)`. `source_vibe` is one of the
    user's vibes (any) — for telemetry on the roll, not for filtering.
    """
    from django.utils import timezone
    today = timezone.now().date()

    user_vibes = list(
        Vibe.objects.filter(picked_by__user=user, is_active=True).distinct()
    )

    pool = Joke.objects.none()
    used_vibe = None
    if user_vibes:
        joke_ids = set()
        for v in user_vibes:
            joke_ids.update(filter_discovery(v.filter_jokes(), selectors).values_list('id', flat=True))
        if joke_ids:
            pool = Joke.objects.filter(id__in=joke_ids)
            used_vibe = user_vibes[0]
    if not pool.exists():
        pool = Joke.objects.all()
        used_vibe = None

    # Apply content-tier serving lock
    pool = filter_discovery(pool.filter(content_tier__in=allowed), selectors)

    # Moderation: exclude blocked users' jokes (removed already excluded by manager).
    hidden = hidden_user_ids(user)
    if hidden:
        pool = pool.exclude(creator_id__in=hidden)

    rolled_today = MysteryBoxRoll.objects.filter(
        user=user, rolled_date=today
    ).values_list('joke_id', flat=True)
    pool = pool.exclude(id__in=list(rolled_today))

    saved_ids = SavedJoke.objects.filter(user=user).values_list('joke_id', flat=True)
    pool = pool.exclude(id__in=list(saved_ids))

    return pool, used_vibe


class MysteryBoxStatusView(APIView):
    """Daily activity count; rolls have no subscription purchase quota."""
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: MysteryBoxStatusSerializer})
    def get(self, request):
        from django.utils import timezone
        used = MysteryBoxRoll.objects.filter(
            user=request.user, rolled_date=timezone.now().date()
        ).count()
        return Response({
            'rolls_used_today': used,
            'rolls_remaining_today': None,
            'max_per_day': None,
        })


class MysteryBoxRollView(APIView):
    """POST /api/v1/mystery-box/roll/ — pull one joke from the user's pool.

    Returns 404 if the eligible pool is exhausted, 200 with a joke otherwise.
    Ordinary DRF abuse throttling remains in effect; there is no paid daily cap.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=None,
        parameters=DISCOVERY_PARAMETERS,
        responses={
            200: MysteryBoxRollResponseSerializer,
            404: None,
            429: None,
        },
    )
    def post(self, request):
        from django.utils import timezone
        today = timezone.now().date()

        pool, source_vibe = _mystery_pool_for_user(
            request.user, allowed=allowed_tiers(request),
            selectors=discovery_selectors(request.query_params, request),
        )
        joke = pool.order_by('?').first()
        if joke is None:
            return Response(
                {'detail': 'No jokes available — your pool is exhausted for today.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        with transaction.atomic():
            MysteryBoxRoll.objects.create(
                user=request.user,
                joke=joke,
                source_vibe=source_vibe,
                rolled_date=today,
            )

        ctx = {'request': request, 'paywall_state': paywall_state(request)}
        return Response({
            'joke': JokeSerializer(joke, context=ctx).data,
            'rolls_remaining_today': None,
            'source_vibe': VibeSerializer(source_vibe).data if source_vibe else None,
        })


# =============================================================================
# Recently Viewed (P5 of Pivot Plan)
# =============================================================================

class RecentlyViewedView(APIView):
    """GET /api/v1/users/me/recently-viewed/?limit=20 — chronological view log.

    Powers "continue mid-sip" + Today's "what you've been laughing at" rail.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter(name='limit', type=int, description='Max rows (default 20, max 100)'),
        ],
        responses={200: JokeViewSerializer(many=True)},
    )
    def get(self, request):
        try:
            limit = min(int(request.query_params.get('limit', 20)), 100)
        except ValueError:
            limit = 20
        qs = (
            JokeView.objects.filter(
                live_joke_q('joke__'),  # taken-down/held jokes vanish (FK bypasses JokeManager)
                reader_language_q('joke__'),
                user=request.user,
                joke__content_tier__in=allowed_tiers(request),
            )
            .select_related(
                'joke', 'joke__format', 'joke__age_rating', 'joke__language', 'joke__origin_country',
            )
            .prefetch_related(
                'joke__tones', 'joke__context_tags', 'joke__culture_tags', 'joke__countries',
                'joke__media__asset',
            )
            .order_by('-viewed_at')[:limit]
        )
        ctx = {'request': request, 'paywall_state': paywall_state(request)}
        return Response(JokeViewSerializer(qs, many=True, context=ctx).data)


# =============================================================================
# Streak (P6 of Pivot Plan)
# =============================================================================

def _reconcile_streak(streak):
    """Lazy gap reconciliation on /streak/ read — handles the case where the
    user opens their streak page after multiple inactive days.

    Reuses the same _walk_gap helper used by the JokeView signal so behaviour
    stays consistent between read-path and write-path reconciliation.
    """
    from django.utils import timezone

    from .signals import _walk_gap

    if not streak.last_active_date:
        return

    # Refresh freezes if month rolled over
    current_month = timezone.now().strftime('%Y-%m')
    if streak.last_freeze_refresh_month != current_month:
        streak.freeze_days_available = Streak.FREEZES_PER_MONTH
        streak.last_freeze_refresh_month = current_month

    today = timezone.now().date()
    _walk_gap(streak, today)
    streak.save()


class StreakView(APIView):
    """GET /api/v1/users/me/streak/  → reconciled streak state + 14-day grid + risk flag.
    POST /api/v1/users/me/streak/freeze/        → manually use a freeze (vacation mode).
    POST /api/v1/users/me/streak/freeze/remove/ → undo today's accidental freeze.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: StreakSerializer})
    def get(self, request):
        streak, _ = Streak.objects.get_or_create(user=request.user)
        _reconcile_streak(streak)
        return Response(StreakSerializer(streak).data)


class StreakFreezeView(APIView):
    """Manual freeze for today — vacation-mode override."""
    permission_classes = [IsAuthenticated]

    @extend_schema(
        description=(
            "Spend one freeze day on today so the streak survives a missed read. "
            'Takes no request body. Returns the updated streak. 400 when no freeze '
            'days remain this month, or when today already counts as read.'
        ),
        request=None,
        responses={
            200: StreakSerializer,
            400: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        },
    )
    def post(self, request):
        from django.utils import timezone
        streak, _ = Streak.objects.get_or_create(user=request.user)
        if streak.freeze_days_available <= 0:
            return Response(
                {'detail': 'No freeze days available this month.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        today = timezone.now().date()
        existing = StreakDay.objects.filter(user=request.user, date=today).first()
        if existing and existing.status == StreakDay.STATUS_READ:
            return Response(
                {'detail': 'Already counted today — no need to freeze.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        with transaction.atomic():
            StreakDay.objects.update_or_create(
                user=request.user, date=today,
                defaults={'status': StreakDay.STATUS_FROZEN},
            )
            streak.freeze_days_available -= 1
            streak.freezes_used_total += 1
            streak.last_active_date = today  # frozen days count for continuity
            streak.save()
        return Response(StreakSerializer(streak).data)


class StreakFreezeRemoveView(APIView):
    """Undo a freeze used today."""
    permission_classes = [IsAuthenticated]

    @extend_schema(
        description=(
            "Undo today's freeze and hand the freeze day back. Takes no request body. "
            'Returns the updated streak. 400 when today was not frozen.'
        ),
        request=None,
        responses={
            200: StreakSerializer,
            400: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        },
    )
    def post(self, request):
        from django.utils import timezone
        today = timezone.now().date()
        streak, _ = Streak.objects.get_or_create(user=request.user)
        existing = StreakDay.objects.filter(
            user=request.user, date=today, status=StreakDay.STATUS_FROZEN
        ).first()
        if not existing:
            return Response(
                {'detail': "No freeze to remove for today."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        with transaction.atomic():
            existing.delete()
            streak.freeze_days_available += 1
            streak.freezes_used_total = max(0, streak.freezes_used_total - 1)
            streak.save()
        return Response(StreakSerializer(streak).data)


# =============================================================================
# Joke Packs (P7 of Pivot Plan)
# =============================================================================

class JokePackViewSet(viewsets.ReadOnlyModelViewSet):
    """Editor-curated joke packs.

    - GET /api/v1/packs/                  → published packs (paginated)
    - GET /api/v1/packs/{slug}/           → pack with embedded ordered jokes
    - GET /api/v1/packs/featured/         → single featured pack (Weekly Special)
    """
    lookup_field = 'slug'
    permission_classes = [AllowAny]

    def get_queryset(self):
        from django.utils import timezone
        now = timezone.now()
        qs = JokePack.objects.filter(is_published=True)
        # Honor publish/expire windows
        qs = qs.filter(
            Q(publish_at__isnull=True) | Q(publish_at__lte=now)
        ).filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=now)
        )
        # A pack whose jokes are all in a switched-off language is hidden; the
        # detail serializer drops such entries from mixed packs (discovery_pool).
        qs = without_switched_off_language_packs(qs)
        if any(discovery_selectors(self.request.query_params).values()):
            qs = qs.filter(
                entries__joke_id__in=discovery_pool(self.request, default_language=False).values('pk'),
            ).distinct()
        return qs.prefetch_related('entries')

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return JokePackDetailSerializer
        return JokePackListSerializer

    def get_serializer_context(self):
        """Inject the paywall decision so embedded pack jokes lock/strip too."""
        ctx = super().get_serializer_context()
        ctx['paywall_state'] = paywall_state(self.request)
        return ctx

    @extend_schema(
        description='The currently featured pack (the Today screen Weekly Special).',
        parameters=DISCOVERY_PARAMETERS,
        responses={200: JokePackDetailSerializer, 404: None},
    )
    @action(detail=False, methods=['get'])
    def featured(self, request):
        """GET /api/v1/packs/featured/ — currently featured pack."""
        pack = self.get_queryset().filter(is_featured=True).first()
        if pack is None:
            return Response(
                {'detail': 'No featured pack at the moment.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        ctx = {'request': request, 'paywall_state': paywall_state(request)}
        return Response(JokePackDetailSerializer(pack, context=ctx).data)


class JokePackProgressView(APIView):
    """Record progress through a pack and resume later.

    POST /api/v1/packs/{slug}/progress/  body: { "entry_order": N }
                                         marks user at entry N (0 = restart)
                                         If N >= last entry's order → mark complete
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        description=(
            'Record how far the caller has read into a published pack. Sending an '
            'entry_order at or past the last entry marks the pack complete; sending a '
            'lower one un-completes it. 0 restarts.'
        ),
        request=JokePackProgressUpdateSerializer,
        responses={
            200: {'type': 'object', 'properties': {
                'last_read_entry': {'type': 'integer'},
                'completed_at': {'type': 'string', 'format': 'date-time', 'nullable': True},
                'is_complete': {'type': 'boolean'},
            }},
            400: {'type': 'object', 'properties': {
                'entry_order': {'type': 'array', 'items': {'type': 'string'}},
            }},
            404: {'type': 'object', 'properties': {'detail': {'type': 'string'}}},
        },
    )
    def post(self, request, slug):
        pack = get_object_or_404(JokePack, slug=slug, is_published=True)
        ser = JokePackProgressUpdateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        entry_order = ser.validated_data['entry_order']

        max_order = pack.entries.aggregate(m=Max('order'))['m'] or 0

        with transaction.atomic():
            progress, _ = JokePackProgress.objects.get_or_create(
                user=request.user, pack=pack
            )
            progress.last_read_entry = entry_order
            if entry_order >= max_order and max_order > 0:
                from django.utils import timezone
                progress.completed_at = progress.completed_at or timezone.now()
            else:
                progress.completed_at = None  # un-complete if user goes back
            progress.save()

        return Response({
            'last_read_entry': progress.last_read_entry,
            'completed_at': progress.completed_at,
            'is_complete': progress.completed_at is not None,
        })


class JokePackInProgressView(APIView):
    """GET /api/v1/users/me/packs/in-progress/ — packs the user has started but not finished."""
    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses={200: JokePackListSerializer(many=True)}, parameters=DISCOVERY_PARAMETERS,
    )
    def get(self, request):
        progress_qs = (
            JokePackProgress.objects
            .filter(user=request.user, completed_at__isnull=True, last_read_entry__gt=0)
            .select_related('pack')
            .order_by('-updated_at')
        )
        if any(discovery_selectors(request.query_params).values()):
            progress_qs = progress_qs.filter(
                pack__entries__joke_id__in=discovery_pool(request, default_language=False).values('pk'),
            ).distinct()
        packs = [p.pack for p in progress_qs if p.pack.is_published]
        return Response(
            JokePackListSerializer(packs, many=True, context={'request': request}).data
        )


# =============================================================================
# Daily Ritual Status (P8 of Pivot Plan)
# =============================================================================

class DailyRitualStatusView(APIView):
    """GET /api/v1/users/me/today-status/ — flags for the Today surface.

    Replaces the 9 AM daily push: frontend polls this and renders "Today's
    joke is ready" when daily_joke_due is true. Cloud Run-friendly (no cron).
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        description='Per-user surface flags computed on demand.',
        responses={200: {'type': 'object', 'properties': {
            'daily_joke_due': {'type': 'boolean'},
            'has_read_today': {'type': 'boolean'},
            'today_is_a_notification_day': {'type': 'boolean'},
            'now_past_notification_time': {'type': 'boolean'},
        }}},
    )
    def get(self, request):
        from django.utils import timezone

        from .models import UserPreference

        now = timezone.now()
        today = now.date()
        weekday = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'][today.weekday()]

        pref, _ = UserPreference.objects.get_or_create(user=request.user)

        # Has the user read today? (via JokeView)
        has_read_today = JokeView.objects.filter(
            user=request.user, viewed_date=today
        ).exists()

        days = pref.notification_days or []
        today_is_day = (weekday in days) if days else True
        notification_time = pref.notification_time
        now_past = (
            notification_time is None
            or now.time() >= notification_time
        )

        # daily_joke_due: it's a notification day, we're past the time, user
        # hasn't read yet, and they have notifications enabled (or no
        # preference set yet — default to showing the surface).
        daily_joke_due = (
            today_is_day
            and now_past
            and not has_read_today
            and (pref.notification_enabled or not pref.notification_time)
        )

        return Response({
            'daily_joke_due': daily_joke_due,
            'has_read_today': has_read_today,
            'today_is_a_notification_day': today_is_day,
            'now_past_notification_time': now_past,
        })


# =============================================================================
# Insights (P9 of Pivot Plan) — taste profile, tomorrow teaser, issue numbering
# =============================================================================

LAUNCH_DATE_FOR_ISSUE_NUMBERING = None  # lazily computed in helper


def _issue_label_for(date_obj):
    """Newspaper-style issue label like 'Vol. I · No. 042'.

    Issue 1 = the day the first DailyJoke ever existed (or today if none yet).
    Volume rolls over every 365 issues.
    """
    from .models import DailyJoke
    earliest = DailyJoke.objects.aggregate(min_date=Min('date'))['min_date']
    if earliest is None:
        earliest = date_obj
    days_since = (date_obj - earliest).days
    issue = days_since + 1
    volume_index = (issue - 1) // 365 + 1
    issue_in_volume = ((issue - 1) % 365) + 1
    roman = ['I', 'II', 'III', 'IV', 'V', 'VI', 'VII', 'VIII', 'IX', 'X']
    vol_str = roman[volume_index - 1] if volume_index <= len(roman) else str(volume_index)
    return f"Vol. {vol_str} · No. {issue_in_volume:03d}"


def _select_daily_joke_for(user, target_date, allowed=frozenset({'tier_1'})):
    """Lazy selection of a DailyJoke for the user on target_date — generates
    the row if it doesn't exist yet (replaces the Celery beat task)."""
    from .models import DailyJoke
    existing = DailyJoke.objects.filter(user=user, date=target_date).first()
    if existing:
        return existing
    # Pick a joke (favor user's vibes, fall back to global — both filtered by allowed tiers)
    pool, _ = _mystery_pool_for_user(user, allowed=allowed)
    joke = pool.order_by('?').first() or Joke.objects.filter(
        content_tier__in=allowed
    ).order_by('?').first()
    if joke is None:
        return None
    daily, _ = DailyJoke.objects.get_or_create(
        user=user, date=target_date, defaults={'joke': joke}
    )
    return daily


class TasteProfileView(APIView):
    """GET /api/v1/users/me/taste-profile/ — derived analytics from JokeView,
    SavedJoke, JokeReaction. No new model, no caching (small scale)."""
    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter(name='period', type=str, description='Window: month (default) | week | all'),
        ],
        responses={200: {'type': 'object'}},
    )
    def get(self, request):
        from datetime import timedelta

        from django.utils import timezone

        period = request.query_params.get('period', 'month')
        if period == 'week':
            since = timezone.now().date() - timedelta(days=6)
        elif period == 'all':
            since = None
        else:
            period = 'month'
            since = timezone.now().date() - timedelta(days=29)

        view_qs = JokeView.objects.filter(live_joke_q('joke__'), user=request.user)
        save_qs = visible_saved_jokes(request)
        if since:
            view_qs = view_qs.filter(viewed_date__gte=since)
            save_qs = save_qs.filter(created_at__date__gte=since)

        jokes_read = view_qs.values('joke').distinct().count()
        jokes_saved = save_qs.count()

        # Peak read hour
        peak = (
            view_qs.annotate(h=ExtractHour('viewed_at'))
            .values('h').annotate(n=Count('id')).order_by('-n').first()
        )
        peak_hour = peak['h'] if peak else None

        # Top vibe (by user's selected ones, ordered by recency for now;
        # could later weight by view frequency per recipe)
        top_vibe_qs = UserVibe.objects.filter(user=request.user).select_related('vibe').order_by('-created_at')[:1]
        top_vibe = VibeSerializer(top_vibe_qs[0].vibe).data if top_vibe_qs else None

        # Top themes / categories / formats from viewed jokes
        top_themes = list(
            view_qs.values('joke__context_tags__name')
            .exclude(joke__context_tags__name__isnull=True)
            .annotate(c=Count('id')).order_by('-c')[:8]
        )
        top_categories = list(
            view_qs.values('joke__tones__name')
            .exclude(joke__tones__name__isnull=True)
            .annotate(c=Count('id')).order_by('-c')[:8]
        )
        top_formats = list(
            view_qs.values('joke__format__name')
            .exclude(joke__format__name__isnull=True)
            .annotate(c=Count('id')).order_by('-c')[:5]
        )

        # 28-day sparkline of daily read counts
        today = timezone.now().date()
        start = today - timedelta(days=27)
        daily_counts = (
            view_qs.filter(viewed_date__gte=start)
            .values('viewed_date').annotate(c=Count('id'))
        )
        sparkline_map = {row['viewed_date']: row['c'] for row in daily_counts}
        daily_reads_28d = [sparkline_map.get(start + timedelta(days=i), 0) for i in range(28)]

        return Response({
            'period': period,
            'jokes_read': jokes_read,
            'jokes_saved': jokes_saved,
            'peak_read_hour': peak_hour,
            'top_vibe': top_vibe,
            'top_themes': [{'label': r['joke__context_tags__name'], 'count': r['c']} for r in top_themes],
            'top_categories': [{'label': r['joke__tones__name'], 'count': r['c']} for r in top_categories],
            'top_formats': [{'label': r['joke__format__name'], 'count': r['c']} for r in top_formats],
            'daily_reads_28d': daily_reads_28d,
        })


class TelemetryIngestView(APIView):
    """Bulk audience telemetry with versioned retries and legacy compatibility.

    Version 2 requires event/session UUIDs, web/ios platform and an aware
    occurrence time. Consent is established at receipt, not inferred backward.
    Only currently opted-in adults and currently accessible content contribute.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        description=(
            'Optional audience telemetry for consenting adults only. Ineligible '
            'accounts receive accepted=0. Processes the first 50 events; malformed '
            'or inaccessible content events are skipped. Watch requires audio/video. '
            'Missing completion percentages remain unknown. Version 2 requires '
            'schema_version, event_id, session_id, platform and occurred_at. Occurrence '
            'must be timezone-aware and within 24 hours before or 5 minutes after receipt. '
            'Exact normalized retries count as duplicates; conflicting retries are rejected. '
            'Partial versioned envelopes are rejected. Unversioned legacy events remain supported.'
        ),
        request={
            'application/json': {
                'type': 'object',
                'properties': {
                    'events': {
                        'type': 'array',
                        'items': {
                            'type': 'object',
                            'properties': {
                                'schema_version': {'type': 'integer', 'enum': [2]},
                                'event_id': {'type': 'string', 'format': 'uuid'},
                                'session_id': {'type': 'string', 'format': 'uuid'},
                                'platform': {'type': 'string', 'enum': ['web', 'ios']},
                                'occurred_at': {'type': 'string', 'format': 'date-time'},
                                'content_version': {'type': 'integer', 'nullable': True, 'enum': [None], 'description': 'Must be absent or null; publication versions are not established yet.'},
                                'joke': {'type': 'integer'},
                                'type': {'type': 'string', 'enum': ['impression', 'reveal', 'dwell', 'watch']},
                                'value': {'type': 'integer', 'description': 'dwell milliseconds (dwell events only)'},
                                'scroll_pct': {'type': 'integer', 'description': '0-100 read-through depth (optional, dwell events only)'},
                                'watch_ms': {'type': 'integer', 'description': 'watch milliseconds (watch events only)'},
                                'watch_pct': {'type': 'integer', 'description': '0-100 watch-through depth (optional, watch events only)'},
                                'source': {'type': 'string', 'enum': sorted(
                                    set(dict(JokeImpression.SOURCE_CHOICES)) | set(dict(JokeView.SOURCE_CHOICES))
                                )},
                            },
                        },
                    },
                },
            }
        },
        responses={202: {'type': 'object', 'properties': {
            'accepted': {'type': 'integer'}, 'duplicates': {'type': 'integer'},
            'rejected': {'type': 'integer'},
        }}},
    )
    def post(self, request):
        from jokes.telemetry import ingest_events
        return Response(ingest_events(request), status=status.HTTP_202_ACCEPTED)
