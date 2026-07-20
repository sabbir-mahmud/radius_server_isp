"""Shared form plumbing.

The regression here is subtle and cost real debugging time: TailwindFormMixin
used to read self.errors to add an error border, which forces a full clean
during __init__ — before a subclass has finished its own __init__. Any
clean_*() touching an attribute assigned after super().__init__() then died
with AttributeError. Error styling now happens at render time instead.
"""

from django import forms
from django.test import TestCase

from .forms import TailwindFormMixin


class _LateAttrForm(TailwindFormMixin, forms.Form):
    """Mirrors the shape of PaymentForm, which set self.invoice after super()."""

    amount = forms.IntegerField()

    def __init__(self, *args, ceiling=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.ceiling = ceiling

    def clean_amount(self):
        amount = self.cleaned_data['amount']
        if self.ceiling is not None and amount > self.ceiling:
            raise forms.ValidationError('Too much.')
        return amount


class LateInitTests(TestCase):
    def test_bound_form_does_not_validate_during_init(self):
        """Constructing a bound form must not trigger clean_*()."""
        form = _LateAttrForm({'amount': '5'}, ceiling=10)
        self.assertTrue(form.is_valid())

    def test_validation_still_runs_at_the_right_time(self):
        form = _LateAttrForm({'amount': '50'}, ceiling=10)
        self.assertFalse(form.is_valid())
        self.assertIn('amount', form.errors)

    def test_widget_classes_are_applied(self):
        form = _LateAttrForm()
        self.assertIn('rounded-card', form.fields['amount'].widget.attrs['class'])


class MonoFieldTests(TestCase):
    def test_network_values_render_monospace(self):
        class _Net(TailwindFormMixin, forms.Form):
            static_ip = forms.CharField()
            name = forms.CharField()

        form = _Net()
        self.assertIn('font-mono', form.fields['static_ip'].widget.attrs['class'])
        self.assertNotIn('font-mono', form.fields['name'].widget.attrs['class'])
