"""Finding diagnostic entities by unique_id."""

from __future__ import annotations

import pytest

from custom_components.hearth.features import (
    DIAGNOSTIC_ENTITY_UNIQUE_ID,
    matches_unique_id,
)

ZHA = "aa:bb:cc:dd:ee:ff:00:11-1-513-{}"
Z2M = "0x0011223344556677_{}_my_z2m/base"


@pytest.mark.parametrize("name", DIAGNOSTIC_ENTITY_UNIQUE_ID)
@pytest.mark.parametrize(("platform", "template"), [("zha", ZHA), ("mqtt", Z2M)])
def test_each_value_matches_only_itself(name, platform, template):
    pattern = DIAGNOSTIC_ENTITY_UNIQUE_ID[name].get(platform)
    if pattern is None:
        return
    unique_id = template.format(pattern)
    found = [
        other
        for other, patterns in DIAGNOSTIC_ENTITY_UNIQUE_ID.items()
        if platform in patterns
        and matches_unique_id(platform, unique_id, patterns[platform])
    ]
    assert found == [name]


def test_unknown_platform_never_matches():
    assert not matches_unique_id("generic", ZHA.format("lqi"), "lqi")
