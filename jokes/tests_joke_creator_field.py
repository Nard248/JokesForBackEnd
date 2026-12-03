"""ITR-004: JokeSerializer exposes the attributed creator's public identity.

A reader can only block the author of a joke (App Review Guideline 1.2) if the
joke payload says who that author is. The field is additive and read-only:
``creator`` is ``{id, name, username}`` built from ``jokes/identity.py`` (chosen
display name / @handle, else an opaque ``user_<pk>``), and ``null`` for
curated/legacy jokes. It must never carry an email address, must not change the
paywall strip, and must not add per-row queries to the feed.
"""
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIClient

from jokes.models import AgeRating, Format, Joke, Language
from jokes.serializers import JokeSerializer

User = get_user_model()

# Registration stores the full email as auth_user.username, so a creator built
# the same way proves the payload never falls back to it.
NAMED_EMAIL = 'named.creator@creator-field.invalid'
BARE_EMAIL = 'bare.creator@creator-field.invalid'


def _make_joke(text, creator=None, content_tier='tier_1', setup='', punchline=''):
    with patch('jokes.models.Joke._generate_share_image'):
        return Joke.objects.create(
            text=text, setup=setup, punchline=punchline,
            format=Format.objects.get(slug='oneliner'),
            age_rating=AgeRating.objects.first(),
            language=Language.objects.get(code='en'),
            content_tier=content_tier, creator=creator,
        )


class JokeCreatorFieldTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.named = User.objects.create_user(
            username=NAMED_EMAIL, email=NAMED_EMAIL, password='x',
        )
        cls.named.profile.display_name = 'Named Creator'
        cls.named.profile.handle = 'named_creator'
        cls.named.profile.save()
        # No display name or handle chosen: must get the opaque fallbacks.
        cls.bare = User.objects.create_user(
            username=BARE_EMAIL, email=BARE_EMAIL, password='x',
        )
        cls.creator_joke = _make_joke('Named creator joke', creator=cls.named)
        cls.bare_joke = _make_joke('Bare creator joke', creator=cls.bare)
        cls.curated_joke = _make_joke('Curated joke')

    def setUp(self):
        self.client = APIClient()

    def _assert_no_email(self, response):
        body = response.content.decode()
        self.assertNotIn('email', json.loads(body).get('creator') or {})
        for leak in (NAMED_EMAIL, BARE_EMAIL, 'named.creator', 'bare.creator', '@creator-field'):
            self.assertNotIn(leak, body)

    def test_detail_carries_creator_public_identity(self):
        response = self.client.get(f'/api/v1/jokes/{self.creator_joke.pk}/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['creator'], {
            'id': self.named.pk, 'name': 'Named Creator', 'username': '@named_creator',
        })
        self._assert_no_email(response)

    def test_creator_without_chosen_identity_gets_opaque_fallbacks(self):
        response = self.client.get(f'/api/v1/jokes/{self.bare_joke.pk}/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['creator'], {
            'id': self.bare.pk,
            'name': f'user_{self.bare.pk}',
            'username': f'@user{self.bare.pk}',
        })
        self._assert_no_email(response)

    def test_curated_joke_has_null_creator(self):
        response = self.client.get(f'/api/v1/jokes/{self.curated_joke.pk}/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('creator', response.json())
        self.assertIsNone(response.json()['creator'])

    def test_list_items_carry_creator(self):
        response = self.client.get('/api/v1/jokes/')
        self.assertEqual(response.status_code, 200)
        rows = {row['id']: row for row in response.json()['results']}
        self.assertEqual(rows[self.creator_joke.pk]['creator']['id'], self.named.pk)
        self.assertEqual(rows[self.bare_joke.pk]['creator']['id'], self.bare.pk)
        self.assertIsNone(rows[self.curated_joke.pk]['creator'])
        self._assert_no_email(response)

    def test_signed_in_reader_sees_creator(self):
        reader = User.objects.create_user(
            username='reader@creator-field.invalid',
            email='reader@creator-field.invalid', password='x',
        )
        self.client.force_authenticate(reader)
        response = self.client.get(f'/api/v1/jokes/{self.creator_joke.pk}/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['creator']['id'], self.named.pk)
        self._assert_no_email(response)

    def test_locked_joke_keeps_creator_but_still_strips_payoff(self):
        joke = _make_joke(
            'Why did the test fail? It was locked.', creator=self.named,
            setup='Why did the test fail?', punchline='It was locked.',
        )
        request = RequestFactory().get('/')
        with patch.object(JokeSerializer, '_is_locked', return_value=True):
            data = JokeSerializer(joke, context={'request': request}).data
        self.assertTrue(data['is_locked'])
        self.assertIsNone(data['punchline'])
        self.assertIsNone(data['text'])
        self.assertIsNone(data['lines'])
        self.assertEqual(data['creator']['id'], self.named.pk)
        self.assertNotIn('It was locked', json.dumps(data))

    def test_tier_gate_still_hides_mature_creator_joke(self):
        mature = _make_joke('Mature creator joke', creator=self.named, content_tier='tier_2')
        response = self.client.get(f'/api/v1/jokes/{mature.pk}/')
        self.assertEqual(response.status_code, 404)

    def test_schema_declares_nullable_creator_without_email(self):
        schema = SchemaGenerator().get_schema(request=None, public=True)
        prop = schema['components']['schemas']['Joke']['properties']['creator']
        rendered = json.dumps(prop)
        self.assertTrue('nullable' in rendered or 'null' in rendered, prop)
        ref = prop.get('$ref') or next(
            (item['$ref'] for item in prop.get('allOf', []) + prop.get('oneOf', []) if '$ref' in item),
            None,
        )
        self.assertIsNotNone(ref, prop)
        creator_schema = schema['components']['schemas'][ref.rsplit('/', 1)[-1]]
        self.assertEqual(set(creator_schema['properties']), {'id', 'name', 'username'})


class JokeCreatorQueryCountTests(TestCase):
    """The creator join is eager-loaded: attributing jokes to creators must not
    add queries to the feed page or the detail view."""

    @classmethod
    def setUpTestData(cls):
        cls.jokes = [_make_joke(f'Query count joke #{i}') for i in range(10)]

    def setUp(self):
        self.client = APIClient()

    def _count(self, url):
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return len(ctx), response

    def test_feed_page_query_count_does_not_grow_with_creators(self):
        curated_count, _ = self._count('/api/v1/jokes/')
        for i, joke in enumerate(self.jokes):
            creator = User.objects.create_user(
                username=f'qc{i}@creator-field.invalid',
                email=f'qc{i}@creator-field.invalid', password='x',
            )
            Joke.objects.filter(pk=joke.pk).update(creator=creator)
        attributed_count, response = self._count('/api/v1/jokes/')
        self.assertTrue(all(row['creator'] for row in response.json()['results']))
        self.assertEqual(attributed_count, curated_count)

    def test_detail_query_count_does_not_grow_with_creator(self):
        joke = self.jokes[0]
        curated_count, _ = self._count(f'/api/v1/jokes/{joke.pk}/')
        creator = User.objects.create_user(
            username='qcd@creator-field.invalid', email='qcd@creator-field.invalid', password='x',
        )
        Joke.objects.filter(pk=joke.pk).update(creator=creator)
        attributed_count, response = self._count(f'/api/v1/jokes/{joke.pk}/')
        self.assertEqual(response.json()['creator']['id'], creator.pk)
        self.assertEqual(attributed_count, curated_count)
