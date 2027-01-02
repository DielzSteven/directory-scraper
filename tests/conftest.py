import csv
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "demo")]

import demo_site as demo

from directory_scraper.pipeline import Run

CHALLENGE = (b"<title>Just a moment...</title>", "text/html", 403)


def quiet(*_):
    pass


def go(config, out, **options):
    return Run(config, out, log=quiet, **options).go()


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def read(out, name):
    """Rows of one exported table."""
    return read_csv(Path(out) / "csv" / f"{name}.csv")


def address(server):
    return f"http://127.0.0.1:{server.server_address[1]}"


@pytest.fixture
def start():
    """Start a demo site. Returns the directory, settings that point at it, and the server."""
    servers = []

    def begin(port=0, **options):
        directory = demo.Directory(**options)
        server = demo.serve(directory, port)
        servers.append(server)
        config = json.loads((ROOT / "config.demo.json").read_text())
        config["sitemap"] = f"http://127.0.0.1:{server.server_address[1]}/sitemap.xml"
        config["politeness"] = {"requests_per_second": 0, "workers": 8, "retries": 3, "backoff": 0.01, "timeout": 5}
        return directory, config, server

    yield begin
    for server in servers:
        server.shutdown()
        server.server_close()
