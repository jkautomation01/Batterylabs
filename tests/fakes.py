"""Testinfra voor BatteryLabs 3-Phase: minimale fake hass + module-loader.

dp_optimizer.py en hardware_profiles.py zijn pure modules zonder enige
homeassistant-import, dus die laden we rechtstreeks via bestandspad (geen
package-__init__ nodig). sensor.py importeert wél echte homeassistant.*
modules -- tests die de coordinator nodig hebben, slaan zichzelf over als
dat pakket hier niet geïnstalleerd is (zie test_coordinator.py).
"""
import importlib.util
import os
import sys

COMPONENT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "custom_components", "sim_3phase_battery",
)


def load_module(name: str):
    """Laadt custom_components/sim_3phase_battery/{name}.py rechtstreeks via
    bestandspad, zonder het package-__init__.py (dat homeassistant importeert)
    uit te voeren."""
    path = os.path.join(COMPONENT_DIR, f"{name}.py")
    spec = importlib.util.spec_from_file_location(f"sim_3phase_battery_{name}", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class FakeState:
    def __init__(self, state, attributes=None):
        self.state = state
        self.attributes = attributes or {}


class FakeStates:
    def __init__(self):
        self._states = {}

    def get(self, entity_id):
        return self._states.get(entity_id)

    def set(self, entity_id, state, attributes=None):
        self._states[entity_id] = FakeState(state, attributes)


class FakeBus:
    def async_listen(self, event_type, callback):
        return lambda: None


class FakeConfig:
    def path(self, filename):
        return filename


class FakeHass:
    def __init__(self):
        self.states = FakeStates()
        self.bus = FakeBus()
        self.config = FakeConfig()
