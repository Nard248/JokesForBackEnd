"""Derived ``ai_generated`` label on served jokes (COPY-015, D-18).

Legacy English jokes whose source is "AI Generated" were served with no AI
label because clients only labelled ``editorial_status == 'ai_screened'``. Both
joke serializers now expose ``ai_generated``: true for ``ai_screened`` or the
"AI Generated" source, and it costs no query per joke.
"""
from unittest.mock import patch

from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from jokes.models import AgeRating, Format, Joke, Language, Source
from jokes.provenance import ai_source_ids, is_ai_generated
from jokes.serializers import JokeListSerializer, JokeSerializer


def _joke(text, **kw):
    with patch('jokes.models.Joke._generate_share_image'):
        return Joke.objects.create(
            format=Format.objects.get(slug='oneliner'),
            age_rating=AgeRating.objects.get(slug='family-friendly'),
            language=Language.objects.get(code='en'),
            text=text,
            **kw,
        )


class AiGeneratedLabelTests(APITestCase):

    @classmethod
    def setUpTestData(cls):
        cls.ai_source = Source.objects.filter(name__iexact='AI Generated').first() \
            or Source.objects.create(name='AI Generated')
        cls.pd_source = Source.objects.filter(name='Public Domain').first() \
            or Source.objects.create(name='Public Domain')
        cls.legacy_ai = _joke('Aigenlabel legacy joke from the AI source.',
                              source=cls.ai_source, editorial_status='legacy')
        cls.public_domain = _joke('Aigenlabel public domain classic.',
                                  source=cls.pd_source, editorial_status='legacy')
        cls.no_source = _joke('Aigenlabel joke with no source at all.')

    def setUp(self):
        ai_source_ids.cache_clear()
        self.addCleanup(ai_source_ids.cache_clear)

    def _detail(self, joke):
        resp = self.client.get(f'/api/v1/jokes/{joke.id}/')
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        return resp.json()

    def test_legacy_joke_with_ai_source_is_ai_generated(self):
        self.assertTrue(is_ai_generated(self.legacy_ai))
        self.assertIs(self._detail(self.legacy_ai)['ai_generated'], True)

    def test_public_domain_and_unsourced_jokes_are_not(self):
        self.assertIs(self._detail(self.public_domain)['ai_generated'], False)
        self.assertIs(self._detail(self.no_source)['ai_generated'], False)

    def test_ai_screened_is_ai_generated_whatever_the_source(self):
        joke = Joke(editorial_status='ai_screened', source=self.pd_source)
        self.assertTrue(is_ai_generated(joke))
        self.assertTrue(is_ai_generated(Joke(editorial_status='ai_screened')))

    def test_source_name_match_is_case_insensitive(self):
        other = Source.objects.create(name='ai generated')
        ai_source_ids.cache_clear()
        self.assertIn(other.id, ai_source_ids())
        self.assertIn(self.ai_source.id, ai_source_ids())

    def test_list_endpoint_and_compact_serializer_expose_the_label(self):
        resp = self.client.get('/api/v1/jokes/', {'q': 'aigenlabel', 'page_size': 100})
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        labels = {row['id']: row['ai_generated'] for row in resp.json()['results']}
        self.assertIs(labels[self.legacy_ai.id], True)
        self.assertIs(labels[self.public_domain.id], False)

        request = RequestFactory().get('/')
        self.assertIs(JokeListSerializer(self.legacy_ai, context={'request': request}).data['ai_generated'], True)
        self.assertIs(JokeListSerializer(self.no_source, context={'request': request}).data['ai_generated'], False)

    def test_list_query_count_does_not_grow_with_page_size(self):
        for i in range(12):
            _joke(f'Aigenlabel bulk joke number {i} for the query count.', source=self.ai_source)
        self.client.get('/api/v1/jokes/', {'page_size': 2})  # warm caches

        def count(page_size):
            with CaptureQueriesContext(connection) as ctx:
                resp = self.client.get('/api/v1/jokes/', {'page_size': page_size})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(len(resp.json()['results']), page_size)
            return len(ctx.captured_queries)

        self.assertEqual(count(2), count(10))

    def test_serializing_a_page_costs_no_query_per_joke(self):
        jokes = list(Joke.objects.filter(pk__in=[self.legacy_ai.pk, self.public_domain.pk]))
        ai_source_ids()  # warm
        with CaptureQueriesContext(connection) as ctx:
            [is_ai_generated(j) for j in jokes]
        self.assertEqual(len(ctx.captured_queries), 0)

    def test_a_loaded_source_needs_no_query_even_with_a_cold_cache(self):
        jokes = list(Joke.objects.select_related('source').filter(
            pk__in=[self.legacy_ai.pk, self.public_domain.pk, self.no_source.pk],
        ))
        ai_source_ids.cache_clear()
        with self.assertNumQueries(0):
            labels = {j.pk: is_ai_generated(j) for j in jokes}
        self.assertEqual(labels, {
            self.legacy_ai.pk: True, self.public_domain.pk: False, self.no_source.pk: False,
        })

    def test_schema_advertises_a_boolean(self):
        self.assertIn('ai_generated', JokeSerializer().fields)
        self.assertIn('ai_generated', JokeListSerializer().fields)
