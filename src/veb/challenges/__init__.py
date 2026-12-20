"""Public T12 random challenge generator API."""

# Import built-in scenario generators to register them on package import
from veb.challenges import b02_generators as _b02_generators  # noqa: F401
from veb.challenges.registry import (
    ChallengeError,
    ChallengePlanBundle,
    generate_challenge,
    list_challenge_families,
    register_challenge_generator,
    run_random_challenge,
    save_challenge_bundle,
)

__all__ = [
    "ChallengeError",
    "ChallengePlanBundle",
    "generate_challenge",
    "list_challenge_families",
    "register_challenge_generator",
    "run_random_challenge",
    "save_challenge_bundle",
]
