"""Test package.

This file is load-bearing: tests import ``tests.conftest`` and bare
``pytest`` (as CI invokes it, after a setuptools editable install that
does not put the repo root on sys.path) only resolves that when pytest
treats ``tests`` as a package and inserts the repo root.
"""
