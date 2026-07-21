# imports
from .models import CompanyProfile

DEFAULTS = {
    'name': 'Kaliganj Network',
    'city': 'Ullapara',
    'state': 'Rajshahi',
    'country': 'Bangladesh',
}


# get company profile
def company_profile(request):
    """The company identity shown in the sidebar and on receipts.

    This used to create a row and then read it back with a hardcoded
    `id=1`. That holds only on SQLite, where the first insert into a fresh
    table is always rowid 1. On PostgreSQL the sequence is independent of
    which rows actually exist — delete the profile once and its replacement
    gets id=2, after which `get(id=1)` raises DoesNotExist on *every
    request* and the entire site returns 500.

    `first()` asks for whichever row exists instead of asserting which one
    it must be. Ordering is deterministic via the model's Meta.ordering, so
    "whichever" is stable rather than arbitrary.
    """
    profile = CompanyProfile.objects.first()

    if profile is None:
        profile = CompanyProfile.objects.create(**DEFAULTS)

    return {'profile': profile}
