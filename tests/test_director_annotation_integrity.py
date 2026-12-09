"""Guard Director modules against unresolvable annotations.

``services.director`` modules use ``from __future__ import annotations``, so a
type name that is not imported is not a definition-time error: it silently
becomes an unresolvable string until something introspects the signature. The
Director health projection and the swarm runtime are read by governance and
observability tooling that resolves signatures, and an unresolvable annotation
turns that introspection into a ``NameError`` at the worst possible moment.

These tests fail closed on that class of defect instead of waiting for a caller
to introspect a signature first.
"""

import collections.abc
import importlib
import inspect
import typing

import pytest

DIRECTOR_MODULES = (
    "services.director.core",
    "services.director.api",
    "services.director.admission",
    "services.director.governance",
    "services.director.proposals",
    "services.director.stores",
    "services.director.orchestration.runtime",
    "services.director.orchestration.state_machine",
    "services.director.orchestration.store",
    "services.director.orchestration.contracts",
    "services.director.orchestration.mission_health",
    "services.director.orchestration.mission_control_projection",
)


def _module_owned_functions(module):
    """Yield ``(label, function)`` for functions and methods defined in ``module``."""
    for attribute_name, value in vars(module).items():
        if getattr(value, "__module__", None) != module.__name__:
            continue
        if inspect.isfunction(value):
            yield attribute_name, value
        elif inspect.isclass(value):
            for method_name, method in vars(value).items():
                if inspect.isfunction(method):
                    yield f"{attribute_name}.{method_name}", method


@pytest.mark.parametrize("module_name", DIRECTOR_MODULES)
def test_director_module_annotations_are_resolvable(module_name):
    module = importlib.import_module(module_name)
    unresolvable = []
    for label, function in _module_owned_functions(module):
        try:
            typing.get_type_hints(function)
        except NameError as exc:
            unresolvable.append(f"{label}: {exc}")
    assert unresolvable == [], (
        f"{module_name} declares annotations that cannot be resolved: {unresolvable}"
    )


def test_director_health_accepts_an_observations_mapping():
    """Regression: ``Director.health`` declared an unimported ``Mapping``."""
    from services.director.core import Director

    hints = typing.get_type_hints(Director.health)
    observation_hint = hints["observations"]
    assert typing.get_origin(observation_hint) is typing.Union
    mapping_hint = typing.get_args(observation_hint)[0]
    assert typing.get_origin(mapping_hint) is collections.abc.Mapping
    assert typing.get_args(mapping_hint)[0] is str


def test_engine_decision_signals_accepts_an_observations_mapping():
    """Regression: ``Director._engine_decision_signals`` had the same defect."""
    from services.director.core import Director

    hints = typing.get_type_hints(Director._engine_decision_signals)
    assert typing.get_origin(typing.get_args(hints["observations"])[0]) is collections.abc.Mapping
