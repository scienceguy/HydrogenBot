#!/usr/bin/env python3
"""Refuse a commit whose AUTHOR is a typo of the Orchestrator identity.

SCOPE, one paragraph, read before changing anything: this is a SPELLING check
with a name, not an authorisation policy. It asks exactly one question - is the
author string git would stamp on the next commit exactly `kalshi_deebbot`, or a
keystroke-slide of it (`kalshi_deebot` with one 'b', `kalshi_deepbot`)? The
defect it closes is measured: on the main tree,
`git log --format='%an' b27fed4..HEAD | sort | uniq -c` (run 2026-12-07) shows
24 x kalshi_deebbot, 22 x kalshi_deebot (one 'b'), 1 x kalshi_deepbot, and
every one of those commits passed the Orchestrator's whole commit path - staged
diff sha256, four source gates, base HEAD, fresh remote read, strict
fast-forward, post-push equality - because none of it ever read user.name. What
it checks: the AUTHOR name only, of the next commit, before that commit exists
(it runs from the pre-commit hook). What it deliberately does NOT check: it
does not read the committer, the email, the message or any staged content; it
does not refuse a legitimate co-author, because co-authors travel as
`Co-authored-by:` trailers and never change the author line this check reads;
it is not an allowlist - there is no list of permitted authors per path,
branch or role, and no opinion about who may commit what; and it does not
freeze the identity: when the Orchestrator identity legitimately changes, the
whole change is the EXPECTED_AUTHOR constant below, not a new policy.

    python3 scripts/verify_author.py

Exit 0 the author is the expected identity, 1 it is not (or cannot be read).
Read-only: it runs one `git var`, writes nothing, imports nothing and executes
no staged module.
"""
import subprocess
import sys

# The one place the identity is spelled. A legitimate identity change edits
# THIS line; it must never turn into an allowlist of accepted spellings.
EXPECTED_AUTHOR = "kalshi_deebbot"


def read_author():
    """The author name git itself would use, or None if git cannot name one.

    `git var GIT_AUTHOR_IDENT` is git's own resolution for the commit about to
    be made - it honours GIT_AUTHOR_NAME over user.name, exactly as the commit
    will. Reading config directly would miss the environment override and could
    pass a commit whose real author differs from what was checked. It fails
    when no identity is configured at all, which this guard treats as "cannot
    verify" (a refusal), never as a pass.
    """
    try:
        out = subprocess.run(
            ["git", "var", "GIT_AUTHOR_IDENT"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, OSError):
        return None
    # Format: "Name <email> 1765000000 +0000"
    return out.split("<", 1)[0].strip() or None


def main():
    author = read_author()
    if author is None:
        print("AUTHOR REFUSED: git cannot resolve an author identity (user.name"
              " / GIT_AUTHOR_NAME unset)")
        print("   Set it: git config user.name %s" % EXPECTED_AUTHOR)
        return 1
    if author != EXPECTED_AUTHOR:
        print("AUTHOR REFUSED: author %r is not %r" % (author, EXPECTED_AUTHOR))
        print("   git would stamp %r on the next commit; expected %r"
              % (author, EXPECTED_AUTHOR))
        print("   Fix it: git config user.name %s" % EXPECTED_AUTHOR)
        return 1
    print("author OK: %s" % author)
    return 0


if __name__ == "__main__":
    sys.exit(main())