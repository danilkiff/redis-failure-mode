import os

import pytest


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "box: integration tests that need the Linux lab box (docker, sudo, device-mapper)")


def pytest_collection_modifyitems(config, items):
    if os.environ.get("RFM_BOX") == "1":
        return
    skip = pytest.mark.skip(reason="box integration; run with RFM_BOX=1 on the lab box")
    for item in items:
        if "box" in item.keywords:
            item.add_marker(skip)
