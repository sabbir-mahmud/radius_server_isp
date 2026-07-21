"""Nothing outside the service layer may write `service_state` (P1.5).

This is an architectural test, which is unusual, and it earns its place: the
entire audit trail rests on the claim that every service-state change went
through `transition()` and therefore emitted a `ServiceEvent`. One stray
`subscriber.service_state = 'suspended'` in a view silently breaks that, and
nothing else in the suite would notice — the customer is disconnected, the
timeline shows nothing, and the dispute is unanswerable.

So this reads the source. It is a blunt instrument, but the invariant it
protects is one a code reviewer forgets and a grep does not.

If a new legitimate writer appears, add it to ALLOWED with the reason. Do
not delete the test.
"""

import ast
import pathlib

from django.test import SimpleTestCase

APPS_ROOT = pathlib.Path(__file__).resolve().parent.parent

# Files permitted to assign service_state, and why.
ALLOWED = {
    # the service layer itself — the one legitimate writer
    'subscribers/services.py',
    # the data migration that created these rows in the first place, before
    # any state machine existed to route them through
    'subscribers/migrations/0002_migrate_from_clients.py',
}

FIELD = 'service_state'


def _assigns_field(node):
    """Whether an AST node assigns to `.service_state` or `service_state=`."""
    targets = []

    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
        targets = [node.target]

    for target in targets:
        if isinstance(target, ast.Attribute) and target.attr == FIELD:
            return True

    return False


class ServiceStateWriteGuardTests(SimpleTestCase):

    def test_only_the_service_layer_writes_service_state(self):
        offenders = []

        for path in APPS_ROOT.rglob('*.py'):
            relative = path.relative_to(APPS_ROOT).as_posix()

            if relative in ALLOWED:
                continue
            # tests set up fixtures in whatever state they need; they are not
            # production paths and blocking them would make the suite unwritable
            if 'test' in pathlib.Path(relative).name:
                continue
            if '__pycache__' in relative:
                continue

            try:
                tree = ast.parse(path.read_text(), filename=str(path))
            except SyntaxError:  # pragma: no cover - not our source
                continue

            for node in ast.walk(tree):
                if _assigns_field(node):
                    offenders.append(f'{relative}:{node.lineno}')

        self.assertEqual(
            offenders, [],
            'service_state was assigned outside the service layer at '
            f'{offenders}. Every state change must go through '
            'apps.subscribers.services.transition(), or it happens without a '
            'ServiceEvent and the audit trail silently stops being true. If '
            'this is a legitimate new writer, add it to ALLOWED with a reason.'
        )

    def test_the_guard_would_actually_catch_a_violation(self):
        """A guard nobody has seen fail is a guard nobody should trust."""
        tree = ast.parse('subscriber.service_state = "suspended"')

        self.assertTrue(any(_assigns_field(n) for n in ast.walk(tree)))

    def test_the_guard_ignores_unrelated_assignments(self):
        tree = ast.parse('subscriber.sync_state = "synced"')

        self.assertFalse(any(_assigns_field(n) for n in ast.walk(tree)))
