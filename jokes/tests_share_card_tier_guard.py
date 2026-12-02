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

from django.core.management import call_command
from django.test import TestCase, override_settings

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
