# Two processes in one service, sharing its memory/CPU limit:
#   web        - HTTP/API, runs the verifier in-process (see
#                docs/VERIFIER_IN_PROCESS_TOPOLOGY.md)
#   automation - governed Action Outbox drainer + due business automations
#                (docs/AUTOMATION_PROCESS_TOPOLOGY.md). It must never exit:
#                honcho stops every child when one exits, so a worker crash
#                would otherwise take the web process down with it.
web: cd /opt/kdo-supervisor && env -u PYTHONPATH -u PYTHONHOME python -m services.kdo_process_launcher web
automation: cd /opt/kdo-supervisor && env -u PYTHONPATH -u PYTHONHOME python -m workers.automation_worker
