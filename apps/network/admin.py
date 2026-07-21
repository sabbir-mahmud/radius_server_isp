from django import forms
from django.contrib import admin

from .models import Router, ServiceEvent

# Fields that decide who can log into a customer-facing device. Changing any
# of them is a different act from renaming a router or toggling dry-run.
CREDENTIAL_FIELDS = ['host', 'api_port', 'use_tls', 'username', 'new_password']


class RouterAdminForm(forms.ModelForm):
    """Router editing, with a write-only password field.

    The stored password is encrypted and never rendered back — a credential
    that appears in a form field is a credential in browser history, in
    screenshots and in whatever the operator's password manager decides to
    do with it.
    """

    new_password = forms.CharField(
        required=False, widget=forms.PasswordInput(render_value=False),
        help_text='Leave blank to keep the current password.',
    )

    class Meta:
        model = Router
        fields = ['name', 'pop', 'host', 'api_port', 'use_tls', 'username',
                  'enabled', 'dry_run', 'enforcement_enabled',
                  'max_writes_per_minute']

    def save(self, commit=True):
        router = super().save(commit=False)
        password = self.cleaned_data.get('new_password')
        if password:
            router.set_password(password)
        if commit:
            router.save()
        return router


@admin.register(Router)
class RouterAdmin(admin.ModelAdmin):
    form = RouterAdminForm
    list_display = ['name', 'host', 'status', 'enabled', 'dry_run',
                    'enforcement_enabled', 'last_seen']
    list_filter = ['status', 'enabled', 'dry_run', 'enforcement_enabled']
    search_fields = ['name', 'host']

    def get_readonly_fields(self, request, obj=None):
        readonly = ['status', 'last_seen', 'routeros_version', 'board_name']

        # Without the credentials permission the connection details are
        # visible but frozen. Django re-checks readonly fields on POST, so
        # this is an actual guard rather than a UI hint.
        if not request.user.has_perm('network.change_router_credentials'):
            readonly += CREDENTIAL_FIELDS

        return readonly


@admin.register(ServiceEvent)
class ServiceEventAdmin(admin.ModelAdmin):
    """Read-only: the log records what happened, it is not a place to edit."""

    list_display = ['created_at', 'action', 'subject_type', 'subject_label',
                    'actor', 'is_automatic', 'succeeded']
    list_filter = ['action', 'subject_type', 'is_automatic', 'succeeded']
    search_fields = ['subject_label', 'reason']
    date_hierarchy = 'created_at'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
