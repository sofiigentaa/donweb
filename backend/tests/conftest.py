import pytest

from app import auth_router, routers


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    """Los límites de intentos viven en memoria: cada test arranca de cero."""
    for limiter in (
        auth_router.login_failures_by_account,
        auth_router.login_failures_by_ip,
        auth_router.registrations_by_ip,
        auth_router.admin_signups_by_ip,
        routers.chat_requests_by_ip,
    ):
        limiter.clear()
    yield
