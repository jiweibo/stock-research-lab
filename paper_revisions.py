"""Project IBKR single-leg stock execution revisions without rewriting evidence."""
from collections import defaultdict
import re


# ExecId is already validated as a bounded ASCII identifier by the caller.
# Only the digits after the final period encode a correction, per IBKR TWS.
_FAMILY = re.compile(r"[A-Za-z0-9_:-]+(?:\.[A-Za-z0-9_:-]+)*")
_REVISION = re.compile(r"[0-9]+")


def project(rows):
    """Select active full IDs within one already-scoped account and NY date.

    Quantity/price can be corrected, but permId, symbol and side must agree.
    Do not choose a winner in an ambiguous family, even if one row arrived last.
    """
    groups = defaultdict(dict)
    identities = defaultdict(set)
    conflicts = set()
    for row in rows:
        key = row["exec_id"]
        family = key.rpartition(".")[0] or key
        identities[family].add((row["perm_id"], row["symbol"], row["side"]))
        prior = groups[family].setdefault(key, row)
        if prior != row:
            conflicts.add(key)

    active, superseded, unresolved, findings = {}, {}, set(), []
    for family, members in sorted(groups.items()):
        versions = defaultdict(list)
        issues = []
        for key in sorted(members):
            stem, dot, suffix = key.rpartition(".")
            if not dot or not _FAMILY.fullmatch(stem) or not _REVISION.fullmatch(suffix):
                issues.append(("UNSUPPORTED_EXECUTION_ID", key))
            else:
                versions[int(suffix)].append(key)
            if key in conflicts:
                issues.append(("CONFLICTING_EXECUTION_ROWS", key))
        if len(identities[family]) > 1:
            issues.append(("EXECUTION_REVISION_IDENTITY_CONFLICT", family))
        if any(len(keys) != 1 for keys in versions.values()):
            issues.append(("EXECUTION_REVISION_NUMBER_COLLISION", family))
        if issues:
            unresolved.update(members)
            findings.extend(issues)
            continue
        latest = versions[max(versions)][0]
        active[latest] = members[latest]
        superseded.update((key, latest) for key in members if key != latest)
    audit = {"superseded_by": dict(sorted(superseded.items())), "unresolved_ids": sorted(unresolved)}
    return active, audit, findings
