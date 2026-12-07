"""Send the runner's logs to Cloud Logging as structured entries."""

import logging
import os

import google.cloud.logging


def configure_logging(level: int = logging.INFO) -> bool:
    """Route the root logger to Cloud Logging when running on Cloud Run.

    Entries carry their severity and the active OTel span's trace, so they join
    the run's trace. Off Cloud Run (no ``K_SERVICE``) nothing is done, so local
    runs and tests never need GCP credentials.

    Args:
        level: Root log level.

    Returns:
        True if Cloud Logging was configured.
    """
    if not os.environ.get("K_SERVICE"):
        return False
    google.cloud.logging.Client().setup_logging(log_level=level)  # type: ignore[no-untyped-call,unused-ignore]
    return True
