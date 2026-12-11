import pytest


class _EveryCourse(frozenset):
    """Stands in for 'the courses this account teaches' in tests that aren't about access."""

    def __contains__(self, _):
        return True


@pytest.fixture(scope="session", autouse=True)
def _teaches_everything():
    """Most tests use fake Google accounts with no Classroom behind them: let them teach
    every course. tests/test_access.py replaces this with real course lists. Session-wide,
    so module-scoped fixtures (which start servers and save data) are covered too."""
    from app import access
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(access, "_fetch_course_ids", lambda user: _EveryCourse())
        yield


@pytest.fixture(autouse=True)
def _fresh_course_cache():
    from app import access
    access._cache.clear()
    yield
    access._cache.clear()
