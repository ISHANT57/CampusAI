"""Experiments that are not part of the running service.

Nothing in app/ imports from here, and the production image does not install
their dependencies (requirements-experiments.txt, pulled in by
requirements-dev.txt only).
"""
