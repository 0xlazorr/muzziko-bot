import json
import sys
import urllib.request
import pytest

from state_machine import (
    InvalidStateTransitionError,
    ServiceLifecycleFSM,
    ServiceLifecycleState,
)
from server import OwnerServiceSupervisor


def test_service_lifecycle_fsm_valid_and_invalid_transitions():
    fsm = ServiceLifecycleFSM("muzziko-bot")
    assert fsm.current_state == ServiceLifecycleState.STOPPED

    fsm.transition_to(ServiceLifecycleState.STARTING)
    fsm.transition_to(ServiceLifecycleState.RUNNING)
    fsm.transition_to(ServiceLifecycleState.DEGRADED)
    fsm.transition_to(ServiceLifecycleState.STARTING)
    fsm.transition_to(ServiceLifecycleState.RUNNING)
    fsm.transition_to(ServiceLifecycleState.STOPPING)
    fsm.transition_to(ServiceLifecycleState.STOPPED)

    with pytest.raises(InvalidStateTransitionError):
        fsm.transition_to(ServiceLifecycleState.RUNNING)


def test_owner_supervisor_local_health_endpoint():
    sup = OwnerServiceSupervisor(
        command=[sys.executable, "-c", "import time; time.sleep(0.1)"],
        health_host="127.0.0.1",
        health_port=0,
    )
    # Ephemeral port binding via HTTPServer when port > 0 isn't triggered for 0; test explicit port binding
    sup.health_port = 18081
    port = sup.start_health_server()
    try:
        sup.fsm.transition_to(ServiceLifecycleState.STARTING)
        sup.fsm.transition_to(ServiceLifecycleState.RUNNING)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["service"] == "muzziko-bot"
            assert data["state"] == "RUNNING"
    finally:
        sup.stop_health_server()
