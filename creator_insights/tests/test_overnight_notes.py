"""Creator Insights measurement notes are written in plain language (VIS-004 / COPY-011).

The notes used to read like an engineering appendix ("debounce window",
"dwell samples", "surviving edges"). They are now plain sentences, each
prefixed with the metric it explains. The keys are part of the response
contract and must stay stable (additive only).
"""
from django.contrib.auth import get_user_model
from django.test import TestCase

from creator_insights.services import MIN_AUDIENCE_SIZE, build_creator_insights

User = get_user_model()

CONTRACT_KEYS = {
    'population', 'views', 'open_rate', 'attention', 'retention', 'anonymous',
    'engagement', 'followers', 'shares', 'audience', 'time_zone',
}

JARGON = ('debounce', 'dwell', 'surviving', 'edges', 'causal', 'impression', 'user/joke')


class MeasurementNotesCopyTests(TestCase):
    def setUp(self):
        self.creator = User.objects.create_user(
            username='notes-creator', email='notes-creator@example.invalid', password='x-Strong-pass-1',
        )
        self.notes = build_creator_insights(self.creator, 'all')['measurement_notes']

    def test_existing_keys_are_kept_and_payoff_rate_is_explained(self):
        self.assertTrue(CONTRACT_KEYS.issubset(self.notes.keys()))
        self.assertIn('payoff_rate', self.notes)
        self.assertTrue(self.notes['payoff_rate'].startswith('Punchline reveal rate: '))

    def test_notes_contain_no_engineering_jargon(self):
        for key, note in self.notes.items():
            for word in JARGON:
                with self.subTest(key=key, word=word):
                    self.assertNotIn(word, note.lower())

    def test_each_note_is_prefixed_with_its_metric_name(self):
        expected = {
            'population': 'Readers: ',
            'views': 'Views: ',
            'open_rate': 'Open rate: ',
            'attention': 'Reading time: ',
            'retention': 'History: ',
            'anonymous': 'Signed-out readers: ',
            'engagement': 'Reactions, favorites and saves: ',
            'followers': 'Followers: ',
            'shares': 'Share initiations: ',
            'audience': 'Audience taste: ',
            'time_zone': 'Dates: ',
        }
        for key, prefix in expected.items():
            with self.subTest(key=key):
                self.assertTrue(self.notes[key].startswith(prefix), self.notes[key])

    def test_notes_keep_the_honesty_caveats(self):
        # Plain words, same substance: consent scope, not total audience, privacy floor, UTC days.
        self.assertIn('agreed to share analytics', self.notes['population'])
        self.assertIn('not your total audience', self.notes['population'])
        self.assertIn('not proof', self.notes['open_rate'])
        self.assertIn(f'smaller than {MIN_AUDIENCE_SIZE} readers are hidden', self.notes['audience'])
        self.assertIn('UTC', self.notes['time_zone'])
