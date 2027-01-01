# Directory scraper

[![CI](https://github.com/DielzSteven/directory-scraper/actions/workflows/ci.yml/badge.svg)](https://github.com/DielzSteven/directory-scraper/actions/workflows/ci.yml)

Collects every profile and photo from a directory website, and saves them as linked CSV and JSON files, an Excel workbook and folders of photos. Run it again later and it only collects what changed.

**See the results:** https://dielzsteven.github.io/directory-scraper/

The included demo scrapes a made-up craft studio directory that runs on your own computer, so you can try everything without touching anyone's website.

## Try the demo

You need Python 3.10 or newer. Open a terminal in this folder:

    pip install -r requirements.txt
    python demo/demo_site.py --studios 300

Leave that running. In a second terminal:

    python -m directory_scraper config.demo.json --rate 0

Open `output/report.html` to see what happened.

To see an update run, stop the first terminal with Ctrl+C and start the site again as it looks a week later:

    python demo/demo_site.py --studios 300 --version 2

Then run the same scraper command again. It should only collect the studios that were added or changed.

## What you get

| File | What's in it |
|---|---|
| `directory.xlsx` | Every table, one per sheet |
| `csv/` and `json/` | The same tables as separate files, joined by `studio_id` |
| `photos/<studio_id>/` | The photos, in a folder per profile |
| `csv/photo_manifest.csv` | Each photo's profile, file name, size, checksum and original address |
| `report.html` | Totals compared with the sitemap, and every problem |
| `failures.csv` | The full list of pages and photos that couldn't be collected, with reasons |
| `state.sqlite` | What has been collected so far. Keep it, because updates and resuming need it |

## How it works

It reads the XML sitemap first, so there is a known number to check the results against. Parts of a page that load afterwards are collected from the same JSON address the page uses.

If a request fails it tries again, waiting longer each time, and waits as long as the site asks when it says "slow down". If the run is interrupted, use the same command to carry on.

If a profile fails during an update, the copy from the earlier run stays in the files. The report counts these, and `last_scraped` shows how old each one is.

On later runs it compares dates in the sitemap. Profiles that are new or have a newer date are collected, and ones no longer listed are taken out of the files. If more than a fifth of the profiles vanish at once it assumes the sitemap is broken, keeps everything and says so in the report.

It follows `robots.txt`. If that file can't be read because the site is down, it doesn't guess: it collects nothing from that site and tells you why. If the site answers with "prove you are human" pages it saves its progress and stops. It doesn't try to get around them. Ask the site owner to allow your IP address.

## Install it as a command

You can skip this and use `python -m directory_scraper` from this folder. To run it from anywhere:

    pip install -e .
    directory-scraper path/to/config.json

## Use it on another website

Copy `config.demo.json` and change the addresses and selectors. Check first that the site's terms allow it, and put your own contact address in `user_agent`.

| Setting | What it does |
|---|---|
| `sitemap` | Address of the XML sitemap. Indexes and `.gz` files work |
| `profile_url` | Pattern that picks out profile pages. The `id` part becomes the profile's id |
| `fields` | A CSS selector for each column. `type` can be `number`, `phone`, `email` or `url` |
| `links` | Things many profiles share, such as categories. These become their own table, and the last part of each link's address is the id |
| `children` | Lists that load as JSON, with the address and the path to each value. Put the item's own id first in `fields`: it becomes the first column, followed by the profile's id. `max_pages` (200) stops a list that never ends |
| `photos` | Selector for the photos, and which attributes hold the address |
| `politeness` | Requests per second to each website, downloads at once, number of retries, and `max_file_mb`, the largest file it will accept (50) |

The settings are checked before anything runs, and every mistake is listed together.

Try `--limit 20` first and check the results by eye. The report then covers only those 20, but the data files also keep anything collected by earlier runs into the same folder. Use a different `--out` folder to keep a sample separate.

The default is 2 requests a second. At that pace 24,000 profiles with 100,000 photos takes about a day.

## Limits

- It needs a sitemap. A site without one needs a different way to find its pages.
- It relies on the sitemap's dates to spot changes. If a site never updates them, changes are missed.
- A photo that is replaced but keeps the same address isn't downloaded again.
- Categories that differ only after a `?` in the address, like `/list?type=3`, aren't told apart.
- In the CSV files, text that Excel could run as a formula has a `'` in front. The JSON files keep the original text.
- It doesn't run a page's JavaScript. The data has to be in the page or in a JSON address.
- It builds the finished tables in memory. That is fine for the 24,000 profiles and 95,000 photos it was tested with, but a site many times larger needs a different export.
- It doesn't upload to cloud storage.

## Tests

    pip install -e ".[test]"
    python -m pytest

The tests compare every collected value with the made-up site's own data, kill a run half way and resume it, and check that an update only fetches what changed.
