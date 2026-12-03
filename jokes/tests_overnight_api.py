"""Regression tests for the 2026-12-02 overnight UI-hardening API fixes (WP-15).

- UXC-006 (+QA-012, SWARM-005, PERF-003): client ``?page_size=`` (max 100) on
  the Studio list, the joke feed and saved jokes; the default stays 10.
- UXR-003 (API support): ``/saved-jokes/?joke=<id>``.
- UXR-016 / COPY-017: the daily archive never shows a future date.
- SWARM-018: Top jokesters honours blocks in both directions.
- SWARM-028: the data export carries the public identity.
"""
import io
import json
import zipfile
from datetime import timedelta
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
    UserBlock,
)

User = get_user_model()

DRAFTS_URL = '/api/v1/jokes/my-drafts/'
JOKES_URL = '/api/v1/jokes/'
SAVED_URL = '/api/v1/saved-jokes/'
HISTORY_URL = '/api/v1/daily-jokes/history/'
TOMORROW_URL = '/api/v1/daily-jokes/tomorrow/'
TOP_JOKESTERS_URL = '/api/v1/users/top-jokesters/'
EXPORT_URL = '/api/v1/users/me/data-export/'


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

    def test_create_returns_the_saved_row_id(self):
        # The card unsaves with this id straight after a save; without it a
        # quick second tap was silently dropped until the list refetched.
        resp = self.client.post(SAVED_URL, {'joke': self.unsaved.pk}, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        row = SavedJoke.objects.get(user=self.user, joke=self.unsaved)
        self.assertEqual(resp.json()['id'], row.pk)
        self.assertEqual(resp.json()['joke'], self.unsaved.pk)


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


class DailyGenerationRaceTests(APITestCase):
    """r1a: home asks for today/ and tomorrow/ at once; both generated the
    same top joke because neither saw the other's row. Generation now runs
    under a per-user lock and re-reads the rows, which these tests pin by
    calling the locked step as the second of two racing requests would."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username='race@example.com', email='race@example.com', password='pw12345!',
        )
        cls.jokes = [_joke(f'Race joke number {i}') for i in range(5)]

    def _request(self):
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory
        raw = APIRequestFactory().get('/api/v1/daily-jokes/today/')
        raw.user = self.user
        request = Request(raw)
        request.user = self.user
        return request

    @freeze_time('2026-12-03 01:10:00')
    def test_second_day_generated_meanwhile_is_excluded(self):
        from jokes.views import DailyJokeViewSet
        today = timezone.now().date()
        # tomorrow/ won the race and stored its pick first.
        DailyJoke.objects.create(user=self.user, joke=self.jokes[0], date=today + timedelta(days=1))
        daily, stored = DailyJokeViewSet()._generate_daily(self._request(), today)
        self.assertTrue(stored)
        self.assertNotEqual(daily.joke_id, self.jokes[0].id)

    @freeze_time('2026-12-03 01:10:00')
    def test_same_day_generated_meanwhile_is_returned_unchanged(self):
        from jokes.views import DailyJokeViewSet
        today = timezone.now().date()
        winner = DailyJoke.objects.create(user=self.user, joke=self.jokes[3], date=today)
        daily, stored = DailyJokeViewSet()._generate_daily(self._request(), today)
        self.assertTrue(stored)
        self.assertEqual(daily.pk, winner.pk)
        self.assertEqual(DailyJoke.objects.get(pk=winner.pk).joke_id, self.jokes[3].id)

    @freeze_time('2026-12-03 01:10:00')
    def test_today_then_tomorrow_differ_for_a_new_reader(self):
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.get('/api/v1/daily-jokes/today/').status_code, 200)
        self.assertEqual(self.client.get(TOMORROW_URL).status_code, 200)
        picks = list(DailyJoke.objects.filter(user=self.user).values_list('joke_id', flat=True))
        self.assertEqual(len(picks), 2)
        self.assertEqual(len(set(picks)), 2, picks)


class TopJokestersBlockTests(APITestCase):
    """SWARM-018: a blocked creator stays off the viewer's leaderboard, both ways."""

    @classmethod
    def setUpTestData(cls):
        cls.blocker = User.objects.create_user(
            username='blocker@example.com', email='blocker@example.com', password='pw12345!',
        )
        cls.blocked = User.objects.create_user(
            username='blocked@example.com', email='blocked@example.com', password='pw12345!',
        )
        cls.bystander = User.objects.create_user(
            username='bystander@example.com', email='bystander@example.com', password='pw12345!',
        )
        for user in (cls.blocker, cls.blocked, cls.bystander):
            _submission(user, status='published', text=f'Published by {user.pk}')
        UserBlock.objects.create(blocker=cls.blocker, blocked=cls.blocked)

    def _ids(self, viewer=None):
        if viewer is not None:
            self.client.force_authenticate(viewer)
        resp = self.client.get(TOP_JOKESTERS_URL, {'limit': 100})
        self.assertEqual(resp.status_code, 200, resp.content)
        return {row['id'] for row in resp.json()['results']}

    def test_blocker_does_not_see_the_blocked_creator(self):
        ids = self._ids(self.blocker)
        self.assertNotIn(self.blocked.pk, ids)
        self.assertIn(self.bystander.pk, ids)

    def test_blocked_user_does_not_see_the_blocker(self):
        ids = self._ids(self.blocked)
        self.assertNotIn(self.blocker.pk, ids)
        self.assertIn(self.bystander.pk, ids)

    def test_anonymous_and_uninvolved_viewers_see_everyone(self):
        expected = {self.blocker.pk, self.blocked.pk, self.bystander.pk}
        self.assertTrue(expected <= self._ids())
        self.assertTrue(expected <= self._ids(self.bystander))

    def test_ranks_stay_contiguous_after_filtering(self):
        self.client.force_authenticate(self.blocker)
        rows = self.client.get(TOP_JOKESTERS_URL, {'limit': 100}).json()['results']
        self.assertEqual([r['rank'] for r in rows], list(range(1, len(rows) + 1)))


class DataExportIdentityTests(APITestCase):
    """SWARM-028: the GDPR export carries the user's public identity."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username='identity-export@example.com', email='identity-export@example.com',
            password='pw12345!',
        )
        cls.user.profile.display_name = 'Pun Queen'
        cls.user.profile.handle = 'punqueen'
        cls.user.profile.save()

    def test_export_profile_includes_display_name_and_handle(self):
        self.client.force_authenticate(self.user)
        resp = self.client.get(EXPORT_URL)
        self.assertEqual(resp.status_code, 200)
        archive = zipfile.ZipFile(io.BytesIO(resp.content))
        data = json.loads(archive.read(archive.namelist()[0]))
        profile = data['profile'][0]
        self.assertEqual(profile['display_name'], 'Pun Queen')
        self.assertEqual(profile['handle'], 'punqueen')
