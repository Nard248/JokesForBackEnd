"""Takedown sends the DSA statement-of-reasons email to the author (D-21).

ContentReportAdmin.take_down_joke used to create only an inbox row, which iOS
users never see. It now also emails the author: subject "We removed one of
your jokes", an excerpt, the reason, the appeal deadline and a link to
FRONTEND_URL/notifications. The send fails open: removal, notice, quarantine,
audit and report resolution all happen first and are never undone by a
failed email.
"""
import shutil
import tempfile
from datetime import timedelta
from unittest.mock import patch

from django.contrib.admin.sites import AdminSite
from django.core import mail
from django.core.files.storage import default_storage
from django.test import TestCase, override_settings
from django.utils import timezone

from audit.models import AuditLog
from inbox.models import Notification
from jokes.admin import ContentReportAdmin, _takedown_excerpt
from jokes.models import ContentReport, Joke, JokeMedia
from jokes.tests_appeals import _admin_request
from jokes.tests_media import _taxonomy, make_asset, make_user

_MEDIA_ROOT = tempfile.mkdtemp()

EMAIL_SETTINGS = {
    'EMAIL_BACKEND': 'django.core.mail.backends.locmem.EmailBackend',
    'FRONTEND_URL': 'https://front.example.test',
    'MEDIA_ROOT': _MEDIA_ROOT,
}


def _joke(creator, text='Why did the scarecrow win an award? He was outstanding in his field.'):
    fmt, age, lang = _taxonomy()
    with patch('jokes.models.Joke._generate_share_image'):
        return Joke.objects.create(
            text=text, format=fmt, age_rating=age, language=lang,
            content_tier='tier_1', creator=creator,
        )


@override_settings(**EMAIL_SETTINGS)
class TakedownEmailTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(_MEDIA_ROOT, ignore_errors=True)

    def setUp(self):
        self.author = make_user('author@example.com')
        self.moderator = make_user('moderator@example.com')
        self.admin_obj = ContentReportAdmin(ContentReport, AdminSite())

    def _report(self, joke, reason='harassment', n=0):
        reporter = make_user(f'reporter{n}@example.com')
        return ContentReport.objects.create(reporter=reporter, joke=joke, reason=reason)

    def _take_down(self, joke):
        self.admin_obj.take_down_joke(
            _admin_request(self.moderator), ContentReport.objects.filter(joke=joke),
        )

    def test_takedown_emails_the_author_once_with_reason_deadline_and_link(self):
        joke = _joke(self.author)
        self._report(joke)
        self._take_down(joke)

        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, ['author@example.com'])
        self.assertEqual(msg.subject, 'We removed one of your jokes')
        body = msg.body
        self.assertIn('Reason: Harassment', body)
        removed_at = Joke.all_objects.get(pk=joke.pk).removed_at
        deadline = timezone.localtime(removed_at + timedelta(days=14))
        self.assertIn(f'{deadline.day} {deadline:%B %Y}', body)
        self.assertIn('https://front.example.test/notifications', body)
        self.assertIn('Why did the scarecrow win an award?', body)
        self.assertNotIn('[', body)
        self.assertNotIn('[', msg.subject)
        # The HTML part carries the same link.
        html = msg.alternatives[0][0]
        self.assertIn('https://front.example.test/notifications', html)

    def test_two_reports_on_one_joke_send_one_email(self):
        joke = _joke(self.author)
        self._report(joke, 'spam', 1)
        self._report(joke, 'spam', 2)
        self._take_down(joke)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Reason: Spam', mail.outbox[0].body)

    def test_already_removed_joke_is_not_emailed_again(self):
        joke = _joke(self.author)
        self._report(joke, 'spam', 1)
        self._take_down(joke)
        self._report(joke, 'spam', 2)
        self._take_down(joke)
        self.assertEqual(len(mail.outbox), 1)

    def test_author_without_verified_email_is_skipped(self):
        """is_active is this app's verified flag (see notifications.digests)."""
        self.author.is_active = False
        self.author.save(update_fields=['is_active'])
        joke = _joke(self.author)
        self._report(joke)
        self._take_down(joke)
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(Joke.all_objects.get(pk=joke.pk).is_removed)

    def test_joke_without_author_sends_nothing_and_still_removes(self):
        joke = _joke(None)
        self._report(joke)
        self._take_down(joke)
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(Joke.all_objects.get(pk=joke.pk).is_removed)

    def test_failed_send_does_not_undo_the_takedown(self):
        joke = _joke(self.author)
        asset = make_asset(self.author)
        JokeMedia.objects.create(joke=joke, asset=asset, position=0)
        old_name = asset.file.name
        report = self._report(joke)

        with patch('notifications.service.send_email', side_effect=RuntimeError('smtp down')):
            with self.assertLogs('jokes.admin', level='WARNING') as logs:
                self._take_down(joke)

        self.assertTrue(any('moderation_notice_email_failed' in line for line in logs.output))
        self.assertEqual(logs.records[0].joke_id, joke.pk)
        removed = Joke.all_objects.get(pk=joke.pk)
        self.assertTrue(removed.is_removed)
        self.assertIsNotNone(removed.removed_at)
        asset.refresh_from_db()
        self.assertIsNotNone(asset.quarantined_at)
        self.assertFalse(default_storage.exists(old_name))
        self.assertTrue(
            AuditLog.objects.filter(action='content_takedown', target_id=str(joke.pk)).exists()
        )
        report.refresh_from_db()
        self.assertEqual(report.status, 'resolved')
        self.assertTrue(
            Notification.objects.filter(recipient=self.author, verb='joke_removed').exists()
        )
        self.assertEqual(len(mail.outbox), 0)

    def test_failed_send_for_one_joke_still_emails_the_next(self):
        other_author = make_user('other-author@example.com')
        joke_a = _joke(self.author)
        joke_b = _joke(other_author)
        self._report(joke_a, 'spam', 1)
        self._report(joke_b, 'spam', 2)
        from notifications.service import send_email as real_send

        def flaky(to_email, *args, **kwargs):
            if to_email == 'author@example.com':
                raise RuntimeError('bounce')
            return real_send(to_email, *args, **kwargs)

        with patch('notifications.service.send_email', side_effect=flaky):
            with self.assertLogs('jokes.admin', level='WARNING'):
                self.admin_obj.take_down_joke(
                    _admin_request(self.moderator),
                    ContentReport.objects.filter(joke__in=[joke_a, joke_b]),
                )
        self.assertEqual([m.to for m in mail.outbox], [['other-author@example.com']])
        self.assertTrue(Joke.all_objects.get(pk=joke_a.pk).is_removed)


class TakedownExcerptTests(TestCase):
    def test_short_text_is_kept_whole_on_one_line(self):
        joke = Joke(text='Line one\nline   two')
        self.assertEqual(_takedown_excerpt(joke), 'Line one line two')

    def test_setup_wins_over_text(self):
        joke = Joke(text='full text with the punchline', setup='just the setup')
        self.assertEqual(_takedown_excerpt(joke), 'just the setup')

    def test_long_text_is_cut_to_80_code_points(self):
        joke = Joke(text='Ա' * 200)  # Armenian capital Ayb: one code point each
        excerpt = _takedown_excerpt(joke)
        self.assertEqual(len(excerpt), 80)
        self.assertTrue(excerpt.endswith('…'))
