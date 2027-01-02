"""Command line: python -m directory_scraper config.json"""
import argparse
import sys

from .config import ConfigError, load_config
from .pipeline import Run


def positive(text: str) -> int:
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("should be 1 or more")
    return number


def pace(text: str) -> float:
    number = float(text)
    if not 0 <= number < float("inf"):
        raise argparse.ArgumentTypeError("should be 0 or more")
    return number


def main() -> None:
    options = argparse.ArgumentParser(prog="directory_scraper", description=__doc__)
    options.add_argument("config", help="settings file for the website")
    options.add_argument("--out", default="output", help="folder for the results (default: output)")
    options.add_argument("--limit", type=positive, help="only the first N profiles, for a quick sample")
    options.add_argument("--rate", type=pace, help="requests per second, replacing the config (0 = no limit)")
    options.add_argument("--workers", type=positive, help="how many downloads at once, replacing the config")
    choice = options.parse_args()
    try:
        config = load_config(choice.config)
    except ConfigError as error:
        sys.exit(str(error))
    try:
        report = Run(config, choice.out, choice.rate, choice.workers, choice.limit).go()
    except KeyboardInterrupt:
        sys.exit("\nStopped. Run the same command again to carry on.")
    except Exception as error:  # noqa: BLE001 - show a short message, not a traceback
        sys.exit(f"Could not finish: {error}\nProgress is saved. Run the same command again to carry on.")
    profiles, photos = report["profiles"], report["photos"]
    print(f"\n{profiles['collected']:,} of {profiles['in_sitemap']:,} profiles and "
          f"{photos['downloaded']:,} of {photos['found']:,} photos collected in {report['seconds']:,.0f}s")
    print(f"Added {report['changes']['added']:,}, changed {report['changes']['changed']:,}, "
          f"removed {report['changes']['removed']:,}. Problems: {len(report['problems']):,}")
    print(f"Open {choice.out}/report.html to see the details.")
    sys.exit(0 if profiles["all_accounted_for"] and report["outcome"] == "finished" else 2)


if __name__ == "__main__":
    main()
