"""Academic federation descriptors and CARSI school catalog."""

from .registry import (
    CarsiSchool,
    Federation,
    FederationRegistry,
    load_carsi_schools,
    load_federations,
    parse_idpselect_js,
)

__all__ = [
    "CarsiSchool",
    "Federation",
    "FederationRegistry",
    "load_carsi_schools",
    "load_federations",
    "parse_idpselect_js",
]
