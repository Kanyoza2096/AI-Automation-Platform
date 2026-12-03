import pytest

from services.kdo_engineering_production_host import (
    PRODUCTION_SUPABASE_PROJECT_REF,
    _assert_production_worker_opt_in,
)
from types import SimpleNamespace

from services.kdo_engineering_worker_bootstrap import ProductionWorkerConfig
from services.kdo_engineering_staging_host import (
    StagingWorkerHostConfigurationError,
    _project_ref_from_settings,
)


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



def _production_config(database_url=None):
    return ProductionWorkerConfig(
        enabled=True,
        database_url=database_url or (
            "postgresql://postgres.kfgutijhrywnxpsjjacd@"
            "aws-0-eu-west-1.pooler.supabase.com:5432/postgres"
        ),
        worker_id="worker-1",
        tenant_id="synthetic-tenant",
        workspace_id="synthetic-workspace",
        actor_id="worker-token-record",
    )


def test_production_project_guard_requires_exact_url_and_pooler_identity():
    settings = SimpleNamespace(
        environment="production",
        supabase_url=f"https://{PRODUCTION_SUPABASE_PROJECT_REF}.supabase.co",
    )
    env = {
        "KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF": PRODUCTION_SUPABASE_PROJECT_REF,
    }
    assert _project_ref_from_settings(
        settings, _production_config(), env, expected_environment="production",
    ) == PRODUCTION_SUPABASE_PROJECT_REF

    with pytest.raises(StagingWorkerHostConfigurationError, match="postgres_dsn_does_not_match_expected_project"):
        _project_ref_from_settings(
            settings,
            _production_config("postgresql://postgres.wrong-project@aws-0-eu-west-1.pooler.supabase.com:5432/postgres"),
            env,
            expected_environment="production",
        )


def test_production_project_guard_rejects_staging_application_environment():
    settings = SimpleNamespace(
        environment="staging",
        supabase_url=f"https://{PRODUCTION_SUPABASE_PROJECT_REF}.supabase.co",
    )
    with pytest.raises(StagingWorkerHostConfigurationError, match="worker_environment_must_be_production"):
        _project_ref_from_settings(
            settings, _production_config(),
            {"KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF": PRODUCTION_SUPABASE_PROJECT_REF},
            expected_environment="production",
        )
