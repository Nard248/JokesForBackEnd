"""Regression tests for the 2026-12-02 overnight UI-hardening API fixes (WP-15).

- UXC-006 (+QA-012, SWARM-005, PERF-003): client ``?page_size=`` (max 100) on
  the Studio list, the joke feed and saved jokes; the default stays 10.
- UXR-003 (API support): ``/saved-jokes/?joke=<id>``.
- UXR-016 / COPY-017: the daily archive never shows a future date.
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.utils import timezone
from freezegun import freeze_time
from rest_framework.test import APITestCase

from jokes.models import (
    AgeRating,
    DailyJoke,
    Format,
    Joke,
    JokeSubmission,
    Language,
    SavedJoke,
)

User = get_user_model()

DRAFTS_URL = '/api/v1/jokes/my-drafts/'
JOKES_URL = '/api/v1/jokes/'
SAVED_URL = '/api/v1/saved-jokes/'
HISTORY_URL = '/api/v1/daily-jokes/history/'
TOMORROW_URL = '/api/v1/daily-jokes/tomorrow/'


def _joke(text, **kw):
    with patch('jokes.models.Joke._generate_share_image'):
        return Joke.objects.create(
            format=Format.objects.get(slug='oneliner'),
            age_rating=AgeRating.objects.first(),
            language=Language.objects.get(code='en'),
            text=text,
            **kw,
        )


def _submission(user, status='draft', text='A bit'):
    return JokeSubmission.objects.create(
        user=user,
        format=Format.objects.get(slug='oneliner'),
        age_rating=AgeRating.objects.first(),
        language=Language.objects.get(code='en'),
        status=status,
        text=text,
    )


class ClientPageSizeTests(APITestCase):
    """UXC-006: the API honoured no page_size, so the Studio showed 10 of 19."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username='pager@example.com', email='pager@example.com', password='pw12345!',
        )
        for i in range(25):
            _submission(cls.user, text=f'Draft number {i}')
        # Enough live English jokes for a 30-row page (seed data may add more).
        cls.jokes = [_joke(f'Overnight page-size joke {i}') for i in range(35)]
        for joke in cls.jokes[:15]:
            SavedJoke.objects.create(user=cls.user, joke=joke)

    def setUp(self):
        self.client.force_authenticate(self.user)

    def _get(self, url, **params):
        resp = self.client.get(url, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def test_drafts_default_page_is_still_ten(self):
        body = self._get(DRAFTS_URL)
        self.assertEqual(body['count'], 25)
        self.assertEqual(len(body['results']), 10)
        self.assertIsNotNone(body['next'])

    def test_drafts_page_size_returns_every_entry(self):
        body = self._get(DRAFTS_URL, page_size=30)
        self.assertEqual(body['count'], 25)
        self.assertEqual(len(body['results']), 25)
        self.assertIsNone(body['next'])

    def test_page_size_is_capped_at_one_hundred(self):
        for i in range(80):
            _submission(self.user, text=f'Extra draft {i}')
        body = self._get(DRAFTS_URL, page_size=1000)
        self.assertEqual(body['count'], 105)
        self.assertEqual(len(body['results']), 100)

    def test_invalid_page_size_falls_back_to_default(self):
        body = self._get(DRAFTS_URL, page_size='lots')
        self.assertEqual(len(body['results']), 10)

    def test_joke_feed_honours_page_size(self):
        self.assertEqual(len(self._get(JOKES_URL, page_size=30)['results']), 30)
        self.assertEqual(len(self._get(JOKES_URL)['results']), 10)

    def test_saved_jokes_honour_page_size(self):
        self.assertEqual(len(self._get(SAVED_URL)['results']), 10)
        body = self._get(SAVED_URL, page_size=100)
        self.assertEqual(body['count'], 15)
        self.assertEqual(len(body['results']), 15)


class SavedJokeFilterTests(APITestCase):
    """UXR-003: the detail page asks "is this joke saved?" with ?joke=<id>."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username='saver@example.com', email='saver@example.com', password='pw12345!',
        )
        cls.other = User.objects.create_user(
            username='other-saver@example.com', email='other-saver@example.com', password='pw12345!',
        )
        cls.target = _joke('The saved one')
        cls.unrelated = _joke('Another saved one')
        cls.unsaved = _joke('Never saved')
        SavedJoke.objects.create(user=cls.user, joke=cls.target)
        SavedJoke.objects.create(user=cls.user, joke=cls.unrelated)
        # Another user's save of the same joke must never show up.
        SavedJoke.objects.create(user=cls.other, joke=cls.target)

    def setUp(self):
        self.client.force_authenticate(self.user)

    def _joke_ids(self, **params):
        resp = self.client.get(SAVED_URL, params)
        self.assertEqual(resp.status_code, 200, resp.content)
        return [row['joke']['id'] for row in resp.json()['results']]

    def test_filter_returns_only_that_joke(self):
        self.assertEqual(self._joke_ids(joke=self.target.pk), [self.target.pk])

    def test_filter_on_an_unsaved_joke_is_empty(self):
        self.assertEqual(self._joke_ids(joke=self.unsaved.pk), [])

    def test_invalid_filter_is_ignored(self):
        ids = self._joke_ids(joke='abc')
        self.assertCountEqual(ids, [self.target.pk, self.unrelated.pk])


class DailyHistoryFutureDateTests(APITestCase):
    """UXR-016: tomorrow/ stores tomorrow's pick; history must not list it."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username='morning@example.com', email='morning@example.com', password='pw12345!',
        )
        cls.jokes = [_joke(f'Morning joke number {i}') for i in range(5)]

    def setUp(self):
        self.client.force_authenticate(self.user)

    @freeze_time('2026-12-02 09:00:00')
    def test_history_excludes_tomorrows_pick(self):
        today = timezone.now().date()
        DailyJoke.objects.create(user=self.user, joke=self.jokes[0], date=today)

        teaser = self.client.get(TOMORROW_URL)
        self.assertEqual(teaser.status_code, 200, teaser.content)
        tomorrow = DailyJoke.objects.get(user=self.user, date__gt=today)

        resp = self.client.get(HISTORY_URL)
        self.assertEqual(resp.status_code, 200, resp.content)
        dates = [row['date'] for row in resp.json()]
        self.assertIn(today.isoformat(), dates)
        self.assertNotIn(tomorrow.date.isoformat(), dates)
        self.assertTrue(all(d <= today.isoformat() for d in dates), dates)
