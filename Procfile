# The verifier runs in-process inside the web application (main:app). The
# separate verifier process was removed to stay within the 512 MiB service
# memory limit; see docs/VERIFIER_IN_PROCESS_TOPOLOGY.md.
web: cd /opt/kdo-supervisor && env -u PYTHONPATH -u PYTHONHOME python -m services.kdo_process_launcher web
worker: cd /opt/kdo-supervisor && env -u PYTHONPATH -u PYTHONHOME python -m services.kdo_process_launcher worker
