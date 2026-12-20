"""Public scenario registry API for VEB (B01..B12)."""

from veb.scenarios.b01 import register_b01_scenario
from veb.scenarios.b03 import register_b03_scenario
from veb.scenarios.b04 import register_b04_scenario
from veb.scenarios.b05 import register_b05_scenario
from veb.scenarios.b06 import register_b06_scenario
from veb.scenarios.b07 import register_b07_scenario
from veb.scenarios.b08 import register_b08_scenario
from veb.scenarios.b09 import register_b09_scenario
from veb.scenarios.b10 import register_b10_scenario
from veb.scenarios.b11 import register_b11_scenario
from veb.scenarios.b12 import register_b12_scenario
from veb.scenarios.registry import (
    ScenarioHandler,
    ScenarioValidationOutcome,
    VerifiedInputs,
    detect_scenario_kind,
    get_scenario_handler,
    list_registered_scenarios,
    load_any_plan,
    load_any_plan_file,
    register_scenario,
)

register_b01_scenario()
register_b03_scenario()
register_b04_scenario()
register_b05_scenario()
register_b06_scenario()
register_b07_scenario()
register_b08_scenario()
register_b09_scenario()
register_b10_scenario()
register_b11_scenario()
register_b12_scenario()

__all__ = [
    "ScenarioHandler",
    "ScenarioValidationOutcome",
    "VerifiedInputs",
    "detect_scenario_kind",
    "get_scenario_handler",
    "list_registered_scenarios",
    "load_any_plan",
    "load_any_plan_file",
    "register_scenario",
]
