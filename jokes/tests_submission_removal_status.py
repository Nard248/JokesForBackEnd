"""The Studio must show a taken-down joke as removed, with the appeal deadline.

A takedown (ContentReportAdmin.take_down_joke) flips Joke.is_removed but leaves
the author's JokeSubmission at status='published'. `/jokes/my-drafts/` used to
expose nothing about the removal, so the Studio card and the submission page
told the author the joke was live and offered no appeal. The submission
serializer now carries additive, read-only `published_joke_id`, `is_removed`,
`removed_at`, `removal_reason` (the statement-of-reasons slug from the notice)
and `appeal_deadline` (removed_at + 14 days).
"""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.admin.sites import AdminSite
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory, TestCase
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from jokes.admin import ContentReportAdmin
from jokes.models import ContentReport, Joke, JokeSubmission
from jokes.tests_media import _taxonomy, make_user


def _admin_request(user):
    req = RequestFactory().post('/')
    req.user = user
    req.session = {}
    req._messages = FallbackStorage(req)
    return req


class SubmissionRemovalStatusTests(TestCase):
    def setUp(self):
        self.fmt, self.age, self.lang = _taxonomy()
        self.author = make_user('author@example.com')
        self.moderator = make_user('moderator@example.com')
        self.client = APIClient()
        self.client.force_authenticate(self.author)

    def _published(self, text):
        with patch('jokes.models.Joke._generate_share_image'):
            joke = Joke.objects.create(
                text=text, format=self.fmt, age_rating=self.age, language=self.lang,
                content_tier='tier_1', creator=self.author,
            )
        submission = JokeSubmission.objects.create(
            user=self.author, format=self.fmt, age_rating=self.age, language=self.lang,
            text=text, status='published', published_joke=joke,
        )
        return joke, submission

    def _take_down(self, joke, reason='harassment', description='internal-only note'):
        reporter = make_user(f'reporter-{joke.pk}@example.com')
        ContentReport.objects.create(
            reporter=reporter, joke=joke, reason=reason,
            description=description, status='pending',
        )
        ContentReportAdmin(ContentReport, AdminSite()).take_down_joke(
            _admin_request(self.moderator), ContentReport.objects.filter(joke=joke),
        )
        return Joke.all_objects.get(pk=joke.pk)

    def _list_row(self, submission_id):
        resp = self.client.get('/api/v1/jokes/my-drafts/')
        self.assertEqual(resp.status_code, 200)
        return next(r for r in resp.data['results'] if r['id'] == submission_id)

    def test_taken_down_joke_reports_removal_on_list_and_detail(self):
        joke, submission = self._published('Removed one')
        joke = self._take_down(joke, reason='harassment')

        row = self._list_row(submission.pk)
        detail = self.client.get(f'/api/v1/jokes/my-drafts/{submission.pk}/')
        self.assertEqual(detail.status_code, 200)

        for payload in (row, detail.data):
            # status is unchanged: the contract stays additive.
            self.assertEqual(payload['status'], 'published')
            self.assertEqual(payload['published_joke_id'], joke.pk)
            self.assertIs(payload['is_removed'], True)
            self.assertEqual(parse_datetime(payload['removed_at']), joke.removed_at)
            self.assertEqual(
                parse_datetime(payload['appeal_deadline']),
                joke.removed_at + timedelta(days=14),
            )
            # The reason is the notice's statement-of-reasons slug, never the
            # reporter's free-text description.
            self.assertEqual(payload['removal_reason'], 'harassment')
            self.assertNotIn('internal-only note', str(payload))

    def test_live_joke_is_not_removed(self):
        joke, submission = self._published('Still live')
        row = self._list_row(submission.pk)
        self.assertEqual(row['published_joke_id'], joke.pk)
        self.assertIs(row['is_removed'], False)
        self.assertIsNone(row['removed_at'])
        self.assertIsNone(row['removal_reason'])
        self.assertIsNone(row['appeal_deadline'])

    def test_unpublished_draft_has_no_published_joke(self):
        draft = JokeSubmission.objects.create(
            user=self.author, format=self.fmt, age_rating=self.age, language=self.lang,
            text='', status='draft',
        )
        row = self._list_row(draft.pk)
        self.assertIsNone(row['published_joke_id'])
        self.assertIs(row['is_removed'], False)
        self.assertIsNone(row['appeal_deadline'])

    def test_removal_without_takedown_timestamp_has_no_deadline(self):
        """A removal that did not go through the takedown action has no
        removed_at, so (like the appeal endpoint) it offers no deadline."""
        joke, submission = self._published('Hand-removed')
        Joke.all_objects.filter(pk=joke.pk).update(is_removed=True, removed_at=None)
        row = self._list_row(submission.pk)
        self.assertIs(row['is_removed'], True)
        self.assertIsNone(row['removed_at'])
        self.assertIsNone(row['appeal_deadline'])
        self.assertIsNone(row['removal_reason'])

    def test_other_users_submission_stays_invisible(self):
        joke, submission = self._published('Not yours')
        self._take_down(joke)
        stranger = make_user('stranger@example.com')
        client = APIClient()
        client.force_authenticate(stranger)
        self.assertEqual(
            client.get(f'/api/v1/jokes/my-drafts/{submission.pk}/').status_code, 404,
        )
        listed = client.get('/api/v1/jokes/my-drafts/')
        self.assertEqual(listed.status_code, 200)
        self.assertNotIn(submission.pk, [r['id'] for r in listed.data['results']])
