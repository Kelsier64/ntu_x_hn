"""Load the checked-in rule specification once, outside evaluation."""

import tomllib
from pathlib import Path

with Path(__file__).with_name("rules.toml").open("rb") as rules_file:
    RULES = tomllib.load(rules_file)

SCORES = RULES["scores"]
WINDOWS = RULES["windows"]
LIMITS = RULES["limits"]
THRESHOLDS = RULES["thresholds"]
STRONG_FEATURES = frozenset(RULES["strong_features"])
