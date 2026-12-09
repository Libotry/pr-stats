"""Versioned, case-sensitive baihe file weighting (independent implementation)."""
from decimal import Decimal

from .errors import StatsError

CONFIG_SUFFIXES = (
    ".yaml", ".yml", ".json", ".xml", ".ini", ".cfg", ".conf", ".properties", ".toml", ".env",
    ".config", ".htaccess", ".gitignore", ".dockerignore", ".babelrc", ".eslintrc", ".prettierrc", ".editorconfig",
)
CATEGORIES = ("code", "skill", "markdown", "config")
WEIGHTS = {"code": Decimal("1"), "skill": Decimal("0.5"),
           "markdown": Decimal("0.2"), "config": Decimal("0")}


class WeightPolicy:
    version = "baihe-v1"

    def classify(self, path: str) -> tuple[str, Decimal]:
        if not isinstance(path, str) or not path:
            raise StatsError("SCHEMA_INVALID", "File path must be nonempty")
        path = path.replace("\\", "/")
        if path.endswith(CONFIG_SUFFIXES):
            category = "config"
        elif path.endswith((".md", ".markdown")):
            category = "markdown"
        elif "skill" in path.split("/")[:-1]:
            category = "skill"
        else:
            category = "code"
        return category, WEIGHTS[category]


def nonnegative(value: object, field: str) -> int:
    if type(value) is not int or value < 0:
        raise StatsError("SCHEMA_INVALID", f"{field} must be a nonnegative integer")
    return value


def aggregate(files: list[dict]) -> dict:
    policy = WeightPolicy()
    breakdown = dict.fromkeys(CATEGORIES, 0)
    additions = deletions = 0
    weighted = Decimal(0)
    for file in files:
        added = nonnegative(file.get("additions"), "additions")
        removed = nonnegative(file.get("deletions"), "deletions")
        category, weight = policy.classify(file.get("filename"))
        breakdown[category] += added
        additions += added
        deletions += removed
        weighted += added * weight
    return {"additions": additions, "deletions": deletions,
            "weighted_additions": str(weighted), "breakdown": breakdown, "file_count": len(files)}
