"""Template syntax traps that render as visible text rather than failing.

Django's short comment `{# ... #}` is **single-line only**. A multi-line one
does not error — the parser simply does not recognise it, and the comment's
own text is emitted onto the page. In a flex or grid container it also
becomes an anonymous item and shifts the layout around it.

This has now escaped review three times in this codebase (the sidebar
layout, the dashboard header, and a chart panel), which is a good sign that
"remember not to do it" is not a working control. A test is.

Use `{% comment %}` for anything spanning lines.
"""

import pathlib

from django.conf import settings
from django.test import SimpleTestCase

REPO_ROOT = pathlib.Path(settings.BASE_DIR)

SEARCH_DIRS = [
    REPO_ROOT / 'templates',
    REPO_ROOT / 'apps',
]


def template_files():
    for base in SEARCH_DIRS:
        if not base.exists():
            continue
        for path in base.rglob('*.html'):
            if 'node_modules' in path.parts or 'staticfiles' in path.parts:
                continue
            yield path


def unterminated_short_comments(text):
    """Line numbers where a `{#` is opened and not closed on the same line."""
    offenders = []
    for number, line in enumerate(text.splitlines(), start=1):
        # count opens that have no close after them on this line
        cursor = 0
        while True:
            start = line.find('{#', cursor)
            if start == -1:
                break
            if line.find('#}', start + 2) == -1:
                offenders.append(number)
                break
            cursor = line.find('#}', start + 2) + 2
    return offenders


class ShortCommentSyntaxTests(SimpleTestCase):

    def test_no_multiline_short_comments(self):
        offenders = []

        for path in template_files():
            text = path.read_text(encoding='utf-8')
            for line_number in unterminated_short_comments(text):
                offenders.append(
                    f'{path.relative_to(REPO_ROOT)}:{line_number}')

        self.assertEqual(
            offenders, [],
            'These templates open a {# comment #} without closing it on the '
            'same line. Django only supports single-line short comments, so '
            'the comment text renders onto the page and becomes a stray '
            'layout item. Use {% comment %}...{% endcomment %} instead. '
            f'Offenders: {offenders}'
        )

    def test_the_detector_catches_a_multiline_comment(self):
        """A guard nobody has seen fail is a guard nobody should trust."""
        bad = '<div>\n  {# this comment\n     spans lines #}\n</div>'

        self.assertEqual(unterminated_short_comments(bad), [2])

    def test_the_detector_allows_single_line_comments(self):
        good = '<div>\n  {# a normal comment #}\n</div>'

        self.assertEqual(unterminated_short_comments(good), [])

    def test_the_detector_allows_several_comments_on_one_line(self):
        good = '{# one #} <span>x</span> {# two #}'

        self.assertEqual(unterminated_short_comments(good), [])

    def test_the_detector_ignores_block_comments(self):
        good = '{% comment %}\n  spans lines freely\n{% endcomment %}'

        self.assertEqual(unterminated_short_comments(good), [])
