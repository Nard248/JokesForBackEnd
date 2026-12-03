"""
Serializers for the Jokes API.

Provides serializers for all 8 models:
- Lookup serializers: Format, AgeRating, Tone, ContextTag, Language, CultureTag, Source
- JokeSerializer: Nested detail view with all related models
- JokeListSerializer: Compact list view with slugs only
"""
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import NotFound

from jokes.content_languages import (
    default_content_language,
    international_enabled,
    reader_language_q,
)
from jokes.provenance import is_ai_generated
from jokes.submission_rules import FORMAT_RULES, validate_draft_lengths, validate_per_format

from .identity import public_display_name, public_handle
from .managers import live_joke_q
from .models import (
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
    JokePack,
    JokeRating,
    JokeSubmission,
    JokeSubmissionMedia,
    JokeView,
    Language,
    MediaAsset,
    SavedJoke,
    ShareEvent,
    Source,
    Streak,
    StreakDay,
    Tone,
    UserPreference,
    UserVibe,
    Vibe,
)

# 14-day appeal window (spec value, verbatim). Shared by the create
# serializer's window checks for both takedown and rejection appeals.
APPEAL_WINDOW = timedelta(days=14)

# Duplicate-pending-appeal messages, shared between AppealCreateSerializer's
# validate() check-then-act pre-check AND the create() IntegrityError handler
# (the DB's partial unique index is the real guard — two concurrent requests
# can both pass validate() before either commits, so the message must match
# whichever path actually catches it).
DUPLICATE_JOKE_APPEAL_MSG = 'An appeal is already pending for this joke.'
DUPLICATE_SUBMISSION_APPEAL_MSG = 'An appeal is already pending for this submission.'

# Cultural fields blanked while fewer than two content languages are enabled
# (English-only MVP, D-01). The keys stay in the payload so the contract does
# not change; only their values go empty.
CULTURAL_FIELD_BLANKS = (
    ('cultural_note', None),
    ('origin_country', None),
    ('countries', []),
    ('culture_tags', []),
)


def blank_cultural_fields(data):
    """Empty the country/culture fields of a serialized joke when the
    international switch is off. Only keys already present are touched."""
    if international_enabled():
        return data
    for key, empty in CULTURAL_FIELD_BLANKS:
        if key in data:
            data[key] = list(empty) if isinstance(empty, list) else empty
    return data


# =============================================================================
# Lookup Model Serializers
# =============================================================================

class FormatSerializer(serializers.ModelSerializer):
    """Serializer for joke format with creator-editor schema disclosure."""

    required_fields = serializers.SerializerMethodField()
    forbidden_fields = serializers.SerializerMethodField()
    constraints = serializers.SerializerMethodField()

    class Meta:
        model = Format
        fields = [
            'id', 'name', 'slug', 'description',
            'required_fields', 'forbidden_fields', 'constraints',
        ]

    def _rule(self, obj):
        return FORMAT_RULES.get(obj.slug, {})

    def get_required_fields(self, obj) -> list[str]:
        return list(self._rule(obj).get('required', []))

    def get_forbidden_fields(self, obj) -> list[str]:
        return list(self._rule(obj).get('forbidden', []))

    def get_constraints(self, obj) -> dict:
        return dict(self._rule(obj).get('constraints', {}))


class AgeRatingSerializer(serializers.ModelSerializer):
    """Serializer for age rating with minimum age."""

    class Meta:
        model = AgeRating
        fields = ['id', 'name', 'slug', 'description', 'min_age']


class ToneSerializer(serializers.ModelSerializer):
    """Serializer for humor tone (clean, dark, dad-jokes, etc.)."""

    class Meta:
        model = Tone
        fields = ['id', 'name', 'slug', 'description']


class ContextTagSerializer(serializers.ModelSerializer):
    """Serializer for context/situation tags."""

    class Meta:
        model = ContextTag
        fields = ['id', 'name', 'slug', 'description']


class LanguageSerializer(serializers.ModelSerializer):
    """Serializer for language (ISO 639-1 code)."""

    class Meta:
        model = Language
        fields = ['id', 'code', 'name', 'native_name']


class CountrySerializer(serializers.ModelSerializer):
    class Meta:
        model = Country
        fields = ['id', 'code', 'name', 'native_name']


class OriginCountrySerializer(serializers.ModelSerializer):
    """A joke's country of origin (nationality): ``{code, name, native_name}``."""

    class Meta:
        model = Country
        fields = ['code', 'name', 'native_name']


class CultureTagSerializer(serializers.ModelSerializer):
    """Serializer for cultural context tags."""

    class Meta:
        model = CultureTag
        fields = ['id', 'name', 'slug', 'description', 'native_name']


# Schema-only shapes for GET /discovery-locales/ (built by discovery.locale_catalog).
class DiscoveryLanguageSerializer(serializers.Serializer):
    code = serializers.CharField()
    name = serializers.CharField()
    native_name = serializers.CharField(allow_blank=True)


class DiscoveryCountrySerializer(DiscoveryLanguageSerializer):
    language_codes = serializers.ListField(child=serializers.CharField())


class DiscoveryCultureSerializer(serializers.Serializer):
    slug = serializers.CharField()
    name = serializers.CharField()
    native_name = serializers.CharField(allow_blank=True)
    description = serializers.CharField(allow_blank=True)
    language_codes = serializers.ListField(child=serializers.CharField())
    country_codes = serializers.ListField(child=serializers.CharField())


class DiscoveryCollectionSerializer(serializers.Serializer):
    locale = serializers.CharField(help_text='language-COUNTRY, e.g. es-ES')
    language = serializers.CharField()
    country = serializers.CharField()
    culture = serializers.CharField()
    label = serializers.CharField()
    joke_count = serializers.IntegerField(help_text='Jokes visible to this viewer in the exact triple.')


class DiscoveryLocalesResponseSerializer(serializers.Serializer):
    languages = DiscoveryLanguageSerializer(many=True)
    countries = DiscoveryCountrySerializer(many=True)
    cultures = DiscoveryCultureSerializer(many=True)
    collections = DiscoveryCollectionSerializer(many=True)


class SourceSerializer(serializers.ModelSerializer):
    """Serializer for joke source attribution."""

    class Meta:
        model = Source
        fields = ['id', 'name', 'url', 'description']


class MediaAssetSerializer(serializers.ModelSerializer):
    """Read shape for an uploaded media asset (upload response + attachments)."""

    url = serializers.SerializerMethodField()
    poster_url = serializers.SerializerMethodField()

    class Meta:
        model = MediaAsset
        fields = [
            'id', 'kind', 'url', 'poster_url',
            'width', 'height', 'duration_ms', 'is_gif', 'created_at',
        ]

    def _absolute(self, field_file):
        if not field_file:
            return None
        request = self.context.get('request')
        return request.build_absolute_uri(field_file.url) if request else field_file.url

    def get_url(self, obj) -> str | None:
        return self._absolute(obj.file)

    def get_poster_url(self, obj) -> str | None:
        return self._absolute(obj.poster)


# =============================================================================
# Joke Serializers
# =============================================================================

# Formats where the joke IS the ``text`` field (no separate setup teaser): the
# whole card blurs when locked by the paywall. Derived from the canonical
# per-format schema so it stays in sync (oneliner / story / observ).
TEXT_ONLY_FORMATS = frozenset(
    slug for slug, rule in FORMAT_RULES.items()
    if rule.get('required') == ['text']
)


class JokeCreatorSerializer(serializers.Serializer):
    """Public identity of a joke's attributed creator (schema only).

    Built from ``jokes/identity.py`` so it can never carry an email address.
    """

    id = serializers.IntegerField()
    name = serializers.CharField()
    username = serializers.CharField()


class JokeSerializer(serializers.ModelSerializer):
    """
    Full joke serializer with nested related models.

    Use for detail views where complete information is needed.
    Excludes search_vector (internal only).
    """

    # Nested serializers for related models (read_only)
    format = FormatSerializer(read_only=True)
    age_rating = AgeRatingSerializer(read_only=True)
    language = LanguageSerializer(read_only=True)
    source = SourceSerializer(read_only=True, allow_null=True)
    tones = ToneSerializer(many=True, read_only=True)
    context_tags = ContextTagSerializer(many=True, read_only=True)
    culture_tags = CultureTagSerializer(many=True, read_only=True)
    countries = CountrySerializer(many=True, read_only=True)
    # Where the joke comes from (nationality); null when unknown. Not a
    # country the joke is about -- those are in `countries`.
    origin_country = OriginCountrySerializer(read_only=True, allow_null=True)

    # New design vocabulary aliases (P1 of Pivot Plan).
    # `themes` mirrors `context_tags`; `categories` mirrors `tones`. Both old and
    # new names ship in the response so the frontend can migrate at its own pace.
    themes = ContextTagSerializer(source='context_tags', many=True, read_only=True)
    categories = ToneSerializer(source='tones', many=True, read_only=True)

    # Share card URL
    share_image_url = serializers.SerializerMethodField()

    # Freemium paywall: True when this joke's payoff is withheld for this
    # request (free user over the daily read cap, joke not yet opened today).
    is_locked = serializers.SerializerMethodField()

    # Media attachments (Wave 1). Locked jokes get dimensions only.
    media = serializers.SerializerMethodField()

    # Always-present preview. See get_teaser.
    teaser = serializers.SerializerMethodField()

    # Attributed creator's public identity; null for curated/legacy jokes.
    # Lets a reader block the author of a joke (App Review 1.2). Not payoff,
    # so the paywall strip in to_representation leaves it alone.
    creator = serializers.SerializerMethodField()

    # Derived AI-authorship label (D-18): ai_screened, or the "AI Generated"
    # source. Additive; clients fall back to editorial_status when absent.
    ai_generated = serializers.SerializerMethodField()

    # The paywall nulls all three of these in `to_representation` whenever a
    # joke's payoff is withheld. Without these declarations the schema inherits
    # the model's non-nullable types and advertises a contract the API breaks on
    # every locked joke — which for a typed client is not an inaccuracy but a
    # decode crash that takes the whole page down with it. `JokeViewSet` is
    # read-only and every nested use is `read_only=True`, so `allow_null` widens
    # only the advertised schema, never runtime validation.
    text = serializers.CharField(allow_null=True, allow_blank=True, required=False)
    punchline = serializers.CharField(allow_null=True, allow_blank=True, required=False)
    cultural_note = serializers.CharField(allow_null=True, allow_blank=True, required=False)

    class Meta:
        model = Joke
        fields = [
            'id',
            'text',
            'setup',
            'punchline',
            'lines',        # P10: knock-knock dialogue (null for other formats)
            'teaser',       # always-safe preview; never the payoff
            'media',
            'format',
            'age_rating',
            'language',
            'source',
            'tones',
            'context_tags',
            'themes',       # alias of context_tags
            'categories',   # alias of tones
            'culture_tags', 'countries', 'origin_country', 'cultural_note', 'editorial_status',
            'ai_generated',
            'share_image_url',
            'is_locked',
            'creator',
            'created_at',
            'updated_at',
        ]
        # Explicitly exclude search_vector

    def get_share_image_url(self, obj):
        """Return absolute URL for share image if it exists.

        Removed jokes get None unconditionally (defense-in-depth, symmetric
        with get_media's removed-joke guard): Joke.save()/regenerate_share_image()
        now refuse to (re)generate a removed joke's card, but a partial
        takedown failure (share_image.delete() raised) can leave the field
        intentionally still pointing at a file that may still exist -- this
        closes that state off at the serializer regardless."""
        if obj.is_removed:
            return None
        if obj.share_image:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.share_image.url)
            return obj.share_image.url
        return None

    def _is_locked(self, obj) -> bool:
        """Resolve lock state from the once-per-request paywall_state context.

        Locked iff a free user is over their daily read cap AND this joke was
        not already opened today. The daily editorial joke is exempt simply by
        never having paywall_state injected into its serving path.
        """
        state = self.context.get('paywall_state')
        if state is None or not state.over:
            return False
        return obj.id not in state.consumed_ids

    def get_is_locked(self, obj) -> bool:
        return self._is_locked(obj)

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_ai_generated(self, obj):
        return is_ai_generated(obj)

    def get_media(self, obj) -> list[dict]:
        """Media attachments in position order. LOCKED jokes get dimensions
        only — URLs are withheld SERVER-SIDE (spec §6.2): a client-side blur
        over a real URL would still download the payoff.

        Removed jokes get [] unconditionally (defense-in-depth): after the
        quarantine rework their JokeMedia links survive takedown, so any
        serving path that misses an is_removed filter would otherwise emit
        quarantine-path URLs."""
        if obj.is_removed:
            return []
        links = list(obj.media.all())
        if not links:
            return []
        if self._is_locked(obj):
            return [
                {'kind': l.asset.kind, 'width': l.asset.width, 'height': l.asset.height}
                for l in links
            ]
        serializer = MediaAssetSerializer(context=self.context)
        return [
            {
                'kind': l.asset.kind,
                'url': serializer._absolute(l.asset.file),
                'poster_url': serializer._absolute(l.asset.poster),
                'width': l.asset.width,
                'height': l.asset.height,
                'duration_ms': l.asset.duration_ms,
                'is_gif': l.asset.is_gif,
            }
            for l in links
        ]

    @extend_schema_field(JokeCreatorSerializer(allow_null=True))
    def get_creator(self, obj):
        """``{id, name, username}`` from the public identity helpers (chosen
        display name / @handle, else opaque ``user_<pk>``) -- never email."""
        if obj.creator_id is None:
            return None
        user = obj.creator
        return {
            'id': user.pk,
            'name': public_display_name(user),
            'username': public_handle(user),
        }

    @extend_schema_field(serializers.CharField(allow_blank=True))
    def get_teaser(self, obj):
        """A preview that is always present and never the payoff.

        Closing a hole left by the F-021 paywall fix. Withholding ``text`` was
        correct — a published two-part joke carries a denormalized
        "<setup> <punchline>", so anything less leaked the payoff. But the
        assumption that ``setup`` survives as the teaser holds only for two-part
        formats. A one-liner keeps its whole joke in ``text`` with an empty
        ``setup``, so a locked one arrived with nothing displayable at all, and
        one-liners are roughly 40% of the catalogue.

        Rules:
          - a real ``setup`` is already a teaser by construction — use it whole
          - otherwise take an opening fragment of the body, never the ending

        The fragment is a little over half the words, capped at eight and never
        the final one, so the payoff cannot fall inside it. This is a *preview*,
        not a redaction: it is meant to make the joke worth unlocking, which an
        empty card conspicuously fails to do.
        """
        if obj.setup:
            return obj.setup

        body = obj.text or ''
        if not body and obj.lines:
            body = obj.lines[0] if obj.lines else ''
        if not body:
            return ''

        words = body.split()
        if len(words) <= 3:
            # Too short to preview without giving it away. The format badge and
            # the unlock CTA carry the card instead.
            return ''

        take = min(8, max(3, (len(words) * 55) // 100))
        take = min(take, len(words) - 1)   # never the last word
        return ' '.join(words[:take]) + '\u2026'

    def to_representation(self, obj):
        """Strip the payoff SERVER-SIDE when locked — the ONLY place fields are
        withheld, so every serving path inherits it via context.

        Null ``punchline``, ``lines`` AND ``text``. ``text`` is withheld
        unconditionally, not just for text-only formats: a published two-part
        joke carries a denormalized ``text`` of "<setup> <punchline>" (the
        submission pipeline backfills it), so keying the strip on the format
        slug shipped the payoff to every locked reader of a setup/anti/
        short-story joke. ``setup`` (the teaser for two-part jokes) is always
        kept, and the client composes the locked card from it.
        """
        data = super().to_representation(obj)
        if self._is_locked(obj):
            data['punchline'] = None
            data['lines'] = None
            data['text'] = None
            data['cultural_note'] = None
        return blank_cultural_fields(data)


class JokeListSerializer(serializers.ModelSerializer):
    """
    Compact joke serializer for list views.

    Shows truncated text and slugs only for related models.
    Optimized for bandwidth when displaying many jokes.
    """

    # Truncated text via SerializerMethodField
    text = serializers.SerializerMethodField()

    # Slug-only representations for FK relations
    format = serializers.SlugRelatedField(slug_field='slug', read_only=True)
    age_rating = serializers.SlugRelatedField(slug_field='slug', read_only=True)

    # Card badges, same shapes as JokeSerializer: content language, where the
    # joke comes from, and whether it is AI-authored (ai_generated).
    language = LanguageSerializer(read_only=True)
    origin_country = OriginCountrySerializer(read_only=True, allow_null=True)

    # Slug list for M2M relations
    tones = serializers.SlugRelatedField(
        slug_field='slug',
        many=True,
        read_only=True
    )
    # New design vocabulary alias (P1 of Pivot Plan)
    categories = serializers.SlugRelatedField(
        source='tones',
        slug_field='slug',
        many=True,
        read_only=True,
    )

    # Share card URL
    share_image_url = serializers.SerializerMethodField()

    # Media attachments (Wave 1). Dims-only ALWAYS — see get_media().
    media = serializers.SerializerMethodField()

    # Derived AI-authorship label (D-18), same rule as JokeSerializer.
    ai_generated = serializers.SerializerMethodField()

    class Meta:
        model = Joke
        fields = [
            'id',
            'text',
            'format',
            'age_rating',
            'tones',
            'categories',   # alias of tones
            'language',
            'origin_country',
            'editorial_status',
            'ai_generated',
            'share_image_url',
            'media',
        ]

    def to_representation(self, obj):
        # English-only MVP (D-01): no origin-country badge while international
        # discovery is switched off.
        return blank_cultural_fields(super().to_representation(obj))

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_ai_generated(self, obj):
        return is_ai_generated(obj)

    def get_text(self, obj):
        """Return text truncated to 100 characters."""
        if len(obj.text) > 100:
            return obj.text[:100] + '...'
        return obj.text

    def get_share_image_url(self, obj):
        """Return absolute URL for share image if it exists.

        Removed jokes get None unconditionally (defense-in-depth, symmetric
        with get_media's removed-joke guard): Joke.save()/regenerate_share_image()
        now refuse to (re)generate a removed joke's card, but a partial
        takedown failure (share_image.delete() raised) can leave the field
        intentionally still pointing at a file that may still exist -- this
        closes that state off at the serializer regardless."""
        if obj.is_removed:
            return None
        if obj.share_image:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.share_image.url)
            return obj.share_image.url
        return None

    def get_media(self, obj) -> list[dict]:
        """Dims-only ALWAYS: this serializer has no paywall context (it serves
        the public creator profile) — emitting URLs here would bypass the
        paywall entirely. Removed jokes get [] (same defense-in-depth as
        JokeSerializer.get_media)."""
        if obj.is_removed:
            return []
        return [
            {'kind': l.asset.kind, 'width': l.asset.width, 'height': l.asset.height}
            for l in obj.media.all()
        ]


# =============================================================================
# UserPreference Serializers
# =============================================================================

class UserPreferenceSerializer(serializers.ModelSerializer):
    """
    Read-only serializer for user preferences with nested related models.

    Use for GET requests to display full preference details.
    """

    # Nested serializers for related models (read_only)
    preferred_tones = ToneSerializer(many=True, read_only=True)
    preferred_contexts = ContextTagSerializer(many=True, read_only=True)
    preferred_age_rating = AgeRatingSerializer(read_only=True)
    preferred_language = LanguageSerializer(read_only=True)

    # New design vocabulary aliases (P1 of Pivot Plan)
    preferred_categories = ToneSerializer(source='preferred_tones', many=True, read_only=True)
    preferred_themes = ContextTagSerializer(source='preferred_contexts', many=True, read_only=True)

    class Meta:
        model = UserPreference
        fields = [
            'id',
            'preferred_tones',
            'preferred_contexts',
            'preferred_categories',  # alias of preferred_tones
            'preferred_themes',      # alias of preferred_contexts
            'preferred_age_rating',
            'preferred_language',
            'notification_enabled',
            'notification_time',
            'notification_days',     # P8: day-of-week mask
            'streak_saver_enabled',  # P8: in-app nudge gate
            'onboarding_completed',
            'created_at',
            'updated_at',
        ]
        read_only_fields = fields


class UserPreferenceUpdateSerializer(serializers.ModelSerializer):
    """
    Write serializer for updating user preferences.

    Use for PATCH requests to update preference settings.
    Accepts primary keys for FK/M2M fields.
    """

    # PrimaryKeyRelatedField for FK/M2M (accept IDs for write)
    preferred_tones = serializers.PrimaryKeyRelatedField(
        queryset=Tone.objects.all(),
        many=True,
        required=False,
    )
    preferred_contexts = serializers.PrimaryKeyRelatedField(
        queryset=ContextTag.objects.all(),
        many=True,
        required=False,
    )
    # New design vocabulary aliases — accepted on write, mapped to canonical
    # field names in to_internal_value() below.
    preferred_categories = serializers.PrimaryKeyRelatedField(
        queryset=Tone.objects.all(),
        many=True,
        required=False,
    )
    preferred_themes = serializers.PrimaryKeyRelatedField(
        queryset=ContextTag.objects.all(),
        many=True,
        required=False,
    )
    preferred_age_rating = serializers.PrimaryKeyRelatedField(
        queryset=AgeRating.objects.all(),
        required=False,
        allow_null=True,
    )
    preferred_language = serializers.PrimaryKeyRelatedField(
        queryset=Language.objects.all(),
        required=False,
        allow_null=True,
    )

    class Meta:
        model = UserPreference
        fields = [
            'preferred_tones',
            'preferred_contexts',
            'preferred_categories',
            'preferred_themes',
            'preferred_age_rating',
            'preferred_language',
            'notification_enabled',
            'notification_time',
            'notification_days',     # P8
            'streak_saver_enabled',  # P8
            'onboarding_completed',
        ]

    def validate_notification_days(self, value):
        valid = {'mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'}
        unknown = [d for d in value if d not in valid]
        if unknown:
            raise serializers.ValidationError(f'Unknown weekday(s): {unknown}')
        return list(dict.fromkeys(value))  # dedupe

    def to_internal_value(self, data):
        """Map new vocabulary aliases to canonical field names.

        If both old and new names are present in the input, the new name wins
        (frontend has explicitly migrated). Old name still works for clients
        that haven't migrated yet.
        """
        validated = super().to_internal_value(data)
        if 'preferred_categories' in validated:
            validated['preferred_tones'] = validated.pop('preferred_categories')
        if 'preferred_themes' in validated:
            validated['preferred_contexts'] = validated.pop('preferred_themes')
        return validated

    def validate(self, data):
        """Validate notification_time is required when notification_enabled is True."""
        notification_enabled = data.get(
            'notification_enabled',
            getattr(self.instance, 'notification_enabled', False) if self.instance else False
        )
        notification_time = data.get(
            'notification_time',
            getattr(self.instance, 'notification_time', None) if self.instance else None
        )

        if notification_enabled and not notification_time:
            raise serializers.ValidationError({
                'notification_time': 'Notification time is required when notifications are enabled.'
            })

        return data


# =============================================================================
# Collection and SavedJoke Serializers
# =============================================================================

class CollectionSerializer(serializers.ModelSerializer):
    """
    Read-only serializer for collections with joke count.

    Use for GET requests to display collection details.
    """

    joke_count = serializers.SerializerMethodField()

    class Meta:
        model = Collection
        fields = [
            'id',
            'name',
            'description',
            'is_default',
            'joke_count',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'is_default', 'created_at', 'updated_at']

    def get_joke_count(self, obj):
        """Return the number of jokes in this collection."""
        return obj.saved_jokes.count()


class CollectionCreateSerializer(serializers.ModelSerializer):
    """
    Write serializer for creating/updating collections.

    Use for POST/PATCH requests.
    Validates name uniqueness per user.
    """

    class Meta:
        model = Collection
        fields = ['name', 'description']

    def validate_name(self, value):
        """Validate name is unique for the current user."""
        user = self.context['request'].user
        queryset = Collection.objects.filter(user=user, name=value)

        # Exclude current instance on update
        if self.instance:
            queryset = queryset.exclude(pk=self.instance.pk)

        if queryset.exists():
            raise serializers.ValidationError(
                'You already have a collection with this name.'
            )

        return value


class SavedJokeSerializer(serializers.ModelSerializer):
    """
    Read-only serializer for saved jokes with nested joke and collection.

    Use for GET requests to display saved joke details.
    """

    joke = JokeSerializer(read_only=True)
    collection = CollectionSerializer(read_only=True)

    class Meta:
        model = SavedJoke
        fields = [
            'id',
            'joke',
            'collection',
            'note',
            'created_at',
        ]
        read_only_fields = fields


class SavedJokeCreateSerializer(serializers.ModelSerializer):
    """
    Write serializer for saving jokes to collections.

    Use for POST requests.
    Validates collection belongs to user and joke not already saved in collection.
    """

    joke = serializers.PrimaryKeyRelatedField(queryset=Joke.objects.all())
    collection = serializers.PrimaryKeyRelatedField(
        queryset=Collection.objects.all(),
        allow_null=True,
        required=False,
    )

    class Meta:
        model = SavedJoke
        # `id` (read-only) lets a client unsave right after saving without
        # waiting for a list refetch (WP-03 regression: a second tap was dropped).
        fields = ['id', 'joke', 'collection', 'note']
        read_only_fields = ['id']

    def validate_collection(self, value):
        """Validate collection belongs to the current user."""
        if value is not None:
            user = self.context['request'].user
            if value.user != user:
                raise serializers.ValidationError(
                    'Collection does not belong to you.'
                )
        return value

    def validate(self, data):
        """Validate joke is not already saved in the same collection."""
        user = self.context['request'].user
        joke = data.get('joke')
        collection = data.get('collection')

        if SavedJoke.objects.filter(
            user=user,
            joke=joke,
            collection=collection
        ).exists():
            if collection:
                raise serializers.ValidationError({
                    'joke': 'This joke is already saved in this collection.'
                })
            else:
                raise serializers.ValidationError({
                    'joke': 'This joke is already saved without a collection.'
                })

        return data


# =============================================================================
# DailyJoke Serializers
# =============================================================================

class DailyJokeSerializer(serializers.ModelSerializer):
    """
    Serializer for daily jokes with nested joke details.

    Use for displaying today's personalized joke and joke history.
    """

    joke = JokeSerializer(read_only=True)

    class Meta:
        model = DailyJoke
        fields = ['id', 'joke', 'date', 'delivered_at', 'created_at']
        read_only_fields = ['id', 'joke', 'date', 'delivered_at', 'created_at']


# =============================================================================
# JokeRating Serializers
# =============================================================================

class JokeRatingSerializer(serializers.ModelSerializer):
    """
    Serializer for joke ratings.

    Use for displaying user's rating for a joke.
    """

    class Meta:
        model = JokeRating
        fields = ['id', 'rating', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']


# =============================================================================
# ShareEvent Serializers
# =============================================================================

class ShareEventSerializer(serializers.ModelSerializer):
    """
    Serializer for share events.

    Use for recording and displaying share events.
    """

    class Meta:
        model = ShareEvent
        fields = ['id', 'joke', 'platform', 'created_at']
        read_only_fields = ['id', 'created_at']


# =============================================================================
# Favorite Serializers
# =============================================================================

class FavoriteSerializer(serializers.ModelSerializer):
    """Read serializer for favorites with nested joke."""

    joke = JokeSerializer(read_only=True)
    favorited_at = serializers.DateTimeField(source='created_at', read_only=True)

    class Meta:
        model = Favorite
        fields = ['id', 'joke', 'favorited_at']
        read_only_fields = fields


class FavoriteCreateSerializer(serializers.ModelSerializer):
    """Write serializer for creating a favorite."""

    class Meta:
        model = Favorite
        fields = ['joke']

    def validate_joke(self, value):
        user = self.context['request'].user
        if Favorite.objects.filter(user=user, joke=value).exists():
            raise serializers.ValidationError('Joke already favorited.')
        return value


# =============================================================================
# Joke Submission Serializers
# =============================================================================

class JokeSubmissionListSerializer(serializers.ModelSerializer):
    """Read serializer for listing user's drafts/submissions."""

    format = serializers.SlugRelatedField(slug_field='slug', read_only=True)
    age_rating = serializers.SlugRelatedField(slug_field='slug', read_only=True)
    tones = serializers.SerializerMethodField()
    context_tags = serializers.SerializerMethodField()
    culture_tags = serializers.SerializerMethodField()
    countries = serializers.SlugRelatedField(slug_field='code', many=True, read_only=True)
    language = serializers.SlugRelatedField(slug_field='code', read_only=True)
    # New design vocabulary aliases (P1 of Pivot Plan)
    categories = serializers.SerializerMethodField()
    themes = serializers.SerializerMethodField()
    last_edited_at = serializers.DateTimeField(source='updated_at', read_only=True)
    likes = serializers.SerializerMethodField()
    media = serializers.SerializerMethodField()
    # Takedown status of the published joke (additive, read-only). A takedown
    # flips Joke.is_removed but leaves the submission at status='published',
    # so without these the Studio told the author a removed joke was live.
    published_joke_id = serializers.IntegerField(read_only=True, allow_null=True)
    is_removed = serializers.SerializerMethodField()
    removed_at = serializers.SerializerMethodField()
    removal_reason = serializers.SerializerMethodField()
    appeal_deadline = serializers.SerializerMethodField()

    class Meta:
        model = JokeSubmission
        fields = [
            'id', 'text', 'setup', 'punchline', 'lines',
            'format', 'status',
            'tones', 'age_rating', 'context_tags', 'culture_tags', 'countries', 'language',
            'categories',  # alias of tones
            'themes',      # alias of context_tags
            'last_edited_at',
            'created_at', 'likes', 'rejection_reason', 'media',
            'published_joke_id', 'is_removed', 'removed_at', 'removal_reason',
            'appeal_deadline',
        ]

    def get_tones(self, obj) -> list[str]:
        return [t.name for t in obj.tones.all()]

    def get_context_tags(self, obj) -> list[str]:
        return [t.slug for t in obj.context_tags.all()]

    def get_culture_tags(self, obj) -> list[str]:
        return [t.slug for t in obj.culture_tags.all()]

    def get_categories(self, obj) -> list[str]:
        return self.get_tones(obj)

    def get_themes(self, obj) -> list[str]:
        return self.get_context_tags(obj)

    def get_likes(self, obj):
        if obj.published_joke:
            return obj.published_joke.ratings.filter(rating=1).count()
        return None

    def _removed_joke(self, obj):
        joke = obj.published_joke if obj.published_joke_id else None
        return joke if joke is not None and joke.is_removed else None

    def get_is_removed(self, obj) -> bool:
        return self._removed_joke(obj) is not None

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_removed_at(self, obj):
        joke = self._removed_joke(obj)
        if joke is None or joke.removed_at is None:
            return None
        return serializers.DateTimeField().to_representation(joke.removed_at)

    def get_removal_reason(self, obj) -> str | None:
        # The statement-of-reasons slug the author already received in the
        # takedown notice (inbox `joke_removed` data.reason). Never moderator
        # notes or the reporters' free-text descriptions.
        joke = self._removed_joke(obj)
        if joke is None:
            return None
        from inbox.models import Notification
        data = (
            Notification.objects.filter(
                recipient_id=obj.user_id, verb='joke_removed', joke_id=joke.pk,
            )
            .order_by('-created_at')
            .values_list('data', flat=True)
            .first()
        )
        reason = (data or {}).get('reason') if isinstance(data, dict) else None
        return reason if isinstance(reason, str) and reason else None

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_appeal_deadline(self, obj):
        # Same window AppealCreateSerializer enforces. A removal with no
        # removed_at (not made through the takedown action) is not appealable.
        joke = self._removed_joke(obj)
        if joke is None or joke.removed_at is None:
            return None
        return serializers.DateTimeField().to_representation(joke.removed_at + APPEAL_WINDOW)

    def get_media(self, obj) -> list[dict]:
        # A published-then-taken-down joke keeps its JokeSubmissionMedia links,
        # and the asset is now quarantined — its file sits at an unguessable
        # quarantine/ path that is the WHOLE takedown model. Never hand that
        # URL back, not even to the owner: emit dims-only for a quarantined
        # asset (mirrors JokeSerializer.get_media's removed-joke guard shape).
        out = []
        for link in obj.media.all():
            asset = link.asset
            if asset.quarantined_at:
                out.append(
                    {'id': str(asset.pk), 'kind': asset.kind, 'url': None,
                     'poster_url': None, 'width': asset.width, 'height': asset.height,
                     'duration_ms': asset.duration_ms, 'is_gif': asset.is_gif,
                     'created_at': asset.created_at}
                )
            else:
                out.append(MediaAssetSerializer(asset, context=self.context).data)
        return out


class JokeSubmissionCreateSerializer(serializers.ModelSerializer):
    """Write serializer for creating/updating joke submissions."""

    tones = serializers.SlugRelatedField(
        slug_field='slug', queryset=Tone.objects.all(), many=True, required=False,
    )
    context_tags = serializers.SlugRelatedField(
        slug_field='slug', queryset=ContextTag.objects.all(), many=True, required=False,
    )
    # New design vocabulary aliases (P1 of Pivot Plan) — accepted on write,
    # collapsed into tones/context_tags by to_internal_value().
    categories = serializers.SlugRelatedField(
        slug_field='slug', queryset=Tone.objects.all(), many=True, required=False,
    )
    themes = serializers.SlugRelatedField(
        slug_field='slug', queryset=ContextTag.objects.all(), many=True, required=False,
    )
    format = serializers.SlugRelatedField(
        slug_field='slug', queryset=Format.objects.all(),
    )
    age_rating = serializers.SlugRelatedField(
        slug_field='slug', queryset=AgeRating.objects.all(),
    )
    language = serializers.SlugRelatedField(
        slug_field='code', queryset=Language.objects.all(), required=False,
    )
    culture_tags = serializers.SlugRelatedField(
        slug_field='slug', queryset=CultureTag.objects.all(), many=True, required=False,
    )
    countries = serializers.SlugRelatedField(
        slug_field='code', queryset=Country.objects.all(), many=True, required=False,
    )
    lines = serializers.JSONField(required=False, allow_null=True)
    media_asset_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, write_only=True,
    )

    class Meta:
        model = JokeSubmission
        fields = [
            'format', 'setup', 'punchline', 'text', 'lines',
            'tones', 'categories', 'themes',
            'age_rating', 'context_tags', 'culture_tags',
            'source', 'language', 'countries', 'media_asset_ids',
        ]

    def to_internal_value(self, data):
        """Map new vocabulary aliases to canonical field names. New name wins."""
        validated = super().to_internal_value(data)
        if 'categories' in validated:
            validated['tones'] = validated.pop('categories')
        if 'themes' in validated:
            validated['context_tags'] = validated.pop('themes')
        # `language` is advertised as optional but the column is NOT NULL, so
        # omitting it used to reach the database and 500. Fall back to the
        # default content language (English unless switched off, D-01) on
        # creation; partial edits keep the existing language.
        if not validated.get('language') and self.instance is None:
            validated['language'] = (
                Language.objects.filter(code=default_content_language()).first()
                or Language.objects.filter(code='en').first()
            )
        return validated

    def validate(self, data):
        # Resolve format from the payload or the instance being patched.
        fmt = data.get('format') or (self.instance.format if self.instance else None)
        if fmt is None:
            raise serializers.ValidationError({'format': 'This field is required.'})

        # Build the attrs view the rule helper expects (slug-agnostic).
        attrs = {
            'text': data.get('text', '') if 'text' in data
                    else (self.instance.text if self.instance else ''),
            'setup': data.get('setup', '') if 'setup' in data
                     else (self.instance.setup if self.instance else ''),
            'punchline': data.get('punchline', '') if 'punchline' in data
                         else (self.instance.punchline if self.instance else ''),
            'lines': data.get('lines') if 'lines' in data
                     else (self.instance.lines if self.instance else None),
        }

        # Resolve media attachments for per-format validation. When the key is
        # absent on a PATCH, the instance's existing attachments stand.
        self._media_provided = 'media_asset_ids' in data
        if self._media_provided:
            media_ids = data.get('media_asset_ids') or []
            if len(set(media_ids)) != len(media_ids):
                raise serializers.ValidationError(
                    {'media_asset_ids': 'Duplicate media attachments.'}
                )
            request = self.context.get('request')
            owner = getattr(request, 'user', None)
            assets = {
                a.id: a for a in MediaAsset.objects.filter(
                    id__in=media_ids, owner=owner,
                )
            }
            missing = [str(i) for i in media_ids if i not in assets]
            if missing:
                raise serializers.ValidationError(
                    {'media_asset_ids': 'One or more media assets were not found.'}
                )
            self._media_assets = [assets[i] for i in media_ids]
            attrs['media'] = [
                {'kind': a.kind, 'duration_ms': a.duration_ms}
                for a in self._media_assets
            ]
        elif self.instance is not None:
            attrs['media'] = [
                {'kind': m.asset.kind, 'duration_ms': m.asset.duration_ms}
                for m in self.instance.media.all()
            ]
        else:
            attrs['media'] = []

        # Draft autosave (JokeDraftDetailView PATCH) sets this flag so an
        # in-progress draft with unfilled required fields persists instead of
        # 400ing and losing the creator's typed text. Per-format validation is
        # enforced later, at submit (JokeDraftSubmitView), and on normal CREATE.
        if not self.context.get('skip_format_validation'):
            errors = validate_per_format(fmt.slug, attrs)
            if errors:
                raise serializers.ValidationError(errors)
        else:
            # Autosave: only the incoming fields are capped, so an older draft
            # that is already over a cap can still save its other fields.
            errors = validate_draft_lengths({f: data[f] for f in ('text', 'setup', 'punchline') if f in data})
            if errors:
                raise serializers.ValidationError(errors)

        # Backfill `text` for formats that don't have it as a creator input
        # (setup-punchline, anti-joke, knock-knock). Keeps the submission's
        # text field populated for previews, admin __str__, search indexing,
        # and the Joke.text field after publish — without forcing creators
        # to type it twice.
        if not attrs['text']:
            if attrs['setup'] and attrs['punchline']:
                data['text'] = f"{attrs['setup']} {attrs['punchline']}"
            elif attrs['lines']:
                data['text'] = ' '.join(attrs['lines'])
            elif attrs['setup'] and 'media' in FORMAT_RULES.get(fmt.slug, {}).get('required', []):
                # Media formats: the setup teaser IS the searchable/share text.
                # Scoped to media formats only — for setup/anti formats an
                # autosave PATCH of just {setup} must NOT set text, or the
                # later {punchline} PATCH would see non-blank text and skip
                # the full "setup punchline" backfill forever.
                data['text'] = attrs['setup']

        return data

    def create(self, validated_data):
        validated_data.pop('media_asset_ids', None)
        instance = super().create(validated_data)
        self._sync_media(instance)
        return instance

    def update(self, instance, validated_data):
        validated_data.pop('media_asset_ids', None)
        instance = super().update(instance, validated_data)
        self._sync_media(instance)
        return instance

    def _sync_media(self, submission):
        if not getattr(self, '_media_provided', False):
            return
        with transaction.atomic():
            submission.media.all().delete()
            for position, asset in enumerate(getattr(self, '_media_assets', [])):
                JokeSubmissionMedia.objects.create(
                    submission=submission, asset=asset, position=position,
                )


# =============================================================================
# Content Report Serializer (Compliance)
# =============================================================================

class ContentReportSerializer(serializers.ModelSerializer):
    """Write serializer for content reports."""

    class Meta:
        model = ContentReport
        fields = ['joke', 'reason', 'description']


# =============================================================================
# Appeals (Appeals & Notices wave) — spec §API
# =============================================================================

class AppealSerializer(serializers.ModelSerializer):
    """Read serializer for an appeal (GET /users/me/appeals/ and the create
    response). Exposes a lightweight target descriptor rather than nesting
    the full Joke/JokeSubmission (the caller already knows which one they
    filed against)."""

    target_type = serializers.SerializerMethodField()
    target_id = serializers.SerializerMethodField()
    target_preview = serializers.SerializerMethodField()

    class Meta:
        model = Appeal
        fields = [
            'id', 'action_type', 'status', 'reason_text',
            'target_type', 'target_id', 'target_preview',
            'created_at', 'resolved_at', 'resolution_note',
        ]
        read_only_fields = fields

    def get_target_type(self, obj) -> str:
        return 'joke' if obj.joke_id else 'submission'

    def get_target_id(self, obj) -> int:
        return obj.joke_id or obj.submission_id

    def get_target_preview(self, obj) -> str:
        if obj.joke_id:
            text = obj.joke.text if obj.joke else ''
        else:
            text = obj.submission.text if obj.submission else ''
        text = text or ''
        return text[:60]


class AppealCreateSerializer(serializers.ModelSerializer):
    """Write serializer for POST /appeals/. Accepts
    `{joke_id | submission_id, reason_text}`.

    Validates, in order: exactly one target given; the target exists AND
    belongs to the caller (both failures return 404 — indistinguishable, so
    a probe can't learn whether a joke/submission id exists or is someone
    else's); the target is in the appealable state (joke removed /
    submission rejected); the 14-day appeal window hasn't lapsed; no
    existing OPEN (pending) appeal for this target. The last three are 400s
    with a clear message — the caller already knows it's their own target,
    so there's no existence leak to guard against there.
    """

    joke_id = serializers.IntegerField(required=False, write_only=True)
    submission_id = serializers.IntegerField(required=False, write_only=True)

    class Meta:
        model = Appeal
        fields = ['joke_id', 'submission_id', 'reason_text']

    def validate(self, data):
        joke_id = data.get('joke_id')
        submission_id = data.get('submission_id')
        if bool(joke_id) == bool(submission_id):
            raise serializers.ValidationError(
                'Provide exactly one of joke_id or submission_id.'
            )

        user = self.context['request'].user
        now = timezone.now()

        if joke_id is not None:
            # all_objects: the target is a REMOVED joke, hidden from the
            # default (JokeManager) queryset.
            try:
                joke = Joke.all_objects.get(pk=joke_id)
            except Joke.DoesNotExist:
                raise NotFound('Joke not found.')
            if joke.creator_id != user.id:
                raise NotFound('Joke not found.')
            if not joke.is_removed:
                raise serializers.ValidationError(
                    'This joke has not been removed — nothing to appeal.'
                )
            if joke.removed_at is None:
                # A moderator can flip is_removed via the JokeAdmin change
                # form directly (removed_at stays readonly/blank there —
                # that path bypasses take_down_joke entirely). With no
                # takedown timestamp there's no window to compute and no
                # takedown notice was ever sent, so treat it as not
                # appealable rather than crashing on `None + timedelta`.
                raise serializers.ValidationError(
                    'This removal is not eligible for appeal.'
                )
            if now > joke.removed_at + APPEAL_WINDOW:
                raise serializers.ValidationError(
                    'The 14-day appeal window for this takedown has passed.'
                )
            if Appeal.objects.filter(user=user, joke=joke, status='pending').exists():
                raise serializers.ValidationError(DUPLICATE_JOKE_APPEAL_MSG)
            self._target = {'joke': joke, 'submission': None, 'action_type': 'takedown'}
        else:
            try:
                submission = JokeSubmission.objects.get(pk=submission_id)
            except JokeSubmission.DoesNotExist:
                raise NotFound('Submission not found.')
            if submission.user_id != user.id:
                raise NotFound('Submission not found.')
            if submission.status != 'rejected':
                raise serializers.ValidationError(
                    'This submission has not been rejected — nothing to appeal.'
                )
            if submission.updated_at is None:
                # Belt-and-suspenders: updated_at is auto_now so this can't
                # actually happen, but guard it the same way as removed_at
                # rather than trusting that invariant forever.
                raise serializers.ValidationError(
                    'This rejection is not eligible for appeal.'
                )
            if now > submission.updated_at + APPEAL_WINDOW:
                raise serializers.ValidationError(
                    'The 14-day appeal window for this rejection has passed.'
                )
            if Appeal.objects.filter(
                user=user, submission=submission, status='pending'
            ).exists():
                raise serializers.ValidationError(DUPLICATE_SUBMISSION_APPEAL_MSG)
            self._target = {
                'joke': None, 'submission': submission, 'action_type': 'rejection',
            }
        return data

    def create(self, validated_data):
        target = self._target
        try:
            with transaction.atomic():
                return Appeal.objects.create(
                    user=self.context['request'].user,
                    joke=target['joke'],
                    submission=target['submission'],
                    action_type=target['action_type'],
                    reason_text=validated_data['reason_text'],
                )
        except IntegrityError:
            # Check-then-act race: validate()'s duplicate check above is not
            # atomic with this insert, so two concurrent requests for the
            # same user+target can both pass validate() before either
            # commits. The DB's partial unique index (uniq_pending_appeal_
            # per_user_joke / _submission) is the real guard — catch its
            # IntegrityError here and surface the SAME message validate()
            # would have used, as a clean 400 instead of an uncaught 500.
            # Wrapped in its own atomic() block/savepoint so the failure
            # doesn't poison an outer transaction (e.g. under TestCase).
            if target['joke'] is not None:
                raise serializers.ValidationError(DUPLICATE_JOKE_APPEAL_MSG)
            raise serializers.ValidationError(DUPLICATE_SUBMISSION_APPEAL_MSG)


# =============================================================================
# Vibes (P2 of Pivot Plan)
# =============================================================================

class VibeSerializer(serializers.ModelSerializer):
    """Catalog entry for the onboarding picker — display metadata only."""

    class Meta:
        model = Vibe
        fields = [
            'slug', 'label', 'subtitle', 'icon',
            'swatch_bg', 'swatch_fg', 'order',
        ]
        read_only_fields = fields


class UserVibeSerializer(serializers.ModelSerializer):
    """A user's selected vibe — embeds the vibe display data inline so the
    frontend gets the picker tile state in one round-trip."""

    vibe = VibeSerializer(read_only=True)

    class Meta:
        model = UserVibe
        fields = ['vibe', 'weight', 'created_at']
        read_only_fields = fields


class UserVibesUpdateSerializer(serializers.Serializer):
    """Replace the user's selected vibes with the given list of slugs.

    Per the design's onboarding screen ("Pick at least 3"), enforces a 3-12
    range. Unknown slugs return 400 with a clear error so frontend can guide
    the user.
    """

    slugs = serializers.ListField(
        child=serializers.SlugField(),
        min_length=3,
        max_length=12,
        help_text="List of vibe slugs (3-12). Replaces the user's current selection.",
    )

    def validate_slugs(self, slugs):
        slugs = list(dict.fromkeys(slugs))  # dedupe, preserve order
        existing = set(
            Vibe.objects.filter(slug__in=slugs, is_active=True)
            .values_list('slug', flat=True)
        )
        unknown = [s for s in slugs if s not in existing]
        if unknown:
            raise serializers.ValidationError(
                f"Unknown or inactive vibes: {unknown}"
            )
        return slugs


# =============================================================================
# Mystery Box (P3 of Pivot Plan)
# =============================================================================

class MysteryBoxStatusSerializer(serializers.Serializer):
    """Quota state for the Mystery Box surface — purely computed."""
    rolls_used_today = serializers.IntegerField()
    rolls_remaining_today = serializers.IntegerField(allow_null=True)
    max_per_day = serializers.IntegerField(allow_null=True)


class MysteryBoxRollResponseSerializer(serializers.Serializer):
    """Successful roll response — joke + remaining quota + which vibe sourced it."""
    joke = JokeSerializer()
    rolls_remaining_today = serializers.IntegerField(allow_null=True)
    source_vibe = VibeSerializer(allow_null=True)


# =============================================================================
# JokeView (P5) — recently viewed list
# =============================================================================

class JokeViewSerializer(serializers.ModelSerializer):
    """One row of recently-viewed history with the joke embedded."""
    joke = JokeSerializer(read_only=True)

    class Meta:
        model = JokeView
        fields = ['joke', 'source', 'revealed_punchline', 'viewed_at']
        read_only_fields = fields


# =============================================================================
# Streak (P6 of Pivot Plan)
# =============================================================================

class StreakDaySerializer(serializers.ModelSerializer):
    class Meta:
        model = StreakDay
        fields = ['date', 'status']


class StreakSerializer(serializers.ModelSerializer):
    """Streak state + last 14 days + risk flag for streak-saver UI."""
    last_14_days = serializers.SerializerMethodField()
    streak_at_risk_today = serializers.SerializerMethodField()

    class Meta:
        model = Streak
        fields = [
            'current_count',
            'longest_count',
            'last_active_date',
            'freeze_days_available',
            'freezes_used_total',
            'started_at',
            'last_14_days',
            'streak_at_risk_today',
        ]
        read_only_fields = fields

    def get_last_14_days(self, obj) -> list:
        from datetime import timedelta

        from django.utils import timezone
        today = timezone.now().date()
        start = today - timedelta(days=13)
        days_by_date = {
            d.date: d.status
            for d in StreakDay.objects.filter(
                user=obj.user, date__gte=start, date__lte=today
            )
        }
        out = []
        for offset in range(14):
            d = start + timedelta(days=offset)
            out.append({
                'date': d.isoformat(),
                'status': days_by_date.get(d, 'pending' if d == today else 'missed'),
            })
        return out

    def get_streak_at_risk_today(self, obj) -> bool:
        """True if user hasn't read today AND it's past their (UTC) 8 PM.

        Frontend uses this to render the in-app streak-saver nudge —
        replaces the 8 PM push (we have no scheduled jobs).
        """
        from django.utils import timezone
        now = timezone.now()
        today = now.date()
        if obj.last_active_date == today:
            return False
        # Past 8 PM UTC?
        return now.hour >= 20


# =============================================================================
# Joke Packs (P7 of Pivot Plan)
# =============================================================================

class JokePackListSerializer(serializers.ModelSerializer):
    """Compact pack for catalog listings — no embedded jokes."""
    joke_count = serializers.SerializerMethodField()
    user_progress = serializers.SerializerMethodField()

    class Meta:
        model = JokePack
        fields = [
            'slug', 'title', 'subtitle', 'description',
            'cover_color', 'is_featured', 'joke_count',
            'publish_at', 'expires_at', 'user_progress',
        ]

    def get_joke_count(self, obj) -> int:
        from .discovery import discovery_pool, discovery_selectors
        request = self.context.get('request')
        if request and any(discovery_selectors(request.query_params).values()):
            return obj.entries.filter(
                joke_id__in=discovery_pool(request, default_language=False).values('pk'),
            ).filter(reader_language_q('joke__')).count()
        # Count only entries in a served content language (D-01), so a pack
        # card never promises jokes the pack page will not show.
        return obj.entries.filter(live_joke_q('joke__'), reader_language_q('joke__')).count()

    def get_user_progress(self, obj) -> dict | None:
        request = self.context.get('request')
        if not request or not request.user.is_authenticated:
            return None
        progress = obj.progress_records.filter(user=request.user).first()
        if not progress:
            return None
        return {
            'last_read_entry': progress.last_read_entry,
            'completed_at': progress.completed_at,
            'is_complete': progress.completed_at is not None,
        }


class JokePackDetailSerializer(JokePackListSerializer):
    """Full pack with embedded ordered jokes."""
    jokes = serializers.SerializerMethodField()

    class Meta(JokePackListSerializer.Meta):
        fields = JokePackListSerializer.Meta.fields + ['jokes']

    def get_jokes(self, obj):
        from jokes.serving import allowed_tiers
        request = self.context.get('request')
        tiers = allowed_tiers(request) if request is not None else frozenset({'tier_1'})
        # live_joke_q: taken-down and held jokes vanish from pack detail — the
        # FK traversal bypasses JokeManager's gate (same explicit filter as
        # the tier gate on this exact queryset).
        entries = obj.entries.select_related(
            'joke', 'joke__format', 'joke__age_rating', 'joke__language', 'joke__origin_country',
        ).prefetch_related(
            'joke__tones', 'joke__context_tags', 'joke__culture_tags', 'joke__countries',
            'joke__media__asset',
        ).filter(
            live_joke_q('joke__'), joke__content_tier__in=tiers,
        ).order_by('order')
        if request is not None:
            from .discovery import discovery_pool
            entries = entries.filter(joke_id__in=discovery_pool(request, default_language=False).values('pk'))
        return [
            {
                'order': e.order,
                'joke': JokeSerializer(e.joke, context=self.context).data,
            }
            for e in entries
        ]


class JokePackProgressUpdateSerializer(serializers.Serializer):
    entry_order = serializers.IntegerField(min_value=0)
