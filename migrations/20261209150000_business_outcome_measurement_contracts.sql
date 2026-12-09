-- Objective-bound, tenant-scoped business measurement contracts.
-- This table configures what success means; it does not itself provide evidence.
create table if not exists public.business_outcome_measurement_contracts (
    id text primary key,
    workspace_id text not null,
    objective_id text not null,
    metric text not null,
    comparator text not null check (comparator in ('gte', 'lte', 'eq')),
    target_value numeric(20,6) not null,
    measurement_window_seconds integer not null check (measurement_window_seconds > 0),
    enabled boolean not null default false,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    unique (workspace_id, objective_id)
);

create index if not exists business_outcome_contracts_workspace_enabled_idx
    on public.business_outcome_measurement_contracts (workspace_id, enabled);

alter table public.business_outcome_measurement_contracts enable row level security;
revoke all on public.business_outcome_measurement_contracts from anon, authenticated;
grant select, insert, update, delete on public.business_outcome_measurement_contracts to service_role;
