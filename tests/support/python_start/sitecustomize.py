"""Loaded by every Python process a test starts, through ``PYTHONPATH`` (``tests/conftest.py``)."""
import os

if os.environ.get("TESTS_REAL_FOLDERS"):
    import real_folders

    real_folders.install(os.environ["TESTS_REAL_FOLDERS"])
