"""Fake firebase_admin for the base differential gate (tests/base_diff_gate).

Backed by a JSON store (GATE_FS_STORE), loaded at the first client() and
written back at exit if anything was committed. Every committed write is
appended to GATE_FS_LOG. Nothing here talks to the network.
"""
_apps = {}


def initialize_app(cred=None, options=None, name="[DEFAULT]"):
    _apps[name] = object()
    return _apps[name]


def get_app(name="[DEFAULT]"):
    return _apps[name]
