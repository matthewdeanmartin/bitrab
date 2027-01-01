"""Fixtures shared by all tests."""

import pytest

from bitrab.execution.cancellation import clear_interrupt


@pytest.fixture(autouse=True)
def forget_interrupts():
    """An interrupt is process-wide state; do not let one test's leak into another."""
    yield
    clear_interrupt()
