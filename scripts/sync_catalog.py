"""Refresh a factual catalogue index. Not a source of treatment recommendations."""
import argparse
import datetime as dt
import hashlib
import json
import re
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from urllib.robotparser import RobotFileParser

BASE = "https://szb.kfs.hr"
INDEX = BASE + "/sredstvo/"
AGENT = "AgroEvidencija-FIS-catalog/1.0"
ROOT = Path(__file__).resolve().parents[1]
VOID = set("area base br col embed hr img input link meta param source track wbr".split())

class Node:
    def __init__(self, tag="", attrs=()):
        self.tag, self.attrs, self.children = tag, dict(attrs), []
    def walk(self, tag=None):
        for item in self.children:
            if isinstance(item, Node):
                if tag is None or item.tag == tag:
                    yield item
                yield from item.walk(tag)
    def text(self):
        return "".join(x.text() if isinstance(x, Node) else x for x in self.children)
    def clean(self):
        return " ".join(self.text().split())
    def has(self, cls):
        return cls in self.attrs.get("class", "").split()

class Tree(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.root = Node()
        self.stack = [self.root]
        self.feed(html)
    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs)
        self.stack[-1].children.append(node)
        if tag not in VOID:
            self.stack.append(node)
    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)
    def handle_endtag(self, tag):
        for i in range(len(self.stack)-1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return
    def handle_data(self, data):
        self.stack[-1].children.append(data)

def parse_index(html):
    root = Tree(html).root
    result = {}
    for a in root.walk("a"):
        url = urljoin(INDEX, a.attrs.get("href", ""))
        path = urlsplit(url)
        if path.netloc != "szb.kfs.hr" or not re.fullmatch(r"/sredstvo/[^/]+/", path.path):
            continue
        if a.clean():
            result[url] = a.clean()
    if len(result) < 700:
        raise ValueError(f"Unexpected size of catalogue: {len(result)}; keeping previous data.")
    return result

def parse_detail(html, url, today):
    root = Tree(html).root
    fields = {}
    for row in root.walk("tr"):
        cells = [x for x in row.children if isinstance(x, Node) and x.tag in ("td", "th")]
        if len(cells) == 2:
            fields[cells[0].clean().rstrip(":")] = cells[1]
    def field(name):
        return fields[name].clean() if name in fields else None
    registration = field("Registracijski broj")
    if not registration:
        raise ValueError("Missing registration number")
    actives = []
    active_cell = fields.get("Aktivne tvari")
    if active_cell:
        for i, child in enumerate(active_cell.children):
            if not isinstance(child, Node) or child.tag != "a":
                continue
            if "/aktivna-tvar/" not in child.attrs.get("href", ""):
                continue
            amount = None
            for following in active_cell.children[i+1:]:
                if isinstance(following, Node) and following.tag in ("a", "br"):
                    break
                if isinstance(following, Node) and following.has("muted"):
                    amount = following.clean().strip("()")
                    break
            match = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*(g\s*/\s*[lk]g?|mg\s*/\s*[lk]g?|%)", amount or "", re.I)
            concentration = float(match[1].replace(",", ".")) if match else None
            unit = re.sub(r"\s+", "", match[2].lower()) if match else None
            actives.append({"name": child.clean(), "concentrationText": amount, "concentration": concentration, "unit": unit})
    crops = []
    for article in root.walk("article"):
        if article.has("culture-card"):
            heading = next(article.walk("h3"), None)
            if heading and heading.clean() and heading.clean() not in crops:
                crops.append(heading.clean())
    return {
        "registrationNumber": registration,
        "activeIngredients": actives,
        "crops": crops,
        "registrationStatus": field("Status"),
        "registrationDates": field("Datum registracije"),
        "purpose": field("Namjena"),
        "detailStatus": "parsed" if actives and crops else "partial",
        "sourceUrl": url,
        "checkedAt": today,
    }

def fetch(url):
    with urlopen(Request(url, headers={"User-Agent": AGENT}), timeout=30) as r:
        return r.read(6_000_000).decode("utf-8")

def robots():
    parser = RobotFileParser(BASE + "/robots.txt")
    try:
        parser.parse(fetch(BASE + "/robots.txt").splitlines())
    except HTTPError as exc:
        if exc.code != 404:
            raise
        parser.parse([])
    return parser

def main():
    args = argparse.ArgumentParser()
    args.add_argument("--limit", type=int, default=30)
    opts = args.parse_args()
    if not 1 <= opts.limit <= 900:
        args.error("limit must be 1–900")
    today = dt.date.today().isoformat()
    dest = ROOT / "catalog.json"
    db = json.loads(dest.read_text(encoding="utf-8"))
    rules = robots()
    if not rules.can_fetch(AGENT, INDEX):
        raise SystemExit("Catalogue disallowed by robots.txt")
    delay = max(3, rules.crawl_delay(AGENT) or 0)
    links = parse_index(fetch(INDEX))
    prev = {p["sourceUrl"]: p for p in db["products"] if p.get("sourceUrl")}
    products = []
    for url, name in links.items():
        p = prev.get(url, {"id": "szb-" + hashlib.sha256(url.encode()).hexdigest()[:16],
                           "registrationNumber": None, "activeIngredients": [], "crops": [],
                           "registrationStatus": None, "detailStatus": "pending", "checkedAt": None})
        p.update(name=name, sourceUrl=url)
        products.append(p)
    # Refresh the oldest or still unvisited entries first. No parallel traffic.
    pending = sorted(products, key=lambda p: p.get("lastAttemptAt") or p.get("checkedAt") or "")
    for p in pending[:opts.limit]:
        if not rules.can_fetch(AGENT, p["sourceUrl"]):
            continue
        time.sleep(delay)
        p["lastAttemptAt"] = today
        try:
            p.update(parse_detail(fetch(p["sourceUrl"]), p["sourceUrl"], today))
        except HTTPError as exc:
            print("HTTP", exc.code, p["sourceUrl"])
            if exc.code in (403, 429, 503):
                break
        except (URLError, ValueError) as exc:
            print("Unchanged:", p["sourceUrl"], str(exc))
    db.update(indexCheckedAt=today, sourceCount=len(products),
              detailCount=sum(p["detailStatus"] == "parsed" for p in products),
              products=sorted(products, key=lambda p: (p["name"].casefold(), p["id"])))
    temp = dest.with_suffix(".tmp")
    temp.write_text(json.dumps(db, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(dest)
    print(f"{db['detailCount']} / {db['sourceCount']} parsed")

if __name__ == "__main__":
    main()
