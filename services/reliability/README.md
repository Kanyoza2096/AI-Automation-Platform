# Reliability Engine — Disabled

The standalone Reliability Engine is retired and must remain unmounted.

- It is not initialized during application startup.
- The Autonomous Loop does not import or lazily initialize it for engine alerts.
- The Circulation Monitor does not hand incidents to it.
- No reliability escalation, recommendation, or outcome events should be emitted.

KDO's normal health registry, unified health reporting, Autonomous Loop intelligence,
Director-mediated bounded actions, and circulation monitoring remain independent and active.

Do not re-enable this subsystem without a separately reviewed architecture decision,
explicit operator approval, and integration tests proving its authority boundaries.
