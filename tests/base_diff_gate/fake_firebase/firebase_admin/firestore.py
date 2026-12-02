"""Fake Firestore client (see fakefs.py)."""
from google.cloud.firestore_v1 import DELETE_FIELD, SERVER_TIMESTAMP  # noqa: F401  real sentinels
from fakefs import client, transactional  # noqa: F401
