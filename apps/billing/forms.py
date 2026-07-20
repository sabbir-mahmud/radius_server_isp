from django import forms

from apps.core.forms import TailwindModelForm

from .models import Package


class PackageForm(TailwindModelForm):
    class Meta:
        model = Package
        fields = [
            'name',
            'download_kbps', 'upload_kbps',
            'burst_download_kbps', 'burst_upload_kbps',
            'price', 'billing_cycle_days', 'is_active',
        ]
        labels = {
            'download_kbps': 'Download (kbps)',
            'upload_kbps': 'Upload (kbps)',
            'burst_download_kbps': 'Burst download (kbps)',
            'burst_upload_kbps': 'Burst upload (kbps)',
            'billing_cycle_days': 'Billing cycle (days)',
        }
        help_texts = {
            'download_kbps': 'What the subscriber downloads at.',
            'upload_kbps': 'What the subscriber uploads at.',
            'billing_cycle_days': 'Days of service one payment buys.',
        }

    def clean(self):
        cleaned = super().clean()
        down = cleaned.get('download_kbps')
        up = cleaned.get('upload_kbps')

        # Not an error — asymmetric-upstream plans are legitimate — but on a
        # residential ISP an upload above download is nearly always the
        # rate-limit direction being entered backwards.
        if down and up and up > down:
            self.add_error(
                'upload_kbps',
                'Upload is higher than download. Check these are not reversed — '
                'RouterOS writes rate limits as upload/download.',
            )

        for burst, base in (('burst_download_kbps', 'download_kbps'),
                            ('burst_upload_kbps', 'upload_kbps')):
            burst_value = cleaned.get(burst)
            base_value = cleaned.get(base)
            if burst_value and base_value and burst_value < base_value:
                self.add_error(burst, 'Burst cannot be lower than the base rate.')

        return cleaned


class PaymentForm(TailwindModelForm):
    """Payment capture, built for a collector on a phone at a door."""

    class Meta:
        from .models import Payment

        model = Payment
        fields = ['amount', 'method', 'reference', 'note']
        labels = {'reference': 'Transaction ID'}

    def __init__(self, *args, invoice=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.invoice = invoice
        if invoice is not None:
            # pre-fill the outstanding balance: the common case is paying it
            self.fields['amount'].initial = invoice.balance

        # A collector at a door is nearly always taking cash. Defaulting to it
        # removes a tap from the flow; anything else is an explicit choice.
        self.fields['method'].initial = 'cash'
        self.fields['method'].choices = [
            c for c in self.fields['method'].choices if c[0]
        ]

        self.fields['reference'].required = False
        self.fields['note'].required = False

    def clean_amount(self):
        amount = self.cleaned_data['amount']
        if amount <= 0:
            raise forms.ValidationError('Amount must be more than zero.')
        if self.invoice and amount > self.invoice.balance * 2:
            raise forms.ValidationError(
                f'That is more than twice the {self.invoice.balance} balance. '
                f'Check the amount.')
        return amount

    def clean(self):
        cleaned = super().clean()
        method = cleaned.get('method')
        reference = (cleaned.get('reference') or '').strip()

        # cash has no transaction id; everything else should have one, or
        # reconciling the day's takings becomes guesswork
        if method and method not in ('cash', 'adjustment') and not reference:
            self.add_error('reference',
                           'Required for bKash, Nagad and bank transfers.')
        return cleaned
