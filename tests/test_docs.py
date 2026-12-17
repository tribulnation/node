"""The docs in `docs/` and the README: the GitHub-only section bar, the prev/next footer and links.

Every page carries two generated blocks for GitHub readers: a section bar at the top and a
prev/next footer at the bottom, in the same format as the SDK's and the engine's docs. Run
`python tests/test_docs.py --fix` to rewrite them after adding, moving or renaming a page.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / 'docs'

PAGES: list[tuple[str, str]] = [
  ('index.md', 'Docs'),
  ('install.md', 'Install'),
  ('accounts.md', 'Accounts'),
  ('access.md', 'Access'),
  ('security.md', 'Security'),
  ('acl.md', 'Access rule'),
  ('development.md', 'Development'),
]
"""Reading order (as in docs/index.md), with each page's short label for the bar."""

GITHUB_START, GITHUB_END = '<!-- github-only -->', '<!-- /github-only -->'
NEXT_START, NEXT_END = '<!-- next -->', '<!-- /next -->'
NAV_RE = re.compile(
  rf'\A{re.escape(GITHUB_START)}.*?{re.escape(GITHUB_END)}\n*', re.DOTALL
)
FOOTER_RE = re.compile(
  rf'\n*{re.escape(NEXT_START)}.*?{re.escape(NEXT_END)}\n*', re.DOTALL
)
TITLE_RE = re.compile(r'^#\s+(.+?)\s*$', re.MULTILINE)
FENCE_RE = re.compile(r'^```.*?^```', re.MULTILINE | re.DOTALL)
CODE_RE = re.compile(r'`[^`\n]*`')
LINK_RE = re.compile(r'!?\[[^\]]*\]\(([^)\s]+)\)|href="([^"]+)"')


def title(name: str) -> str:
  match = TITLE_RE.search(FOOTER_RE.sub('', NAV_RE.sub('', (DOCS / name).read_text())))
  return match.group(1) if match else name


def bar(current: str) -> str:
  cells = [
    f'<td align="center"><b>{label}</b></td>'
    if name == current
    else f'<td align="center"><a href="{name}">{label}</a></td>'
    for name, label in PAGES
  ]
  return '\n'.join([GITHUB_START, '<table><tr>', *cells, '</tr></table>', GITHUB_END])


def footer(i: int) -> str:
  parts = []
  if i > 0:
    prev = PAGES[i - 1][0]
    parts.append(f'← [{title(prev)}]({prev})')
  if i + 1 < len(PAGES):
    nxt = PAGES[i + 1][0]
    parts.append(f'**Next:** [{title(nxt)}]({nxt}) →')
  return '\n'.join([NEXT_START, '', '---', '', ' · '.join(parts), '', NEXT_END])


def rendered() -> dict[str, str]:
  """Every page's text with its bar and footer as they should be."""
  out = {}
  for i, (name, _) in enumerate(PAGES):
    body = FOOTER_RE.sub('', NAV_RE.sub('', (DOCS / name).read_text())).strip('\n')
    out[name] = f'{bar(name)}\n\n{body}\n\n{footer(i)}\n'
  return out


def links(text: str) -> list[str]:
  text = CODE_RE.sub('', FENCE_RE.sub('', text))
  return [a or b for a, b in LINK_RE.findall(text)]


def test_every_page_is_listed():
  assert sorted(p.name for p in DOCS.glob('*.md')) == sorted(name for name, _ in PAGES)


def test_bars_and_footers_are_current():
  stale = [
    name for name, text in rendered().items() if (DOCS / name).read_text() != text
  ]
  assert not stale, (
    f'stale section bar or footer in {stale}: run `python tests/test_docs.py --fix`'
  )


def test_relative_links_resolve():
  broken = []
  for path in [ROOT / 'README.md', *sorted(DOCS.glob('*.md'))]:
    for link in links(path.read_text()):
      if re.match(r'^[a-z]+:|^#|^/', link):
        continue
      target = (path.parent / link.split('#')[0]).resolve()
      if not target.exists():
        broken.append(f'{path.relative_to(ROOT)}: {link}')
  assert not broken, broken


if __name__ == '__main__':
  if sys.argv[1:] == ['--fix']:
    for name, text in rendered().items():
      (DOCS / name).write_text(text)
  else:
    sys.exit('usage: python tests/test_docs.py --fix')
