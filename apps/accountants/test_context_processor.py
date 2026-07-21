"""The company-profile context processor.

This ran on every request and assumed the profile was always `id=1`. SQLite
made that look true — the first insert into a fresh table is always rowid 1 —
so the bug was invisible until the suite ran on PostgreSQL, where sequences
advance independently of which rows survive.

The failure it caused in production would have been total: one deleted
profile row and every page returns 500, permanently, because the recreated
row never gets id 1 again.
"""

from django.test import TestCase
from django.urls import reverse

from apps.users.models import User

from .context_processors import company_profile
from .models import CompanyProfile


class CompanyProfileContextTests(TestCase):

    def test_creates_a_profile_when_none_exists(self):
        self.assertEqual(CompanyProfile.objects.count(), 0)

        context = company_profile(request=None)

        self.assertIsNotNone(context['profile'])
        self.assertEqual(CompanyProfile.objects.count(), 1)

    def test_reuses_the_existing_profile(self):
        existing = CompanyProfile.objects.create(
            name='Acme ISP', city='Dhaka', state='Dhaka', country='Bangladesh')

        context = company_profile(request=None)

        self.assertEqual(context['profile'], existing)
        self.assertEqual(CompanyProfile.objects.count(), 1)

    def test_works_when_the_profile_is_not_id_1(self):
        """The actual bug: any primary key other than 1 used to 500."""
        first = CompanyProfile.objects.create(
            name='Old', city='x', state='y', country='z')
        CompanyProfile.objects.create(
            name='Current', city='x', state='y', country='z')
        first.delete()

        context = company_profile(request=None)

        self.assertEqual(context['profile'].name, 'Current')
        self.assertNotEqual(context['profile'].pk, 1)

    def test_a_page_renders_when_the_profile_is_not_id_1(self):
        """End to end, because this ran on every single request."""
        first = CompanyProfile.objects.create(
            name='Old', city='x', state='y', country='z')
        CompanyProfile.objects.create(
            name='Current', city='x', state='y', country='z')
        first.delete()

        user = User.objects.create_superuser('root@example.com', 'pw-Str0ng!23')
        self.client.force_login(user)

        response = self.client.get(reverse('subscribers:list'))

        self.assertEqual(response.status_code, 200)

    def test_does_not_create_a_duplicate_on_every_call(self):
        company_profile(request=None)
        company_profile(request=None)
        company_profile(request=None)

        self.assertEqual(CompanyProfile.objects.count(), 1)
