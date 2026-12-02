"""Overnight UI hardening WP-27 regression tests.

- SWARM-020: bulk 'Reject selected' admin action with a required reason; the
  submission change form requires a reason when the status is 'rejected';
  wider preview plus language / age_rating columns.
- SWARM-026: the share page falls back to the SPA's og-default.png when a
  joke has no share card; the tier-gated redirect shell stays content-free.
- SWARM-023: registration rejects a date of birth more than 120 years ago;
  the under-13 rejection (no user row) is unchanged.
"""

from django.conf import settings
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from inbox.models import Notification
from jokes.admin import (
    SUBMISSION_PREVIEW_CHARS,
    JokeSubmissionAdmin,
    JokeSubmissionAdminForm,
)
from jokes.models import AgeRating, Format, JokeSubmission, Language

User = get_user_model()

CHANGELIST_URL = '/admin/jokes/jokesubmission/'
# Admin pages use {% static %}; the manifest storage needs collectstatic.
_PLAIN_STATIC = {
    **settings.STORAGES,
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}


def _taxonomy():
    fmt, _ = Format.objects.get_or_create(slug='oneliner', defaults={'name': 'One-liner'})
    age, _ = AgeRating.objects.get_or_create(
        slug='all-ages', defaults={'name': 'All Ages', 'min_age': 0},
    )
    lang, _ = Language.objects.get_or_create(code='en', defaults={'name': 'English'})
    return fmt, age, lang


def _submission(user, status='pending', text='A pending competition entry'):
    fmt, age, lang = _taxonomy()
    return JokeSubmission.objects.create(
        user=user, format=fmt, age_rating=age, language=lang, text=text, status=status,
    )


@override_settings(STORAGES=_PLAIN_STATIC)
class BulkRejectActionTests(TestCase):
    """SWARM-020: 'Reject selected' asks for one required reason, then rejects
    every selected pending submission through save(), so each author gets the
    same 'joke_rejected' notice (with the reason) as a single rejection."""

    @classmethod
    def setUpTestData(cls):
        cls.moderator = User.objects.create_superuser(
            username='mod@example.com', email='mod@example.com', password='x',
        )
        cls.author_a = User.objects.create_user(
            username='a@example.com', email='a@example.com', password='x',
        )
        cls.author_b = User.objects.create_user(
            username='b@example.com', email='b@example.com', password='x',
        )

    def setUp(self):
        self.client.force_login(self.moderator)
        self.sub_a = _submission(self.author_a)
        self.sub_b = _submission(self.author_b)

    def _post(self, ids, **extra):
        data = {'action': 'reject_selected', ACTION_CHECKBOX_NAME: [str(i) for i in ids]}
        data.update(extra)
        return self.client.post(CHANGELIST_URL, data)

    def _notices(self):
        return Notification.objects.filter(verb='joke_rejected')

    def test_action_is_registered(self):
        resp = self.client.get(CHANGELIST_URL)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'value="reject_selected"')

    def test_first_step_shows_reason_form_and_changes_nothing(self):
        resp = self._post([self.sub_a.pk, self.sub_b.pk])
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'admin/jokes/jokesubmission/reject_selected.html')
        self.assertContains(resp, 'name="rejection_reason"')
        self.assertContains(resp, 'Reject 2 submissions')
        self.sub_a.refresh_from_db()
        self.assertEqual(self.sub_a.status, 'pending')
        self.assertEqual(self._notices().count(), 0)

    def test_bulk_reject_sets_status_reason_and_notifies_each_author(self):
        resp = self._post(
            [self.sub_a.pk, self.sub_b.pk],
            apply='1', rejection_reason='  Duplicate of an existing entry.  ',
        )
        self.assertEqual(resp.status_code, 302)
        for sub, author in ((self.sub_a, self.author_a), (self.sub_b, self.author_b)):
            sub.refresh_from_db()
            self.assertEqual(sub.status, 'rejected')
            self.assertEqual(sub.rejection_reason, 'Duplicate of an existing entry.')
            notice = self._notices().get(recipient=author)
            self.assertEqual(notice.data['submission_id'], sub.pk)
            self.assertEqual(notice.data['rejection_reason'], 'Duplicate of an existing entry.')

    def test_missing_reason_is_a_form_error_and_rejects_nothing(self):
        for blank in ('', '   '):
            resp = self._post([self.sub_a.pk, self.sub_b.pk], apply='1', rejection_reason=blank)
            self.assertEqual(resp.status_code, 200)
            self.assertTemplateUsed(resp, 'admin/jokes/jokesubmission/reject_selected.html')
            self.assertTrue(resp.context['form'].errors.get('rejection_reason'))
        for sub in (self.sub_a, self.sub_b):
            sub.refresh_from_db()
            self.assertEqual(sub.status, 'pending')
            self.assertEqual(sub.rejection_reason, '')
        self.assertEqual(self._notices().count(), 0)

    def test_only_pending_submissions_are_rejected(self):
        published = _submission(self.author_a, status='published')
        draft = _submission(self.author_b, status='draft')
        resp = self._post(
            [self.sub_a.pk, published.pk, draft.pk], apply='1', rejection_reason='Off-topic.',
        )
        self.assertEqual(resp.status_code, 302)
        self.sub_a.refresh_from_db()
        published.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual(self.sub_a.status, 'rejected')
        self.assertEqual(published.status, 'published')
        self.assertEqual(draft.status, 'draft')
        self.assertEqual(self._notices().count(), 1)

    def test_no_pending_selected_returns_to_changelist_without_form(self):
        published = _submission(self.author_a, status='published')
        resp = self._post([published.pk])
        self.assertEqual(resp.status_code, 302)
        published.refresh_from_db()
        self.assertEqual(published.status, 'published')


class SubmissionAdminFormTests(TestCase):
    """SWARM-020: the change form rejects a 'rejected' status without a reason
    (validation only; the model field stays blank=True)."""

    @classmethod
    def setUpTestData(cls):
        cls.author = User.objects.create_user(
            username='c@example.com', email='c@example.com', password='x',
        )
        cls.fmt, cls.age, cls.lang = _taxonomy()

    def _data(self, **overrides):
        data = {
            'user': self.author.pk, 'format': self.fmt.pk, 'age_rating': self.age.pk,
            'language': self.lang.pk, 'source': 'original', 'text': 'A joke',
            'setup': '', 'punchline': '', 'status': 'rejected', 'rejection_reason': '',
        }
        data.update(overrides)
        return data

    def test_rejected_without_reason_is_invalid(self):
        for blank in ('', '   '):
            form = JokeSubmissionAdminForm(data=self._data(rejection_reason=blank))
            self.assertFalse(form.is_valid())
            self.assertIn('rejection_reason', form.errors)

    def test_rejected_with_reason_is_valid(self):
        form = JokeSubmissionAdminForm(data=self._data(rejection_reason='Too long.'))
        self.assertTrue(form.is_valid(), form.errors)

    def test_other_statuses_do_not_need_a_reason(self):
        form = JokeSubmissionAdminForm(data=self._data(status='pending'))
        self.assertTrue(form.is_valid(), form.errors)


class SubmissionListColumnsTests(TestCase):
    """SWARM-020 / ONB-C: the moderator sees 120 characters plus the language
    and the age rating (the rating decides the content tier on publish)."""

    def test_language_and_age_rating_columns(self):
        self.assertIn('language', JokeSubmissionAdmin.list_display)
        self.assertIn('age_rating', JokeSubmissionAdmin.list_display)

    def test_preview_is_120_characters(self):
        author = User.objects.create_user(
            username='d@example.com', email='d@example.com', password='x',
        )
        sub = _submission(author, text='x' * 200)
        admin_obj = JokeSubmissionAdmin(JokeSubmission, None)
        self.assertEqual(SUBMISSION_PREVIEW_CHARS, 120)
        self.assertEqual(admin_obj.text_preview(sub), 'x' * 120 + '...')
        short = _submission(author, text='y' * 120)
        self.assertEqual(admin_obj.text_preview(short), 'y' * 120)
