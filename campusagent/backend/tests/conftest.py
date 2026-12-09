"""Shared test setup."""

import os

import pytest

# Before any app import: an app lifespan started by a test must not run the
# real queue dispatcher against leftover rows in the shared test database.
os.environ.setdefault("RUN_DISPATCHER_ENABLED", "false")


@pytest.fixture(autouse=True)
def _fresh_admission_slots():
    """Admission control (core/run_slots.py) is process-wide state.

    Most API tests stub _execute_in_background, so nothing ever releases a run
    slot; with the production capacity of 8 the ninth run of the session
    would get 503. Each test starts empty with a capacity large enough not to
    interfere. Tests OF the cap set their own capacity.
    """
    from app.core.run_slots import run_slots, stream_slots

    run_slots.reset(capacity=10_000)
    stream_slots.reset()
    yield
    run_slots.reset(capacity=10_000)
    stream_slots.reset()
