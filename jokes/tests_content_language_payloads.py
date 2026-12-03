"""English-only MVP: cultural fields go empty in joke payloads (OWNER-2026-12-03-EN-ONLY, D-01).

With fewer than two content languages enabled, a served joke keeps the
``cultural_note``, ``origin_country``, ``countries`` and ``culture_tags`` keys
but their values are empty, so no country or culture UI can render from them.
Pack counts only count entries in a served language, and a submission that
omits its language falls back to the default content language. With
``CONTENT_LANGUAGES='en,hy'`` everything comes back.
"""
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, override_settings
from rest_framework.test import APITestCase

from jokes.models import (
    AgeRating,
    Country,
    CultureTag,
    Format,
    Joke,
    JokePack,
    JokePackEntry,
    JokeSubmission,
    Language,
)
from jokes.serializers import JokeListSerializer, JokePackListSerializer, JokeSerializer

User = get_user_model()


def _joke(text, language, fmt='oneliner', **kw):
    with patch('jokes.models.Joke._generate_share_image'):
        return Joke.objects.create(
            format=Format.objects.get(slug=fmt),
            age_rating=AgeRating.objects.get(slug='family-friendly'),
            language=language,
            text=text,
            **kw,
        )


class CulturalPayloadFixture(APITestCase):

    @classmethod
    def setUpTestData(cls):
        cls.en = Language.objects.get(code='en')
        cls.hy, _ = Language.objects.get_or_create(code='hy', defaults={'name': 'Armenian'})
        cls.country, _ = Country.objects.get_or_create(code='AM', defaults={'name': 'Armenia'})
        cls.culture, _ = CultureTag.objects.get_or_create(
            slug='payload-armenian', defaults={'name': 'Payload Armenian'},
        )
        cls.joke = _joke(
            'Payloadcult the pelican asked for a window seat on the ferry.', cls.en,
            cultural_note='A ferry joke from the Sevan coast.',
            origin_country=cls.country,
        )
        cls.joke.countries.add(cls.country)
        cls.joke.culture_tags.add(cls.culture)
        cls.hy_joke = _joke('Payloadcult Հայերեն կատակ։', cls.hy)
        cls.pack = JokePack.objects.create(slug='payloadcult-pack', title='Payloadcult', is_published=True)
        JokePackEntry.objects.create(pack=cls.pack, joke=cls.joke, order=1)
        JokePackEntry.objects.create(pack=cls.pack, joke=cls.hy_joke, order=2)

    def _request(self):
        return RequestFactory().get('/api/v1/jokes/')

    def _detail(self):
        resp = self.client.get(f'/api/v1/jokes/{self.joke.id}/')
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        return resp.json()

    def _listed(self):
        resp = self.client.get('/api/v1/jokes/', {'q': 'payloadcult', 'page_size': 100})
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        rows = [r for r in resp.json()['results'] if r['id'] == self.joke.id]
        self.assertEqual(len(rows), 1)
        return rows[0]


class EnglishOnlyPayloadTests(CulturalPayloadFixture):
    """Default settings: ``CONTENT_LANGUAGES`` unset means ``en``."""

    def _assert_blank(self, data):
        self.assertIsNone(data['cultural_note'])
        self.assertIsNone(data['origin_country'])
        self.assertEqual(data['countries'], [])
        self.assertEqual(data['culture_tags'], [])

    def test_detail_blanks_the_cultural_fields_but_keeps_the_keys(self):
        self._assert_blank(self._detail())

    def test_list_endpoint_blanks_the_cultural_fields(self):
        self._assert_blank(self._listed())

    def test_compact_list_serializer_blanks_origin_country_without_adding_keys(self):
        data = JokeListSerializer(self.joke, context={'request': self._request()}).data
        self.assertIsNone(data['origin_country'])
        self.assertNotIn('cultural_note', data)
        self.assertNotIn('countries', data)
        self.assertEqual(data['language']['code'], 'en')

    def test_a_locked_joke_still_has_no_payoff(self):
        state = SimpleNamespace(over=True, consumed_ids=set())
        data = JokeSerializer(
            self.joke, context={'request': self._request(), 'paywall_state': state},
        ).data
        self.assertTrue(data['is_locked'])
        self.assertIsNone(data['text'])
        self.assertIsNone(data['punchline'])
        self.assertIsNone(data['lines'])
        self._assert_blank(data)

    def test_pack_joke_count_excludes_switched_off_language_entries(self):
        data = JokePackListSerializer(self.pack, context={'request': None}).data
        self.assertEqual(data['joke_count'], 1)
        listed = {p['slug']: p for p in self.client.get('/api/v1/packs/', {'page_size': 100}).json()['results']}
        self.assertEqual(listed[self.pack.slug]['joke_count'], 1)
        detail = self.client.get(f'/api/v1/packs/{self.pack.slug}/').json()
        self.assertEqual(detail['joke_count'], len(detail['jokes']))

    def test_submission_without_a_language_uses_the_default_content_language(self):
        user = User.objects.create_user(
            username='payloadcult@example.com', email='payloadcult@example.com', password='pw12345!',
        )
        today = date.today()
        user.profile.date_of_birth = today.replace(year=today.year - 25)
        user.profile.save(update_fields=['date_of_birth'])
        self.client.force_authenticate(user)
        resp = self.client.post('/api/v1/jokes/submit/', {
            'format': 'oneliner',
            'age_rating': 'family-friendly',
            'text': 'Payloadcult: a one-liner sent without naming a language.',
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.content[:300])
        self.assertEqual(JokeSubmission.objects.get(pk=resp.json()['id']).language.code, 'en')


@override_settings(CONTENT_LANGUAGES='en,hy')
class InternationalPayloadTests(CulturalPayloadFixture):

    def _assert_present(self, data):
        self.assertEqual(data['cultural_note'], 'A ferry joke from the Sevan coast.')
        self.assertEqual(data['origin_country']['code'], 'AM')
        self.assertEqual([c['code'] for c in data['countries']], ['AM'])
        self.assertEqual([t['slug'] for t in data['culture_tags']], ['payload-armenian'])

    def test_detail_and_list_carry_the_cultural_fields(self):
        self._assert_present(self._detail())
        self._assert_present(self._listed())

    def test_compact_list_serializer_carries_origin_country(self):
        data = JokeListSerializer(self.joke, context={'request': self._request()}).data
        self.assertEqual(data['origin_country']['code'], 'AM')

    def test_pack_joke_count_includes_every_enabled_language(self):
        data = JokePackListSerializer(self.pack, context={'request': None}).data
        self.assertEqual(data['joke_count'], 2)
