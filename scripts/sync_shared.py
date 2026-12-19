"""Copy the shared observability modules into every service's app/ folder.

Each service is built with its own Docker build context, so a shared file has to be
physically present in each one. Edit services/_shared/*.py, then run:
    python scripts/sync_shared.py
"""
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "services"
SHARED = ROOT / "_shared"
FILES = {
    "booking-service": ["telemetry.py", "logging_setup.py", "errors.py"],
    "seat-service": ["telemetry.py", "logging_setup.py", "errors.py"],
    "payment-service": ["telemetry.py", "logging_setup.py", "errors.py"],
    "notification-service": ["telemetry.py", "logging_setup.py", "errors.py"],
    "mock-gateway": ["telemetry.py", "logging_setup.py"],
}

for service, names in FILES.items():
    for name in names:
        shutil.copyfile(SHARED / name, ROOT / service / "app" / name)
        print(f"synced {name:18s} -> {service}")
