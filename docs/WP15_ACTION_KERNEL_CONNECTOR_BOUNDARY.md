# WP15 — Action Kernel connector policy boundary

## Execution invariant

Connector policy is evaluated by the Action Kernel immediately before a provider
handler is invoked. The connector policy result is advisory authorization
evidence only; it never grants execution authority. Action Kernel and DecisionGate
remain the only execution authorities.

Connector-enabled ActionContracts must declare both `connector_key` and
`connector_action`. A partial declaration is rejected. The key, action and risk
come from the registered contract, not from request parameters.

## Trusted requester identity

At inline execution or durable admission, the kernel reads the canonical
`RequestContext`, checks its workspace binding, and replaces any caller-supplied
`_kdo_connector_requester` value. It signs the requester snapshot using
`KDO_ACTION_REQUESTER_CONTEXT_HMAC_KEY`. The worker verifies the signature
again before it invokes the connector policy resolver.

The same secret must be configured in the API and outbox worker environments.
It must be a high-entropy value of at least 32 bytes. If it is absent, connector
admission fails closed. Do not commit the secret or place it in action payloads.

## Authoritative policy resolution

`DatabaseConnectorPolicyResolver` re-reads the workspace-owned
`integration_connections` row and matching `connector_certification_registry`
row for every invocation. It requires an execution-enabled connection, execute
autonomy, the exact granted capability, an active certification, PASS status,
live-provider verification, matching connector version, valid fingerprint,
evidence reference, and unexpired certification.

The connector contract catalog is server-owned configuration. It supplies the
declared provider, connector version, supported outbound actions and
per-action risk classification. A caller cannot add capabilities or lower risk.
Resource-scoped actions also require the connection and certification rows to
bind the same exact workspace social account and brand; a workspace match alone
is not sufficient.

For high/critical actions, the kernel passes its own decision ID only after
DecisionGate has validated and atomically consumed that decision for the exact
ActionIntent. The resolver can use `DecisionGateConnectorApprovalAuthority`
to verify that the durable consumption record matches the same intent,
workspace and contract-owned decision action. Caller-supplied approval IDs alone
are not sufficient.

## Wiring

Construct the resolver from the same durable database and shared DecisionGate
used by the Action Kernel, with an explicit server-owned contract catalog:

```python
from core.decision_gate import decision_gate
from services.director.connector_governance import DatabaseConnectorPolicyResolver

resolver = DatabaseConnectorPolicyResolver(
    db,
    contract_catalog=SERVER_OWNED_CONNECTOR_CONTRACTS,
    decision_gate=decision_gate,
)
kernel = build_default_action_kernel(db, connector_authorizer=resolver)
```

The durable outbox worker must receive the same resolver (or construct an
equivalent resolver using its own database client and shared DecisionGate)
through `ActionOutboxWorker(connector_authorizer=resolver)`. It must not use
an in-memory registry snapshot as the authority.

## Feature-gated first provider action

The first concrete opt-in is the existing `facebook_message` ActionContract,
mapped to the connector action `send_message`. Its server-owned connector
contract is version `1.1.0`, deliberately distinct from the existing
reference contract. A workspace must have a matching active, PASS,
live-provider-verified certification at version `1.1.0`, and its
`integration_connections.granted_capabilities` must explicitly include
`send_message`. Older certification rows and connections without that grant
are denied.

Production composition is feature-gated by
`KDO_ACTION_KERNEL_CONNECTOR_GOVERNANCE_ENABLED=true`; the default is off.
When enabled, the normal Action Kernel factory builds the database resolver,
so both API callers and the outbox worker use the same server-owned catalog.
The worker must still have the requester HMAC key configured.

## Deployment status

This change adds the enforcement boundary, database-backed resolver, signed
requester context, feature-gated first provider action, and regression tests.
It does not configure production secrets, enable the feature flag, update
connector certification or capability grants, change database state, or deploy
anything. Until those deployment-specific dependencies are explicitly
configured, the new Facebook Messenger policy path remains disabled by default;
when enabled without current certification/grants/secret, it fails closed.
