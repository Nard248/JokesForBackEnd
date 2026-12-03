"""Share cards are generated for tier_1 jokes only (D-23, SWARM-026).

A share card is a public, unauthenticated PNG that renders the joke text at a
guessable path, so a tier_2 (mature) or tier_3 card would put that text
outside the age gate. The renderer is mocked (as the other share-card tests
do) so these tests only assert whether generation is attempted.
"""
import shutil
import tempfile
from io import StringIO
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.test import TestCase, override_settings

from jokes import tests_international_corpus as intl
from jokes.models import AgeRating, Format, Joke, Language

_MEDIA_ROOT = tempfile.mkdtemp()


@override_settings(MEDIA_ROOT=_MEDIA_ROOT)
class ShareCardTierGuardTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(_MEDIA_ROOT, ignore_errors=True)

    def setUp(self):
        self.fmt, _ = Format.objects.get_or_create(slug='oneliner', defaults={'name': 'One-liner'})
        self.age, _ = AgeRating.objects.get_or_create(slug='all-ages', defaults={'name': 'All Ages'})
        self.lang, _ = Language.objects.get_or_create(code='en', defaults={'name': 'English'})

    def _create(self, tier, text='a tiered joke'):
        return Joke.objects.create(
            text=text, format=self.fmt, age_rating=self.age, language=self.lang,
            content_tier=tier,
        )

    def test_tier_2_joke_saved_does_not_render_a_card(self):
        with patch('jokes.models.Joke._generate_share_image') as render:
            joke = self._create('tier_2')
        render.assert_not_called()
        joke.refresh_from_db()
        self.assertFalse(joke.share_image)

    def test_tier_3_joke_saved_does_not_render_a_card(self):
        with patch('jokes.models.Joke._generate_share_image') as render:
            joke = self._create('tier_3')
        render.assert_not_called()
        joke.refresh_from_db()
        self.assertFalse(joke.share_image)

    def test_tier_2_text_edit_does_not_render_a_card(self):
        with patch('jokes.models.Joke._generate_share_image') as render:
            joke = self._create('tier_2')
            joke.text = 'an edited mature joke'
            joke.save()
        render.assert_not_called()

    def test_tier_1_joke_saved_renders_a_card(self):
        with patch('jokes.models.Joke._generate_share_image') as render:
            self._create('tier_1')
        render.assert_called_once()

    def test_regenerate_share_image_is_a_noop_for_tier_2(self):
        with patch('jokes.models.Joke._generate_share_image'):
            joke = self._create('tier_2')
        with patch('jokes.models.Joke._generate_share_image') as render:
            joke.regenerate_share_image()
        render.assert_not_called()
        joke.refresh_from_db()
        self.assertFalse(joke.share_image)

    def test_regenerate_share_image_renders_for_tier_1(self):
        with patch('jokes.models.Joke._generate_share_image'):
            joke = self._create('tier_1')
        with patch('jokes.models.Joke._generate_share_image') as render:
            joke.regenerate_share_image()
        render.assert_called_once()


@override_settings(MEDIA_ROOT=_MEDIA_ROOT)
class BackfillShareCardsTierGuardTests(TestCase):
    def setUp(self):
        self.fmt, _ = Format.objects.get_or_create(slug='oneliner', defaults={'name': 'One-liner'})
        self.age, _ = AgeRating.objects.get_or_create(slug='all-ages', defaults={'name': 'All Ages'})
        self.lang, _ = Language.objects.get_or_create(code='en', defaults={'name': 'English'})

    def _cardless(self, tier, text):
        with patch('jokes.models.Joke._generate_share_image'):
            joke = Joke.objects.create(
                text=text, format=self.fmt, age_rating=self.age, language=self.lang,
                content_tier=tier,
            )
        Joke.all_objects.filter(pk=joke.pk).update(share_image='')
        return joke

    def test_dry_run_lists_only_tier_1_and_counts_skipped(self):
        safe = self._cardless('tier_1', 'a universal joke')
        mature = self._cardless('tier_2', 'a mature joke')
        # Data migrations seed card-less jokes, so count against the DB.
        cardless = Joke.objects.filter(share_image='')
        expected_listed = cardless.filter(content_tier='tier_1').count()
        expected_skipped = cardless.exclude(content_tier='tier_1').count()
        self.assertGreaterEqual(expected_skipped, 1)
        out = StringIO()
        call_command('backfill_share_cards', stdout=out)
        output = out.getvalue()
        self.assertIn(f'{expected_listed} live joke(s) missing a share card.', output)
        self.assertIn(f'Skipped {expected_skipped} non-tier_1 joke(s)', output)
        self.assertIn(f'would regenerate joke {safe.pk} (tier_1)', output)
        self.assertNotIn(f'would regenerate joke {mature.pk} ', output)
        self.assertNotIn('(tier_2)', output)
        self.assertNotIn('(tier_3)', output)
        self.assertEqual(output.count('would regenerate joke'), expected_listed)
        self.assertIn('Dry run', output)

    def test_dry_run_with_limit_still_reports_skipped(self):
        self._cardless('tier_1', 'universal one')
        self._cardless('tier_1', 'universal two')
        self._cardless('tier_2', 'mature one')
        expected_skipped = Joke.objects.filter(share_image='').exclude(
            content_tier='tier_1').count()
        out = StringIO()
        call_command('backfill_share_cards', '--limit', '1', stdout=out)
        output = out.getvalue()
        self.assertIn('1 live joke(s) missing a share card.', output)
        self.assertIn(f'Skipped {expected_skipped} non-tier_1 joke(s)', output)
        self.assertEqual(output.count('would regenerate joke'), 1)

    def test_apply_regenerates_tier_1_only(self):
        safe = self._cardless('tier_1', 'a universal joke')
        mature = self._cardless('tier_2', 'a mature joke')
        rendered = []

        def fake_generate(joke_self):
            rendered.append(joke_self.pk)

        with patch('jokes.models.Joke._generate_share_image', autospec=True,
                   side_effect=fake_generate):
            call_command('backfill_share_cards', '--apply', stdout=StringIO())
        self.assertIn(safe.pk, rendered)
        self.assertNotIn(mature.pk, rendered)
        tiers = set(Joke.objects.filter(pk__in=rendered).values_list('content_tier', flat=True))
        self.assertEqual(tiers, {'tier_1'})


# =============================================================================
# DWP-07b: an EXISTING card is blanked when its joke leaves tier_1
# =============================================================================

def _give_card(joke):
    """Store a real card file for `joke` (as a tier_1 render would have)."""
    joke.share_image.save(f'joke-{joke.pk}.png', ContentFile(b'fake-png'), save=False)
    Joke.all_objects.filter(pk=joke.pk).update(share_image=joke.share_image.name)
    return joke.share_image.name


@override_settings(MEDIA_ROOT=_MEDIA_ROOT)
class ShareCardBlankedWhenLeavingTier1Tests(TestCase):
    def setUp(self):
        self.fmt, _ = Format.objects.get_or_create(slug='oneliner', defaults={'name': 'One-liner'})
        self.age, _ = AgeRating.objects.get_or_create(slug='all-ages', defaults={'name': 'All Ages'})
        self.lang, _ = Language.objects.get_or_create(code='en', defaults={'name': 'English'})

    def _carded(self, tier='tier_1', text='a carded joke', **extra):
        with patch('jokes.models.Joke._generate_share_image'):
            joke = Joke.objects.create(
                text=text, format=self.fmt, age_rating=self.age, language=self.lang,
                content_tier=tier, **extra,
            )
        name = _give_card(joke)
        return Joke.all_objects.get(pk=joke.pk), name

    def test_save_from_tier_1_to_tier_2_deletes_the_card(self):
        joke, name = self._carded()
        joke.content_tier = 'tier_2'
        with patch('jokes.models.Joke._generate_share_image') as render:
            joke.save()
        render.assert_not_called()
        self.assertFalse(default_storage.exists(name))
        self.assertEqual(Joke.all_objects.get(pk=joke.pk).share_image.name, '')

    def test_save_with_update_fields_still_persists_the_blank(self):
        joke, name = self._carded()
        joke.content_tier = 'tier_3'
        joke.save(update_fields=['content_tier'])
        self.assertFalse(default_storage.exists(name))
        self.assertEqual(Joke.all_objects.get(pk=joke.pk).share_image.name, '')

    def test_leftover_card_on_a_tier_2_joke_is_blanked_on_any_save(self):
        joke, name = self._carded(tier='tier_2')
        joke.text = 'still mature'
        joke.save()
        self.assertFalse(default_storage.exists(name))
        self.assertEqual(Joke.all_objects.get(pk=joke.pk).share_image.name, '')

    def test_tier_1_save_keeps_its_card(self):
        joke, name = self._carded()
        joke.punchline = 'an edit that is not the text'
        with patch('jokes.models.Joke._generate_share_image') as render:
            joke.save()
        render.assert_not_called()
        self.assertTrue(default_storage.exists(name))
        self.assertEqual(Joke.all_objects.get(pk=joke.pk).share_image.name, name)

    def test_is_removed_branch_still_blanks(self):
        joke, name = self._carded()
        joke.is_removed = True
        joke.save()
        self.assertFalse(default_storage.exists(name))
        self.assertEqual(Joke.all_objects.get(pk=joke.pk).share_image.name, '')

    def test_admin_publish_that_raises_a_dark_joke_to_tier_2_blanks_its_card(self):
        from django.contrib.admin.sites import AdminSite

        from jokes.admin import JokeAdmin
        from jokes.models import Tone
        from jokes.tests_appeals import _admin_request
        from jokes.tests_media import make_user

        dark, _ = Tone.objects.get_or_create(slug='dark', defaults={'name': 'Dark'})
        raised, raised_name = self._carded(text='a dark one', editorial_status=Joke.EDITORIAL_AI_SCREENED)
        raised.tones.add(dark)
        kept, kept_name = self._carded(text='a mild one', editorial_status=Joke.EDITORIAL_AI_SCREENED)

        JokeAdmin(Joke, AdminSite()).mark_native_reviewed(
            _admin_request(make_user('editor@example.com')),
            Joke.all_objects.filter(pk__in=[raised.pk, kept.pk]),
        )

        raised = Joke.all_objects.get(pk=raised.pk)
        self.assertEqual(raised.content_tier, 'tier_2')
        self.assertEqual(raised.share_image.name, '')
        self.assertFalse(default_storage.exists(raised_name))
        kept = Joke.all_objects.get(pk=kept.pk)
        self.assertEqual(kept.content_tier, 'tier_1')
        self.assertEqual(kept.share_image.name, kept_name)
        self.assertTrue(default_storage.exists(kept_name))

    def test_backfill_dry_run_lists_stale_cards_and_apply_blanks_them(self):
        stale, stale_name = self._carded(tier='tier_2', text='mature with an old card')
        safe, safe_name = self._carded(tier='tier_1', text='universal with a card')

        out = StringIO()
        call_command('backfill_share_cards', stdout=out)
        self.assertIn(f'would blank the card of joke {stale.pk} (tier_2)', out.getvalue())
        self.assertNotIn(f'would blank the card of joke {safe.pk} ', out.getvalue())
        self.assertTrue(default_storage.exists(stale_name))  # dry run writes nothing

        out = StringIO()
        with patch('jokes.models.Joke._generate_share_image'):
            call_command('backfill_share_cards', '--apply', '--limit', '1', stdout=out)
        self.assertIn('Blanked 1 non-tier_1 card(s); 0 failed.', out.getvalue())
        self.assertFalse(default_storage.exists(stale_name))
        self.assertEqual(Joke.all_objects.get(pk=stale.pk).share_image.name, '')
        self.assertTrue(default_storage.exists(safe_name))
        self.assertEqual(Joke.all_objects.get(pk=safe.pk).share_image.name, safe_name)


@override_settings(MEDIA_ROOT=_MEDIA_ROOT)
class ImporterMatureFloorBlanksCardTests(TestCase):
    """The importer's mature_floor is a bulk .update(): it must blank cards."""

    setUp = intl.InternationalLaunchSetTests.setUp
    run_import = intl.InternationalLaunchSetTests.run_import
    joke = intl.InternationalLaunchSetTests.joke

    def test_mature_floor_blanks_the_raised_rows_card_only(self):
        self.run_import()
        dark = self.joke(1)
        Joke.all_objects.filter(pk=dark.pk).update(content_tier='tier_1')
        dark_name = _give_card(dark)
        wholesome_name = _give_card(self.joke(0))

        self.assertIn('mature_floor=1', self.run_import())

        dark = self.joke(1)
        self.assertEqual(dark.content_tier, 'tier_2')
        self.assertEqual(dark.share_image.name, '')
        self.assertFalse(default_storage.exists(dark_name))
        self.assertEqual(self.joke(0).share_image.name, wholesome_name)
        self.assertTrue(default_storage.exists(wholesome_name))
