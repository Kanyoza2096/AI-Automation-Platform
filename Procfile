# The verifier runs in-process inside the web application (main:app). The
# separate verifier process was removed to stay within the 512 MiB service
# memory limit; see docs/VERIFIER_IN_PROCESS_TOPOLOGY.md.
web: cd /opt/kdo-supervisor && env -u PYTHONPATH -u PYTHONHOME python -m services.kdo_process_launcher web
# The governed Action Outbox drainer is the single consumer of action_outbox rows and
# the web process must never import it, so it needs its own process. It is deliberately
# slim: workers.automation_worker does not boot infrastructure, so it does not duplicate
# the publish outbox drainer, SLO monitor, sector reconcilers or event consumers that
# the web process already owns. See docs/AUTOMATION_PROCESS_TOPOLOGY.md.
automation: cd /opt/kdo-supervisor && env -u PYTHONPATH -u PYTHONHOME python -m workers.automation_worker
