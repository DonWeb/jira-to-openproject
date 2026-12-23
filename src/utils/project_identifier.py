"""Project identifiers under OpenProject 18's identifier rule.

OpenProject < 18 accepted lowercase identifiers with dashes (``ce``,
``j2o-migration-provenance``). OpenProject 18's ``Projects::IdentifierValidator``
(confirmed on 18.0.3, ``Respuestas/probe_op18.json``) requires:

* a leading letter,
* only ``A-Z``, ``0-9`` and ``_``,
* at most 10 characters,

and uniqueness is checked case-insensitively. A Jira project key
(``[A-Z][A-Z0-9_]*``) is already valid as long as it fits in 10 characters.

Whether an instance applies the new rule is a runtime question answered by
``OpenProjectClient.uses_semantic_project_identifiers()``; this module only
builds the identifier.
"""

from __future__ import annotations

import re
from collections.abc import Collection

SEMANTIC_IDENTIFIER_MAX_LENGTH = 10


def semantic_project_identifier(raw: str, *, taken: Collection[str] = ()) -> str:
    """Identifier valid under the OpenProject 18 rule, derived from ``raw``.

    ``taken`` holds identifiers already handed out in this run (compared
    case-insensitively); on a collision — two long keys sharing their first
    10 characters — a numeric suffix replaces the tail.
    """
    ident = re.sub(r"[^A-Z0-9_]", "_", (raw or "").strip().upper())
    if not ident or not ("A" <= ident[0] <= "Z"):
        ident = "P" + ident
    ident = ident[:SEMANTIC_IDENTIFIER_MAX_LENGTH]

    taken_upper = {t.upper() for t in taken}
    if ident not in taken_upper:
        return ident
    n = 2
    while True:
        suffix = str(n)
        candidate = ident[: SEMANTIC_IDENTIFIER_MAX_LENGTH - len(suffix)] + suffix
        if candidate not in taken_upper:
            return candidate
        n += 1
