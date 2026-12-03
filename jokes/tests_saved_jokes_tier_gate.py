"""Saved jokes honour the content-tier serving lock (UXR-004, QA-020; D-04, D-05).

Before the fix a tier_1-only reader could POST a tier_2 joke id to
``/saved-jokes/`` (201) and then read its text back from ``GET /saved-jokes/``.
The list now filters by ``allowed_tiers``, saving an out-of-tier joke fails
exactly like a missing id, and a repeat unfiled save is idempotent.
"""
from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from jokes.models import AgeRating, Format, Joke, Language, SavedJoke

User = get_user_model()

SAVED_URL = '/api/v1/saved-jokes/'
SEARCH_URL = '/api/v1/saved-jokes/search/'


def _joke(text, tier):
    with patch('jokes.models.Joke._generate_share_image'):
        return Joke.objects.create(
            format=Format.objects.get(slug='oneliner'),
            age_rating=AgeRating.objects.first(),
            language=Language.objects.get(code='en'),
            text=text,
            content_tier=tier,
        )


def _user(email, *, mature):
    user = User.objects.create_user(username=email, email=email, password='pw12345!')
    today = date.today()
    user.profile.date_of_birth = today.replace(year=today.year - 25)
    user.profile.save(update_fields=['date_of_birth'])
    user.preference.show_mature = mature
    user.preference.save(update_fields=['show_mature'])
    return user


class SavedJokesTierGateTests(APITestCase):

    @classmethod
    def setUpTestData(cls):
        cls.reader = _user('tiergate-reader@example.com', mature=False)
        cls.adult = _user('tiergate-adult@example.com', mature=True)
        cls.t1 = _joke('Tiergate universal pelican joke', 'tier_1')
        cls.t2 = _joke('Tiergate mature pelican joke', 'tier_2')
        cls.t3 = _joke('Tiergate never pelican joke', 'tier_3')
        # Rows that pre-date the gate (or survived a show_mature switch-off).
        SavedJoke.objects.create(user=cls.reader, joke=cls.t1)
        SavedJoke.objects.create(user=cls.reader, joke=cls.t2)
        SavedJoke.objects.create(user=cls.reader, joke=cls.t3)
        SavedJoke.objects.create(user=cls.adult, joke=cls.t2)
        SavedJoke.objects.create(user=cls.adult, joke=cls.t3)

    def _ids(self, resp):
        self.assertEqual(resp.status_code, 200, resp.content)
        return {row['joke']['id'] for row in resp.json()['results']}

    def test_tier1_viewer_never_lists_a_tier2_or_tier3_save(self):
        self.client.force_authenticate(self.reader)
        self.assertEqual(self._ids(self.client.get(SAVED_URL)), {self.t1.id})
        self.assertNotIn(self.t2.id, self._ids(self.client.get(SEARCH_URL, {'q': 'pelican'})))
        self.assertNotIn(b'Tiergate mature', self.client.get(SAVED_URL).content)

    def test_profile_saved_count_matches_the_list_for_a_tier1_viewer(self):
        self.client.force_authenticate(self.reader)
        listed = self.client.get(SAVED_URL).json()['count']
        self.assertEqual(listed, 1)
        stats = self.client.get('/api/v1/users/me/profile/').json()['stats']
        self.assertEqual(stats['jokes_saved'], listed)

    def test_tier1_viewer_cannot_save_a_tier2_joke(self):
        self.client.force_authenticate(self.reader)
        SavedJoke.objects.filter(user=self.reader, joke=self.t2).delete()
        resp = self.client.post(SAVED_URL, {'joke': self.t2.id}, format='json')
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn('joke', resp.json())
        self.assertFalse(SavedJoke.objects.filter(user=self.reader, joke=self.t2).exists())

    def test_out_of_tier_error_matches_a_missing_id(self):
        """The 400 must not reveal that a tier_2/tier_3 joke exists."""
        self.client.force_authenticate(self.reader)
        SavedJoke.objects.filter(user=self.reader).delete()
        missing = self.client.post(SAVED_URL, {'joke': 999999999}, format='json').json()
        hidden = self.client.post(SAVED_URL, {'joke': self.t2.id}, format='json').json()
        self.assertEqual(
            hidden['joke'][0].replace(str(self.t2.id), 'X'),
            missing['joke'][0].replace('999999999', 'X'),
        )

    def test_existing_out_of_tier_save_is_not_returned_by_repeat_post(self):
        self.client.force_authenticate(self.reader)
        resp = self.client.post(SAVED_URL, {'joke': self.t2.id}, format='json')
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_tier3_is_never_listed_or_saveable_even_for_mature_adults(self):
        self.client.force_authenticate(self.adult)
        ids = self._ids(self.client.get(SAVED_URL))
        self.assertIn(self.t2.id, ids)
        self.assertNotIn(self.t3.id, ids)
        SavedJoke.objects.filter(user=self.adult, joke=self.t3).delete()
        resp = self.client.post(SAVED_URL, {'joke': self.t3.id}, format='json')
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_mature_adult_can_save_tier2_and_gets_an_id(self):
        self.client.force_authenticate(self.adult)
        SavedJoke.objects.filter(user=self.adult, joke=self.t2).delete()
        resp = self.client.post(SAVED_URL, {'joke': self.t2.id}, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertIsInstance(resp.json()['id'], int)
        self.assertEqual(resp.json()['joke'], self.t2.id)

    def test_repeat_unfiled_save_is_idempotent(self):
        self.client.force_authenticate(self.reader)
        SavedJoke.objects.filter(user=self.reader, joke=self.t1).delete()
        first = self.client.post(SAVED_URL, {'joke': self.t1.id}, format='json')
        self.assertEqual(first.status_code, 201, first.content)
        second = self.client.post(SAVED_URL, {'joke': self.t1.id, 'collection': None}, format='json')
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(
            second.json(), {'id': first.json()['id'], 'joke': self.t1.id, 'collection': None},
        )
        self.assertEqual(
            SavedJoke.objects.filter(user=self.reader, joke=self.t1).count(), 1,
        )
