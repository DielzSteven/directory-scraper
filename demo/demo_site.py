"""A made-up directory website to practise on. Every studio, address and photo is generated.

It behaves like an awkward real site: classes load separately as JSON, photos load lazily, and
some requests fail on purpose. Run `python demo/demo_site.py --studios 300`, then add `--version 2`
to see the same site a week later, with studios added, changed and removed.
"""
import argparse
import gzip
import hashlib
import io
import json
import random
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from PIL import Image, ImageDraw

CRAFTS = ["Pottery", "Weaving", "Glassblowing", "Bookbinding", "Woodturning", "Printmaking", "Silversmithing",
          "Basketry", "Leatherwork", "Natural Dyeing", "Letterpress", "Stone Carving"]
# City, country, phone prefix, currency, how prices are written there
PLACES = [("Lisbon", "Portugal", "+351", "EUR", "{w}.{d:02} €", "."), ("Accra", "Ghana", "+233", "GHS", "GH₵ {w}.{d:02}", ","),
          ("Kyoto", "Japan", "+81", "JPY", "¥{w}", ","), ("Oaxaca", "Mexico", "+52", "MXN", "${w}.{d:02}", ","),
          ("Ghent", "Belgium", "+32", "EUR", "€ {w},{d:02}", "."), ("Leeds", "United Kingdom", "+44", "GBP", "£{w}.{d:02}", ","),
          ("Jaipur", "India", "+91", "INR", "₹{w}", ","), ("Gdańsk", "Poland", "+48", "PLN", "{w},{d:02} zł", " "),
          ("Québec", "Canada", "+1", "CAD", "{w},{d:02} $", " "), ("Tallinn", "Estonia", "+372", "EUR", "{w},{d:02} €", " ")]
SCALE = {"GHS": 12, "JPY": 150, "MXN": 18, "INR": 85, "PLN": 4}
FIRST = ["Copper", "Willow", "Saltmarsh", "Ember", "Juniper", "Harbour", "Quarry", "Lantern", "Thistle", "Cedar",
         "Marigold", "Slate", "Fern", "Cobalt", "Orchard", "Riverside", "Sparrow", "Umber", "Hazel", "Driftwood"]
SECOND = ["Kiln", "Loom", "Bench", "Press", "Wheel", "Forge", "Yard", "Thread", "Table", "Hearth", "Shed", "Works"]
COLOURS = [("#c8553d", "#f2d0a4"), ("#28666e", "#b5b682"), ("#3d405b", "#e07a5f"), ("#7c9885", "#f4e9cd"),
           ("#5b3758", "#e6a4b4"), ("#1f4e5f", "#f0c987"), ("#8a5a44", "#ede0d4"), ("#2f3e46", "#cad2c5")]
CSS = ("body{font:16px/1.5 system-ui;margin:0;background:#faf8f4;color:#222}main{max-width:960px;margin:auto;padding:32px}"
       ".gallery{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:12px}"
       ".gallery img{width:100%;aspect-ratio:4/3;object-fit:cover;border-radius:8px}"
       ".craft{display:inline-block;padding:4px 12px;margin-right:8px;border:1px solid #bbb;border-radius:99px;color:#222;text-decoration:none}")


def rng(*parts):
    return random.Random(hashlib.sha256("|".join(map(str, parts)).encode()).digest())


class Directory:
    def __init__(self, studios=300, version=1, faults=True):
        self.faults = faults
        self.overrides = {}  # {path: function returning (body, type, status)}, for trying out odd answers
        self.redirects = {}  # {path: where it sends you}
        self.ask_for_human = False  # set True to answer studio pages with a "prove you are human" page
        self.lock, self.tries, self.hits = threading.Lock(), Counter(), Counter()
        self.studios = {}
        new = max(2, studios // 50) if version == 2 else 0
        for n in range(1, studios + new + 1):
            r = rng("studio", n)
            if version == 2 and n <= studios and rng("closed", n).random() < 0.01:
                continue  # closed since last week
            changed = version == 2 and n <= studios and rng("edit", n).random() < 0.03
            name = f"{r.choice(FIRST)} {r.choice(SECOND)}"
            slug = f"{name.lower().replace(' ', '-')}-{n}"
            self.studios[slug] = {
                "n": n, "slug": slug, "name": name, "place": r.choice(PLACES), "crafts": r.sample(CRAFTS, r.randint(1, 3)),
                "rating": round(r.uniform(3.6, 5), 1), "reviews": r.randint(3, 1900) + (7 if changed else 0),
                "classes": r.randint(0, 13), "photos": r.randint(2, 6) + (1 if changed else 0),
                "lastmod": "2026-12-28" if changed or n > studios else f"2026-{r.randint(1, 11):02}-{r.randint(1, 28):02}",
                # A few entries are broken for good, as on any large site.
                "dead": faults and n % 800 == 7, "bad_photo": faults and n % 600 == 11}

    def sitemap(self, host, part):
        slugs = list(self.studios)
        if part is None:
            pages = "".join(f"<sitemap><loc>{host}/sitemap-studios-{i // 1000 + 1}.xml.gz</loc></sitemap>"
                            for i in range(0, len(slugs), 1000))
            return (f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{pages}'
                    f"<sitemap><loc>{host}/sitemap-pages.xml</loc></sitemap></sitemapindex>").encode()
        if part == "pages":
            links = "".join(f"<url><loc>{host}/{p}</loc></url>" for p in ("", "about", "contact"))
        else:
            chunk = slugs[(part - 1) * 1000:part * 1000]
            links = "".join(f"<url><loc>{host}/studios/{s}</loc><lastmod>{self.studios[s]['lastmod']}</lastmod></url>"
                            for s in chunk)
        return f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{links}</urlset>'.encode()

    def profile(self, s):
        city, country, code, *_ = s["place"]
        r = rng("contact", s["n"])
        crafts = " ".join(f'<a class="craft" href="/crafts/{c.lower().replace(" ", "-")}">{c}</a>' for c in s["crafts"])
        photos = "".join(f'<img loading="lazy" src="data:image/gif;base64,R0lGODlhAQABAAAAACw=" '
                         f'data-src="/media/{s["slug"]}/{i}.jpg" alt="{s["crafts"][i % len(s["crafts"])]} at {s["name"]}, photo {i}">'
                         for i in range(1, s["photos"] + 1))
        phone = f"{code} {r.randint(20, 99)} {r.randint(100, 999)} {r.randint(1000, 9999)}"
        site = "" if r.random() < 0.15 else f'<a class="website" href="https://{s["slug"]}.example.com">Website</a>'
        mail = "" if r.random() < 0.1 else f'<a href="mailto:Hello@{s["slug"]}.example.com">Email</a>'
        return f"""<!DOCTYPE html><html lang="en"><meta charset="utf-8"><title>{s['name']}</title><style>{CSS}</style>
<main><h1>{s['name']}</h1><p><span itemprop="addressLocality">{city}</span>, <span itemprop="addressCountry">{country}</span></p>
<p>{crafts}</p><p><b itemprop="ratingValue">{s['rating']}</b> from <span itemprop="reviewCount">{s['reviews']:,}</span> reviews</p>
<div class="about"><p>A {s['crafts'][0].lower()} studio in {city} with room for {r.randint(4, 16)} people.
  Beginners are welcome.</p></div><p><a href="tel:{phone.replace(' ', '')}">{phone}</a> {mail} {site}</p>
<div class="gallery">{photos}</div><h2>Classes</h2><ul id="classes"></ul></main>
<script>
let page="/api/studios/{s['slug']}/classes?page=1";
(async()=>{{while(page){{const d=await(await fetch(page)).json();
for(const c of d.results){{const li=document.createElement("li");li.textContent=c.title+", "+c.price.text;classes.append(li)}}page=d.next}}}})();
document.querySelectorAll("[data-src]").forEach(i=>i.src=i.dataset.src)
</script></html>""".encode()

    def classes(self, s, page):
        *_, currency, style, gap = s["place"]
        rows = []
        for i in range((page - 1) * 5, min(page * 5, s["classes"])):
            r = rng("class", s["n"], i)
            whole = int(r.randint(18, 160) * SCALE.get(currency, 1))
            text = style.format(w=f"{whole:,}".replace(",", gap), d=r.choice([0, 50]))
            if currency == "EUR" and "." in style:
                text = f"{whole},{r.choice(['00', '50'])} €"
            rows.append({"id": f"C{s['n']:05}-{i + 1}", "title": f"{r.choice(['Intro to', 'Weekend', 'Evening', 'Advanced'])} "
                         f"{r.choice(s['crafts']).lower()}", "price": {"text": text, "currency": currency},
                         "minutes": r.choice([90, 120, 180, 240]), "places": r.randint(4, 14)})
        more = page * 5 < s["classes"]
        return json.dumps({"results": rows, "next": f"/api/studios/{s['slug']}/classes?page={page + 1}" if more else None}).encode()

    def photo(self, s, number):
        r = rng("photo", s["n"], number)
        dark, light = r.choice(COLOURS)
        image = Image.new("RGB", (400, 300), light)
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, r.randint(190, 230), 400, 300), fill=dark)
        for _ in range(r.randint(2, 4)):
            x, w, h = r.randint(30, 320), r.randint(30, 70), r.randint(60, 150)
            shade = r.choice(COLOURS)[0]
            draw.ellipse((x, 240 - h, x + w, 250), fill=shade)
            draw.rectangle((x + w * .3, 225 - h, x + w * .7, 250 - h * .6), fill=shade)
        out = io.BytesIO()
        image.save(out, "JPEG", quality=80)
        return out.getvalue()

    def fault(self, path):
        """Some first tries fail. The same address always fails the same way, so runs can be compared."""
        with self.lock:
            self.hits[path] += 1
            first = self.hits[path] == 1
        if not self.faults or not first:
            return None
        roll = rng("fault", path).random()
        return "503" if roll < 0.02 else "drop" if roll < 0.025 else "429" if roll < 0.0252 else None


def make_handler(site):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, *args):
            pass

        def send(self, body, kind="text/html; charset=utf-8", status=200, **headers):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            for name, value in headers.items():
                self.send_header(name.replace("_", "-"), value)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parts = urlsplit(self.path)
            path, host = parts.path, f"http://{self.headers['Host']}"
            if path in site.redirects:
                return self.send(b"", status=302, Location=site.redirects[path])
            if path in site.overrides:
                with site.lock:
                    site.hits[path] += 1
                body, kind, status = site.overrides[path]()
                return self.send(body, kind, status)
            if path == "/robots.txt":
                return self.send(b"User-agent: *\nDisallow: /account/\n", "text/plain")
            if path == "/_hits":
                return self.send(json.dumps(site.hits).encode(), "application/json")
            fault = site.fault(self.path)
            if fault == "drop":
                self.close_connection = True
                return None
            if fault == "503":
                return self.send(b"Busy", status=503)
            if fault == "429":
                return self.send(b"Slow down", status=429, Retry_After="1")
            bits = path.strip("/").split("/")
            if path == "/sitemap.xml":
                return self.send(site.sitemap(host, None), "application/xml")
            if path == "/sitemap-pages.xml":
                return self.send(site.sitemap(host, "pages"), "application/xml")
            if path.startswith("/sitemap-studios-"):
                part = int(path.split("-")[-1].split(".")[0])
                return self.send(gzip.compress(site.sitemap(host, part)), "application/gzip")
            slug = next((b for b in bits if b in site.studios), None)
            studio = site.studios.get(slug)
            if studio and not studio["dead"]:
                if bits[0] == "studios" and len(bits) == 2:
                    if site.ask_for_human:
                        return self.send(b"<title>Just a moment...</title>", status=403)
                    return self.send(site.profile(studio))
                if bits[0] == "api":
                    return self.send(site.classes(studio, int(parse_qs(parts.query)["page"][0])), "application/json")
                if bits[0] == "media":
                    number = int(bits[2].split(".")[0])
                    if studio["bad_photo"] and number == 2:
                        return self.send(b"<html>Image moved</html>")
                    return self.send(site.photo(studio, number), "image/jpeg")
            return self.send(b"Not found", status=404)
    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128


def serve(site, port=0):
    """Start in the background. Returns the server; its address is server.server_address."""
    server = Server(("127.0.0.1", port), make_handler(site))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


if __name__ == "__main__":
    options = argparse.ArgumentParser(description="Run the made-up directory website")
    options.add_argument("--studios", type=int, default=300)
    options.add_argument("--version", type=int, choices=(1, 2), default=1, help="2 is the same site a week later")
    options.add_argument("--port", type=int, default=8800)
    options.add_argument("--no-faults", action="store_true", help="never fail on purpose")
    choice = options.parse_args()
    site = Directory(choice.studios, choice.version, not choice.no_faults)
    print(f"{len(site.studios):,} studios at http://127.0.0.1:{choice.port}  (Ctrl+C to stop)", flush=True)
    try:
        Server(("127.0.0.1", choice.port), make_handler(site)).serve_forever()
    except KeyboardInterrupt:
        pass
