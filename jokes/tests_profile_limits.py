"""Profile PATCH length limits return a 400, never a truncation or a 500 (QA-018, QA-019; D-14).

- ``display_name`` over 50 code points (after trimming) used to be silently cut to 50.
- ``bio`` had no server limit (the column says 500).
- ``first_name`` / ``last_name`` over 150 reached the database and raised a 500.
Every rejection names the field and leaves the stored value unchanged.
"""
from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

User = get_user_model()

PROFILE_URL = '/api/v1/users/me/profile/'


class ProfileLengthLimitTests(APITestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username='limits@example.com', email='limits@example.com', password='pw12345!',
            first_name='Ann', last_name='Lee',
        )
        cls.user.profile.display_name = 'Original'
        cls.user.profile.bio = 'Original bio'
        cls.user.profile.save()

    def setUp(self):
        self.client.force_authenticate(self.user)

    def _patch(self, **data):
        return self.client.patch(PROFILE_URL, data, format='json')

    def test_display_name_of_exactly_50_is_accepted(self):
        resp = self._patch(display_name='a' * 50)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data['display_name'], 'a' * 50)

    def test_display_name_counts_code_points_and_trims_first(self):
        armenian = 'Ա' * 50  # 50 code points, 100 UTF-8 bytes
        resp = self._patch(display_name=f'  {armenian}  ')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data['display_name'], armenian)

    def test_display_name_of_51_is_rejected_and_kept(self):
        resp = self._patch(display_name='a' * 51)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.data['display_name'], ['Display name can be at most 50 characters.'])
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.display_name, 'Original')

    def test_invisible_only_display_name_is_rejected_and_kept(self):
        """Zero-width spaces, BOM, bidi marks and fillers render as a blank name."""
        for value in ('\u200b\u200b', '\u200b \u200d', '\ufeff', '\u200e\u200f', '\u3164', '\u2800'):
            with self.subTest(value=ascii(value)):
                resp = self._patch(display_name=value)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertEqual(resp.data['display_name'], ["Display name can't be blank."])
                self.user.profile.refresh_from_db()
                self.assertEqual(self.user.profile.display_name, 'Original')

    def test_names_with_visible_text_and_joiners_are_accepted(self):
        for value in ('Ann\u200bLee', '\U0001F468\u200d\U0001F373', 'Արամ'):
            with self.subTest(value=ascii(value)):
                resp = self._patch(display_name=value)
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual(resp.data['display_name'], value)

    def test_bio_over_500_is_rejected_and_kept(self):
        self.assertEqual(self._patch(bio='b' * 500).status_code, 200)
        self._patch(bio='Original bio')
        resp = self._patch(bio='b' * 501)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.data['bio'], ['Bio can be at most 500 characters.'])
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.bio, 'Original bio')

    def test_first_and_last_name_over_150_are_400_not_500(self):
        for field in ('first_name', 'last_name'):
            with self.subTest(field=field):
                resp = self._patch(**{field: 'n' * 151})
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn(field, resp.data)
        self.user.refresh_from_db()
        self.assertEqual((self.user.first_name, self.user.last_name), ('Ann', 'Lee'))

    def test_one_bad_field_saves_nothing(self):
        resp = self._patch(display_name='Renamed', bio='b' * 501)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.display_name, 'Original')
