"""Conservative patch signatures and same-repository similarity, never deduction."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import hashlib
import re

from .errors import StatsError
from .policy import nonnegative

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:.*)$")


def added_lines(file: dict) -> set[str]:
    """Validate every hunk and both API counters before trusting the added set."""
    expected_a = nonnegative(file.get("additions"), "additions")
    expected_d = nonnegative(file.get("deletions"), "deletions")
    patch = file.get("patch")
    if not patch:
        if expected_a == expected_d == 0:
            return set()
        raise StatsError("PATCH_INCOMPLETE", "Missing text patch for a changed file")
    if not isinstance(patch, str):
        raise StatsError("PATCH_INCOMPLETE", "Unexpected patch representation")
    remaining_old = remaining_new = 0
    seen_hunk = False
    added = removed = 0
    result: set[str] = set()
    for line in patch.splitlines():
        match = HUNK.match(line)
        if match:
            if remaining_old or remaining_new:
                raise StatsError("PATCH_INCOMPLETE", "Previous patch hunk is truncated")
            remaining_old = int(match[2]) if match[2] is not None else 1
            remaining_new = int(match[4]) if match[4] is not None else 1
            seen_hunk = True
            continue
        if line == "\\ No newline at end of file":
            continue
        if not seen_hunk:
            if line.startswith(("diff ", "index ", "--- ", "+++ ")):
                continue
            raise StatsError("PATCH_INCOMPLETE", "Unexpected patch preamble")
        # Once inside a hunk, +++ is content too, not a file header.
        if line.startswith("+"):
            remaining_new -= 1
            added += 1
            normalized = line[1:].strip()
            if normalized:
                result.add(normalized)
        elif line.startswith("-"):
            remaining_old -= 1
            removed += 1
        elif line.startswith(" "):
            remaining_old -= 1
            remaining_new -= 1
        else:
            raise StatsError("PATCH_INCOMPLETE", "Unexpected or truncated hunk line")
        if remaining_old < 0 or remaining_new < 0:
            raise StatsError("PATCH_INCOMPLETE", "Patch hunk exceeds its declared length")
    if (not seen_hunk or remaining_old or remaining_new or
            added != expected_a or removed != expected_d):
        raise StatsError("PATCH_INCOMPLETE", "Patch counts disagree with file counters")
    return result


def build_signature(files: list[dict], salt: bytes, max_lines: int = 200000) -> dict:
    lines: set[bytes] = set()
    paths: set[str] = set()
    for file in files:
        paths.add(file["filename"])
        for line in added_lines(file):
            lines.add(hashlib.sha256(salt + line.encode("utf-8")).digest())
            if len(lines) > max_lines:
                raise StatsError("RESOURCE_LIMIT", "PR exceeds the unique added-line signature budget")
    return {"files": paths, "added": lines}


def jaccard(a: set, b: set) -> Decimal:
    if not a or not b:
        return Decimal(0)
    common = len(a & b)
    return Decimal(common) / (len(a) + len(b) - common)


def compare(entries: list[tuple[dict, dict]], *, threshold: Decimal = Decimal("0.90"),
            file_overlap: Decimal = Decimal("0.30"), same_author_only: bool = False,
            max_candidates: int = 1000000) -> tuple[list[dict], dict]:
    if not threshold.is_finite() or not 0 <= threshold <= 1 or not file_overlap.is_finite() or not 0 < file_overlap <= 1:
        raise StatsError("POLICY_INVALID", "Similarity thresholds are outside supported ranges", 2)
    # Grouping guarantees no cross-repo comparison even for callers bypassing orchestration.
    groups: dict[tuple, list[tuple[dict, dict]]] = defaultdict(list)
    for record, signature in entries:
        author = record.get("author_id") or record.get("author_login") if same_author_only else None
        groups[(record["repo_id"], author)].append((record, signature))
    pairs = []
    candidate_count = compared = 0
    for group in groups.values():
        index: dict[str, list[int]] = defaultdict(list)
        for i, (_, signature) in enumerate(group):
            for path in signature["files"]:
                index[path].append(i)
        candidates: set[tuple[int, int]] = set()
        for indexes in index.values():
            if len(indexes) * (len(indexes) - 1) // 2 > max_candidates:
                raise StatsError("RESOURCE_LIMIT", "Hot file exceeds the similarity candidate budget")
            for pos, i in enumerate(indexes):
                for j in indexes[pos + 1:]:
                    candidates.add((i, j))
                    if len(candidates) + candidate_count > max_candidates:
                        raise StatsError("RESOURCE_LIMIT", "Repository exceeds the similarity candidate budget")
        candidate_count += len(candidates)
        for i, j in sorted(candidates):
            a, left = group[i]
            b, right = group[j]
            fs = jaccard(left["files"], right["files"])
            if fs < file_overlap:
                continue
            compared += 1
            score = jaccard(left["added"], right["added"])
            if score >= threshold:
                pairs.append({"repo_id": a["repo_id"], "repo": a["repo"],
                              "pr_a": min(a["number"], b["number"]),
                              "pr_b": max(a["number"], b["number"]),
                              "line_score": str(score), "file_score": str(fs),
                              "common_lines": len(left["added"] & right["added"])})
    pairs.sort(key=lambda p: (-Decimal(p["line_score"]), p["repo"], p["pr_a"], p["pr_b"]))
    return pairs, {"candidate_pairs": candidate_count, "compared_pairs": compared}
