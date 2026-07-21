"""The custom permissions from P0.1.

The point of these is that capability is not one lump. "Can edit a
subscriber" and "can disconnect a subscriber" were the same permission until
now, which meant anyone who could fix a typo in an address could also cut
off a customer. These tests exist so that stays separated.
"""

from django.contrib.auth.models import Group, Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.billing.models import Invoice, Package, Payment
from apps.network.models import Router
from apps.users.models import User
from apps.users.roles import sync_roles

from .forms import SubscriberForm
from .models import Subscriber

TEST_KEY = 'Xzvm28uurts1tnEdyEt3hqZjDrUZK8st2st0DuevKJc='


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class PermissionTestCase(TestCase):

    def setUp(self):
        sync_roles()
        self.router = Router(name='r1', host='10.0.0.1', username='api')
        self.router.set_password('pw')
        self.router.save()
        self.package = Package.objects.create(
            name='Home 10M', download_kbps=10000, upload_kbps=5000, price='1000')
        self.other_package = Package.objects.create(
            name='Home 20M', download_kbps=20000, upload_kbps=10000, price='2000')

        self.sub = Subscriber(
            account_no='1001', name='Kamrul', phone='017', address='Dhaka',
            connection_type=Subscriber.Connection.PPPOE,
            pppoe_username='kamrul', router=self.router, package=self.package,
            service_state=Subscriber.State.ACTIVE,
            expires_at=timezone.now() + timezone.timedelta(days=10))
        self.sub.set_pppoe_password('pw')
        self.sub.save()

    def user_with(self, *codenames):
        user = User.objects.create_user(
            f'u{User.objects.count()}@example.com', 'pw-Str0ng!23')
        for entry in codenames:
            app_label, codename = entry.split('.', 1)
            user.user_permissions.add(Permission.objects.get(
                content_type__app_label=app_label, codename=codename))
        return User.objects.get(pk=user.pk)  # drop the permission cache


class SuspendPermissionTests(PermissionTestCase):

    def test_change_subscriber_alone_cannot_suspend(self):
        """The whole reason this permission exists."""
        user = self.user_with('subscribers.change_subscriber',
                              'subscribers.view_subscriber')
        self.client.force_login(user)

        self.client.post(
            reverse('subscribers:change-state', args=[self.sub.pk, 'suspended']),
            {'reason': 'test'})

        self.sub.refresh_from_db()
        self.assertEqual(self.sub.service_state, Subscriber.State.ACTIVE)

    def test_suspend_permission_allows_it(self):
        user = self.user_with('subscribers.suspend_subscriber',
                              'subscribers.view_subscriber')
        self.client.force_login(user)

        self.client.post(
            reverse('subscribers:change-state', args=[self.sub.pk, 'suspended']),
            {'reason': 'non-payment'})

        self.sub.refresh_from_db()
        self.assertEqual(self.sub.service_state, Subscriber.State.SUSPENDED)

    def test_suspend_permission_does_not_allow_termination(self):
        """Terminating tears their config off the router. Separate decision."""
        user = self.user_with('subscribers.suspend_subscriber',
                              'subscribers.view_subscriber')
        self.client.force_login(user)

        self.client.post(
            reverse('subscribers:change-state',
                    args=[self.sub.pk, 'terminated']),
            {'reason': 'test'})

        self.sub.refresh_from_db()
        self.assertNotEqual(self.sub.service_state,
                            Subscriber.State.TERMINATED)

    def test_terminate_permission_allows_it(self):
        user = self.user_with('subscribers.terminate_subscriber',
                              'subscribers.view_subscriber')
        self.client.force_login(user)

        self.client.post(
            reverse('subscribers:change-state',
                    args=[self.sub.pk, 'terminated']),
            {'reason': 'moved away'})

        self.sub.refresh_from_db()
        self.assertEqual(self.sub.service_state, Subscriber.State.TERMINATED)

    def test_manager_can_suspend_but_not_terminate(self):
        user = User.objects.create_user('mgr@example.com', 'pw-Str0ng!23')
        user.groups.add(Group.objects.get(name='manager'))
        user = User.objects.get(pk=user.pk)

        self.assertTrue(user.has_perm('subscribers.suspend_subscriber'))
        self.assertFalse(user.has_perm('subscribers.terminate_subscriber'))

    def test_collector_can_do_neither(self):
        user = User.objects.create_user('col@example.com', 'pw-Str0ng!23')
        user.groups.add(Group.objects.get(name='collector'))
        user = User.objects.get(pk=user.pk)

        self.assertFalse(user.has_perm('subscribers.suspend_subscriber'))
        self.assertFalse(user.has_perm('subscribers.terminate_subscriber'))


class PackagePermissionTests(PermissionTestCase):

    def _form_data(self, package):
        return {
            'account_no': self.sub.account_no, 'name': self.sub.name,
            'phone': self.sub.phone, 'address': self.sub.address,
            'connection_type': Subscriber.Connection.PPPOE,
            'pppoe_username': self.sub.pppoe_username,
            'pppoe_password': 'pw',
            'router': self.router.pk, 'package': package.pk,
            'grace_days': 3,
        }

    def test_without_permission_the_package_field_is_disabled(self):
        user = self.user_with('subscribers.change_subscriber')

        form = SubscriberForm(instance=self.sub, user=user)

        self.assertTrue(form.fields['package'].disabled)

    def test_without_permission_a_package_change_is_ignored(self):
        user = self.user_with('subscribers.change_subscriber')

        form = SubscriberForm(self._form_data(self.other_package),
                              instance=self.sub, user=user)

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['package'], self.package)

    def test_with_permission_the_package_can_change(self):
        user = self.user_with('subscribers.change_subscriber',
                              'subscribers.change_package')

        form = SubscriberForm(self._form_data(self.other_package),
                              instance=self.sub, user=user)

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['package'], self.other_package)

    def test_creating_a_subscriber_still_picks_a_package(self):
        """The gate is on *changing* a package, not on choosing one."""
        user = self.user_with('subscribers.add_subscriber')

        form = SubscriberForm(user=user)

        self.assertTrue(form.fields['package'].disabled)


class WaiveInvoiceTests(PermissionTestCase):

    def setUp(self):
        super().setUp()
        self.invoice = Invoice.objects.create(
            number='ISP-2026-000001', subscriber=self.sub,
            due_date=timezone.localdate(), subtotal='1000', total='1000')

    def test_view_invoice_alone_cannot_void(self):
        user = self.user_with('billing.view_invoice')
        self.client.force_login(user)

        response = self.client.post(
            reverse('billing:void-invoice', args=[self.invoice.pk]),
            {'reason': 'test'})

        self.assertEqual(response.status_code, 403)
        self.invoice.refresh_from_db()
        self.assertNotEqual(self.invoice.status, Invoice.Status.VOID)

    def test_waive_permission_allows_voiding(self):
        user = self.user_with('billing.waive_invoice', 'billing.view_invoice')
        self.client.force_login(user)

        self.client.post(
            reverse('billing:void-invoice', args=[self.invoice.pk]),
            {'reason': 'duplicate invoice raised in error'})

        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.VOID)

    def test_voiding_requires_a_reason(self):
        user = self.user_with('billing.waive_invoice', 'billing.view_invoice')
        self.client.force_login(user)

        self.client.post(
            reverse('billing:void-invoice', args=[self.invoice.pk]),
            {'reason': ''})

        self.invoice.refresh_from_db()
        self.assertNotEqual(self.invoice.status, Invoice.Status.VOID)

    def test_an_invoice_with_payments_cannot_be_voided(self):
        """Voiding it would erase a record of money actually received."""
        user = self.user_with('billing.waive_invoice', 'billing.view_invoice')
        Payment.objects.create(invoice=self.invoice, amount='500',
                               method=Payment.Method.CASH, received_by=user)
        self.client.force_login(user)

        self.client.post(
            reverse('billing:void-invoice', args=[self.invoice.pk]),
            {'reason': 'trying to erase a payment'})

        self.invoice.refresh_from_db()
        self.assertNotEqual(self.invoice.status, Invoice.Status.VOID)


class RouterCredentialTests(PermissionTestCase):

    def test_credential_fields_are_readonly_without_the_permission(self):
        from apps.network.admin import CREDENTIAL_FIELDS, RouterAdmin
        from django.contrib import admin as django_admin

        request = type('R', (), {
            'user': self.user_with('network.change_router')})()
        router_admin = RouterAdmin(Router, django_admin.site)

        readonly = router_admin.get_readonly_fields(request, self.router)

        for field in CREDENTIAL_FIELDS:
            self.assertIn(field, readonly)

    def test_credential_fields_are_editable_with_it(self):
        from apps.network.admin import CREDENTIAL_FIELDS, RouterAdmin
        from django.contrib import admin as django_admin

        request = type('R', (), {
            'user': self.user_with('network.change_router',
                                   'network.change_router_credentials')})()
        router_admin = RouterAdmin(Router, django_admin.site)

        readonly = router_admin.get_readonly_fields(request, self.router)

        for field in CREDENTIAL_FIELDS:
            self.assertNotIn(field, readonly)

    def test_the_stored_password_is_never_rendered_into_the_form(self):
        from apps.network.admin import RouterAdminForm

        form = RouterAdminForm(instance=self.router)

        self.assertNotIn('lab-secret', str(form))
        self.assertNotIn('pw', form.fields['new_password'].initial or '')

    def test_a_blank_password_keeps_the_existing_one(self):
        from apps.network.admin import RouterAdminForm

        form = RouterAdminForm({
            'name': 'r1', 'host': '10.0.0.1', 'api_port': 8728,
            'username': 'api', 'new_password': '',
            'max_writes_per_minute': 60,
        }, instance=self.router)

        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        self.router.refresh_from_db()
        self.assertEqual(self.router.get_password(), 'pw')
