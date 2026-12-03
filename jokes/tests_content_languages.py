"""English-only MVP switch: ``CONTENT_LANGUAGES`` (OWNER-2026-12-03-EN-ONLY, D-01).

With the default (``en``) readers are served English only: a switched-off
language is treated as omitted (English, never an empty page), a joke in it is
gone (404), and country / culture discovery is off. ``all`` restores every
language and ``en,hy`` serves exactly those two. Owner paths and the data itself
are untouched, so re-enabling is one env change.
"""
from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APITestCase

from jokes.content_languages import (
    default_content_language,
    enabled_languages,
    international_enabled,
    is_language_enabled,
    parse_content_languages,
    reader_language_q,
)
from jokes.models import (
    AgeRating,
    Format,
    Joke,
    JokePack,
    JokePackEntry,
    JokeSubmission,
    Language,
    SavedJoke,
    UserPreference,
)

User = get_user_model()


def _joke(text, language, **kw):
    with patch('jokes.models.Joke._generate_share_image'):
        return Joke.objects.create(
            format=Format.objects.get(slug='oneliner'),
            age_rating=AgeRating.objects.get(slug='family-friendly'),
            language=language,
            text=text,
            **kw,
        )


def _adult(email):
    user = User.objects.create_user(username=email, email=email, password='pw12345!')
    today = date.today()
    user.profile.date_of_birth = today.replace(year=today.year - 25)
    user.profile.save(update_fields=['date_of_birth'])
    return user


class ParserTests(SimpleTestCase):

    def test_parse(self):
        self.assertEqual(parse_content_languages(''), frozenset({'en'}))
        self.assertEqual(parse_content_languages(None), frozenset({'en'}))
        self.assertEqual(parse_content_languages('EN'), frozenset({'en'}))
        self.assertEqual(parse_content_languages(' en , hy '), frozenset({'en', 'hy'}))
        self.assertEqual(parse_content_languages(' , '), frozenset({'en'}))
        self.assertIsNone(parse_content_languages('all'))
        self.assertIsNone(parse_content_languages('ALL'))
        self.assertIsNone(parse_content_languages('*'))

    def test_default_is_english_only(self):
        with patch.dict('os.environ', {}, clear=False):
            import os
            os.environ.pop('CONTENT_LANGUAGES', None)
            with override_settings():
                from django.conf import settings
                if hasattr(settings, 'CONTENT_LANGUAGES'):
                    del settings.CONTENT_LANGUAGES
                self.assertEqual(enabled_languages(), frozenset({'en'}))
                self.assertFalse(international_enabled())
                self.assertEqual(default_content_language(), 'en')
                self.assertTrue(is_language_enabled('EN'))
                self.assertFalse(is_language_enabled('hy'))

    @override_settings(CONTENT_LANGUAGES='all')
    def test_all_is_unrestricted(self):
        self.assertIsNone(enabled_languages())
        self.assertTrue(international_enabled())
        self.assertTrue(is_language_enabled('hy'))
        self.assertEqual(str(reader_language_q()), str(reader_language_q().__class__()))

    @override_settings(CONTENT_LANGUAGES='en,hy')
    def test_two_languages_turn_international_on(self):
        self.assertEqual(enabled_languages(), frozenset({'en', 'hy'}))
        self.assertTrue(international_enabled())

    @override_settings(CONTENT_LANGUAGES='hy')
    def test_default_falls_back_to_the_first_enabled_language(self):
        self.assertEqual(default_content_language(), 'hy')

    def test_env_var_is_read_when_the_setting_is_absent(self):
        from django.conf import settings
        with override_settings():
            if hasattr(settings, 'CONTENT_LANGUAGES'):
                del settings.CONTENT_LANGUAGES
            with patch.dict('os.environ', {'CONTENT_LANGUAGES': 'en,hy'}):
                self.assertEqual(enabled_languages(), frozenset({'en', 'hy'}))


class ContentLanguageFixture(APITestCase):

    @classmethod
    def setUpTestData(cls):
        cls.en = Language.objects.get(code='en')
        cls.hy, _ = Language.objects.get_or_create(code='hy', defaults={'name': 'Armenian'})
        cls.en_joke = _joke('Contentlang pelican walks into an office.', cls.en)
        cls.hy_joke = _joke('Contentlang pelican hy text, Հայերեն կատակ։', cls.hy)
        cls.reader = _adult('contentlang-reader@example.com')
        cls.hy_reader = _adult('contentlang-hy@example.com')
        UserPreference.objects.update_or_create(
            user=cls.hy_reader, defaults={'preferred_language': cls.hy},
        )
        cls.creator = _adult('contentlang-creator@example.com')
        cls.hy_only = _joke('Contentlang creator hy only Հայերեն։', cls.hy, creator=cls.creator)
        cls.pack = JokePack.objects.create(slug='contentlang-pack', title='Contentlang', is_published=True)
        JokePackEntry.objects.create(pack=cls.pack, joke=cls.en_joke, order=1)
        JokePackEntry.objects.create(pack=cls.pack, joke=cls.hy_joke, order=2)
        cls.hy_pack = JokePack.objects.create(slug='contentlang-hy-pack', title='Hy', is_published=True)
        JokePackEntry.objects.create(pack=cls.hy_pack, joke=cls.hy_joke, order=1)

    def _codes(self, resp):
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        body = resp.json()
        rows = body['results'] if isinstance(body, dict) else body
        return {row['language']['code'] if isinstance(row['language'], dict) else row['language']
                for row in rows}

    def _ids(self, resp):
        self.assertEqual(resp.status_code, 200, resp.content[:300])
        body = resp.json()
        rows = body['results'] if isinstance(body, dict) else body
        return {row['id'] for row in rows}


class EnglishOnlyDefaultTests(ContentLanguageFixture):
    """Default settings: ``CONTENT_LANGUAGES`` unset means ``en``."""

    def test_feed_never_serves_hy(self):
        for params in ({'language': 'all'}, {'language': 'hy'}, {'q': 'contentlang'},
                       {'q': 'contentlang', 'language': 'hy'}, {}, {'language': ''}):
            with self.subTest(params=params):
                resp = self.client.get('/api/v1/jokes/', {**params, 'page_size': 100})
                self.assertEqual(self._codes(resp), {'en'})

    def test_switched_off_language_reads_as_english_not_empty(self):
        resp = self.client.get('/api/v1/jokes/', {'language': 'hy', 'page_size': 100})
        self.assertIn(self.en_joke.id, self._ids(resp))

    def test_country_and_culture_params_are_ignored(self):
        resp = self.client.get('/api/v1/jokes/', {'country': 'AM', 'culture_tags': 'armenian',
                                                  'page_size': 100})
        self.assertIn(self.en_joke.id, self._ids(resp))

    def test_hy_joke_detail_is_404(self):
        self.assertEqual(self.client.get(f'/api/v1/jokes/{self.hy_joke.id}/').status_code, 404)
        self.assertEqual(self.client.get(f'/api/v1/jokes/{self.en_joke.id}/').status_code, 200)

    def test_random_and_daily_are_english_for_anon_and_hy_preference(self):
        for user in (None, self.hy_reader):
            self.client.force_authenticate(user)
            for path in ('/api/v1/jokes/random/', '/api/v1/daily-jokes/today/'):
                for params in ({}, {'language': 'hy'}):
                    with self.subTest(user=user, path=path, params=params):
                        resp = self.client.get(path, params)
                        self.assertEqual(resp.status_code, 200, resp.content[:300])
                        joke = resp.json().get('joke', resp.json())
                        self.assertEqual(joke['language']['code'], 'en')

    def test_lookup_catalogues(self):
        self.assertEqual([r['code'] for r in self.client.get('/api/v1/languages/').json()], ['en'])
        self.assertEqual(self.client.get('/api/v1/countries/').json(), [])
        self.assertEqual(self.client.get('/api/v1/culture-tags/').json(), [])

    def test_discovery_locales(self):
        body = self.client.get('/api/v1/discovery-locales/').json()
        self.assertEqual([lang['code'] for lang in body['languages']], ['en'])
        self.assertEqual(body['countries'], [])
        self.assertEqual(body['cultures'], [])
        self.assertEqual(body['collections'], [])

    def test_packs_drop_hy_entries_and_hy_only_packs(self):
        detail = self.client.get(f'/api/v1/packs/{self.pack.slug}/').json()
        self.assertEqual([e['joke']['id'] for e in detail['jokes']], [self.en_joke.id])
        self.assertEqual(self.client.get(f'/api/v1/packs/{self.hy_pack.slug}/').status_code, 404)
        listed = {p['slug'] for p in self.client.get('/api/v1/packs/', {'page_size': 100}).json()['results']}
        self.assertIn(self.pack.slug, listed)
        self.assertNotIn(self.hy_pack.slug, listed)

    def test_saved_favorites_and_recent_lists_drop_hy(self):
        self.client.force_authenticate(self.reader)
        SavedJoke.objects.create(user=self.reader, joke=self.en_joke)
        SavedJoke.objects.create(user=self.reader, joke=self.hy_joke)
        saved = {r['joke']['id'] for r in self.client.get('/api/v1/saved-jokes/').json()['results']}
        self.assertEqual(saved, {self.en_joke.id})
        from jokes.models import Favorite, JokeView
        Favorite.objects.create(user=self.reader, joke=self.hy_joke)
        favs = self.client.get('/api/v1/favorites/').json()['results']
        self.assertNotIn(self.hy_joke.id, {r['joke']['id'] for r in favs})
        JokeView.objects.create(user=self.reader, joke=self.hy_joke)
        recent = self.client.get('/api/v1/users/me/recently-viewed/').json()
        self.assertNotIn(self.hy_joke.id, {r['joke']['id'] for r in recent})

    def test_saving_a_switched_off_language_joke_fails_like_a_missing_id(self):
        """A hy save would be created but hidden from the list and undeletable."""
        self.client.force_authenticate(self.reader)
        resp = self.client.post('/api/v1/saved-jokes/', {'joke': self.hy_joke.id}, format='json')
        self.assertEqual(resp.status_code, 400, resp.content)
        missing = self.client.post('/api/v1/saved-jokes/', {'joke': 999999999}, format='json')
        self.assertEqual(
            resp.json()['joke'][0].replace(str(self.hy_joke.id), 'X'),
            missing.json()['joke'][0].replace('999999999', 'X'),
        )
        self.assertFalse(SavedJoke.objects.filter(user=self.reader, joke=self.hy_joke).exists())
        ok = self.client.post('/api/v1/saved-jokes/', {'joke': self.en_joke.id}, format='json')
        self.assertEqual(ok.status_code, 201, ok.content)

    def test_repeat_post_does_not_return_an_existing_switched_off_language_save(self):
        self.client.force_authenticate(self.reader)
        SavedJoke.objects.create(user=self.reader, joke=self.hy_joke)  # saved before the switch
        resp = self.client.post('/api/v1/saved-jokes/', {'joke': self.hy_joke.id}, format='json')
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(SavedJoke.objects.filter(user=self.reader, joke=self.hy_joke).count(), 1)

    def test_profile_and_taste_profile_count_only_listed_saves(self):
        """Profile "SAVED JOKES" must match the Library count (hidden rows excluded)."""
        self.client.force_authenticate(self.reader)
        SavedJoke.objects.create(user=self.reader, joke=self.en_joke)
        SavedJoke.objects.create(user=self.reader, joke=self.hy_joke)  # saved before the switch
        listed = self.client.get('/api/v1/saved-jokes/').json()['count']
        self.assertEqual(listed, 1)
        stats = self.client.get('/api/v1/users/me/profile/').json()['stats']
        self.assertEqual(stats['jokes_saved'], listed)
        taste = self.client.get('/api/v1/users/me/taste-profile/', {'period': 'all'}).json()
        self.assertEqual(taste['jokes_saved'], listed)

    def test_share_page_and_sitemap(self):
        self.assertEqual(self.client.get(f'/jokes/{self.hy_joke.id}/share/').status_code, 404)
        self.assertEqual(self.client.get(f'/jokes/{self.en_joke.id}/share/').status_code, 200)
        sitemap = self.client.get('/sitemap.xml').content.decode()
        self.assertNotIn(f'/jokes/{self.hy_joke.id}<', sitemap)
        self.assertNotIn(f'/jokes/{self.hy_joke.id}/', sitemap)
        self.assertNotIn(self.hy_pack.slug, sitemap)

    def test_submit_in_hy_is_rejected_with_a_language_error(self):
        self.client.force_authenticate(self.creator)
        resp = self.client.post('/api/v1/jokes/submit/', {
            'format': 'oneliner', 'age_rating': 'family-friendly',
            'text': 'Contentlang submitted in Armenian.', 'language': 'hy',
        }, format='json')
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertIn('language', resp.json())
        self.assertFalse(JokeSubmission.objects.filter(text='Contentlang submitted in Armenian.').exists())
        ok = self.client.post('/api/v1/jokes/submit/', {
            'format': 'oneliner', 'age_rating': 'family-friendly',
            'text': 'Contentlang submitted in English.', 'language': 'en',
        }, format='json')
        self.assertEqual(ok.status_code, 201, ok.content[:300])

    def test_hy_draft_saves_but_cannot_be_submitted(self):
        self.client.force_authenticate(self.creator)
        draft = JokeSubmission.objects.create(
            user=self.creator, format=Format.objects.get(slug='oneliner'),
            age_rating=AgeRating.objects.get(slug='family-friendly'),
            language=self.en, status='draft', text='Contentlang draft one-liner.',
        )
        patched = self.client.patch(f'/api/v1/jokes/my-drafts/{draft.id}/', {'language': 'hy'}, format='json')
        self.assertEqual(patched.status_code, 200, patched.content[:300])
        draft.refresh_from_db()
        self.assertEqual(draft.language.code, 'hy')
        resp = self.client.post(f'/api/v1/jokes/my-drafts/{draft.id}/submit/')
        self.assertEqual(resp.status_code, 400, resp.content[:300])
        self.assertIn('language', resp.json())
        draft.refresh_from_db()
        self.assertEqual(draft.status, 'draft')

    def test_hy_only_creator_profile_lists_no_hy_jokes(self):
        resp = self.client.get(f'/api/v1/creators/{self.creator.id}/profile/')
        if resp.status_code == 200:
            self.assertNotIn(self.hy_only.id, {j['id'] for j in resp.json()['jokes']})
        else:
            self.assertEqual(resp.status_code, 404)

    def test_tier_and_paywall_gates_still_hold(self):
        t2 = _joke('Contentlang mature pelican.', self.en, content_tier='tier_2')
        ids = self._ids(self.client.get('/api/v1/jokes/', {'page_size': 100}))
        self.assertNotIn(t2.id, ids)
        self.assertEqual(self.client.get(f'/api/v1/jokes/{t2.id}/').status_code, 404)


@override_settings(CONTENT_LANGUAGES='all')
class AllLanguagesTests(ContentLanguageFixture):
    """Reversibility: ``all`` serves everything again."""

    def test_everything_is_served(self):
        self.assertEqual(self.client.get(f'/api/v1/jokes/{self.hy_joke.id}/').status_code, 200)
        resp = self.client.get('/api/v1/jokes/', {'language': 'hy', 'page_size': 100})
        self.assertEqual(self._codes(resp), {'hy'})
        codes = {r['code'] for r in self.client.get('/api/v1/languages/').json()}
        self.assertTrue({'en', 'hy'} <= codes)
        self.assertNotEqual(self.client.get('/api/v1/countries/').json(), [])
        self.assertEqual(self.client.get(f'/jokes/{self.hy_joke.id}/share/').status_code, 200)
        self.assertEqual(self.client.get(f'/api/v1/packs/{self.hy_pack.slug}/').status_code, 200)

    def test_hy_joke_can_be_saved(self):
        self.client.force_authenticate(self.reader)
        resp = self.client.post('/api/v1/saved-jokes/', {'joke': self.hy_joke.id}, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_hy_submission_is_accepted(self):
        self.client.force_authenticate(self.creator)
        resp = self.client.post('/api/v1/jokes/submit/', {
            'format': 'oneliner', 'age_rating': 'family-friendly',
            'text': 'Contentlang submitted in Armenian.', 'language': 'hy',
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.content[:300])


@override_settings(CONTENT_LANGUAGES='en,hy')
class TwoLanguagesTests(ContentLanguageFixture):

    def test_both_languages_are_served_and_international_is_on(self):
        self.assertEqual(
            {r['code'] for r in self.client.get('/api/v1/languages/').json()}, {'en', 'hy'},
        )
        resp = self.client.get('/api/v1/jokes/', {'language': 'all', 'page_size': 100})
        self.assertEqual(self._codes(resp), {'en', 'hy'})
        self.assertNotEqual(self.client.get('/api/v1/countries/').json(), [])
        de, _ = Language.objects.get_or_create(code='de', defaults={'name': 'German'})
        de_joke = _joke('Contentlang German pelican.', de)
        self.assertEqual(self.client.get(f'/api/v1/jokes/{de_joke.id}/').status_code, 404)
