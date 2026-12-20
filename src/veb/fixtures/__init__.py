"""Public fixture generation and manifest verification API (T02)."""

from veb.fixtures.frame_id import (
    DEFAULT_LICENSE,
    GENERATOR_NAME,
    GENERATOR_VERSION,
    MANIFEST_VERSION,
    FixtureBuildError,
    build_balanced_setpts_expr,
    build_frame_id_fixture,
    encode_frame_id_bytes,
    round_rational_ticks,
    verify_fixture_manifest,
)

__all__ = [
    "DEFAULT_LICENSE",
    "GENERATOR_NAME",
    "GENERATOR_VERSION",
    "MANIFEST_VERSION",
    "FixtureBuildError",
    "build_balanced_setpts_expr",
    "build_frame_id_fixture",
    "encode_frame_id_bytes",
    "round_rational_ticks",
    "verify_fixture_manifest",
]
