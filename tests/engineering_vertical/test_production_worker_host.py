import pytest

from services.kdo_engineering_production_host import (
    PRODUCTION_SUPABASE_PROJECT_REF,
    _assert_production_worker_opt_in,
)
from services.kdo_engineering_staging_host import StagingWorkerHostConfigurationError


def test_production_host_requires_independent_opt_in():
    with pytest.raises(StagingWorkerHostConfigurationError, match="production_worker_opt_in_required"):
        _assert_production_worker_opt_in({
            "KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF": PRODUCTION_SUPABASE_PROJECT_REF,
        })


def test_production_host_only_accepts_the_canonical_kdo_project():
    with pytest.raises(StagingWorkerHostConfigurationError, match="production_worker_project_ref_not_allowlisted"):
        _assert_production_worker_opt_in({
            "KDO_ENGINEERING_ALLOW_PRODUCTION_WORKER": "true",
            "KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF": "kkzshurcmcptleyqjgzo",
        })


def test_production_host_accepts_explicit_kdo_production_opt_in():
    _assert_production_worker_opt_in({
        "KDO_ENGINEERING_ALLOW_PRODUCTION_WORKER": "true",
        "KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF": PRODUCTION_SUPABASE_PROJECT_REF,
    })
