"""Business rules. Not pydantic: plain functions."""


def validator(rule):
    """Register a rule (our own tiny registry)."""
    RULES.append(rule)
    return rule


RULES = []


@validator
def not_empty(value):
    return bool(value)


class Config:
    """Plain settings object (not a pydantic Config)."""

    retries = 3
    orm_mode = False  # legacy flag our exporter still reads
