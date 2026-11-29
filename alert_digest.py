"""Read labelled job-alert emails and deliver a daily candidate shortlist."""
import argparse
import base64
import binascii
import imaplib
import json
import os
import re
import smtplib
import sqlite3
import ssl
from contextlib import closing
from datetime import datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
from urllib.parse import parse_qs, urlsplit

from lxml import html
from jobs import ROOT, UTC, matches, settings

SOURCES = {"LinkedIn": ("linkedin.com",), "Indeed": ("indeed.com", "indeedmail.com"),
           "PNet": ("pnet.co.za",), "beBee": ("bebee.com",)}


def belongs(host, domains):
    return any(host == d or host.endswith("." + d) for d in domains)


def vacancy(url, source):
    """Recognize stable job IDs and discard tracking parameters without following links."""
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.username or parts.password or parts.port:
            return None
        host = parts.hostname or ""
    except ValueError:
        return None
    path = parts.path
    if host in ("boards.greenhouse.io", "job-boards.greenhouse.io") and re.fullmatch(r"/[\w-]+/jobs/\d+/?", path):
        return "https://job-boards.greenhouse.io" + path.rstrip("/")
    if host in ("jobs.lever.co", "jobs.ashbyhq.com") and re.fullmatch(r"/[\w.-]+/[0-9a-fA-F-]{36}(?:/apply|/application)?/?", path):
        return f"https://{host}/" + "/".join(path.split("/")[1:3])
    if source == "LinkedIn" and belongs(host, ["linkedin.com"]):
        job = re.search(r"/jobs/view/(?:[^/]*-)?(\d+)/?$", path)
        if job:
            return "https://www.linkedin.com/jobs/view/" + job[1]
    if source == "Indeed" and belongs(host, ["indeed.com"]):
        key = parse_qs(parts.query).get("jk", [""])[0]
        if re.fullmatch(r"[a-zA-Z0-9]{8,32}", key):
            return "https://za.indeed.com/viewjob?jk=" + key
    if source == "PNet" and belongs(host, ["pnet.co.za"]):
        job = re.search(r"(?:--|/)(\d+)(?:-inline)?\.(?:aspx|html)$", path, re.I)
        if job:
            return "https://www.pnet.co.za" + path
    return None


def bebee_url(href):
    """Extract only a public beBee vacancy URL from an email click wrapper."""
    try:
        dest = urlsplit(href)
        if dest.scheme != "https" or dest.netloc not in ("bebee.com", "www.bebee.com"):
            return None
        if dest.path.startswith("/api/t/c/"):
            token = dest.path.removeprefix("/api/t/c/")
            if not re.fullmatch(r"[A-Za-z0-9_=-]{1,16384}", token):
                return None
            payload = json.loads(base64.urlsafe_b64decode(token + "==="))
            if not isinstance(payload, dict) or not isinstance(payload.get("url"), str):
                return None
            dest = urlsplit(payload["url"])
        if (dest.scheme == "https" and dest.netloc in ("bebee.com", "www.bebee.com")
                and re.fullmatch(r"/za/jobs/[A-Za-z0-9_-]+/?", dest.path)):
            return "https://bebee.com" + dest.path.rstrip("/")
    except (ValueError, binascii.Error, RecursionError):
        pass
    return None


def bebee_card(link):
    url = bebee_url(link.get("href"))
    if not url:
        return None
    if link.text_content().strip().casefold() == "view role":
        cards = link.xpath("ancestor::div[h2][1]")
        if not cards or len(cards[0].xpath(".//a[@href]")) != 1:
            return None
        title = cards[0].xpath("string(h2)")
        company = cards[0].xpath("string(p/strong)")
        location = cards[0].xpath("string(p/span[@class='ch'])")
    else:
        title = link.xpath("string(.//*[@class='mt'])")
        company = link.xpath("string(.//*[@class='mm']/text()[1])").strip().rstrip("·").strip()
        location = link.xpath("string(.//*[@class='mlc'])")
    return title.strip(), url, location.strip(), company.strip()


def parse_alert(raw, cfg):
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    host = parseaddr(str(msg.get("From", "")))[1].lower().partition("@")[2]
    source = next((s for s, domains in SOURCES.items() if belongs(host, domains)), None)
    if not source:
        return []
    part = msg.get_body(preferencelist=("html", "plain"))
    if not part:
        return []
    body = part.get_content()
    if part.get_content_type() == "text/html":
        if not body.strip():
            return []
        doc = html.fromstring(body)
        entries = []
        for link in doc.xpath("//a[@href]"):
            if source == "beBee":
                card = bebee_card(link)
                if card:
                    entries.append(card)
                continue
            url = vacancy(link.get("href"), source)
            title = " ".join(link.text_content().split())
            if not url or not matches(title, cfg["titles"]):
                continue
            # Do not borrow location evidence from a neighbouring vacancy.
            block = link
            for parent in link.iterancestors():
                urls = {vacancy(a.get("href"), source) for a in parent.xpath(".//a[@href]")}
                if urls - {None, url}:
                    break
                if len(" ".join(parent.itertext())) > 1200:
                    break
                block = parent
                if any(matches(" ".join(block.itertext()), [loc]) for loc in cfg["locations"]):
                    break
            entries.append((title, url, " ".join(block.itertext()), ""))
    else:
        entries = []
        for block in re.split(r"\n\s*\n", body):
            urls = {vacancy(u.rstrip(".,)>"), source) for u in re.findall(r"https://[^\s<>]+", block)}
            urls.discard(None)
            lines = [line.strip() for line in block.splitlines() if "https://" not in line]
            if len(urls) == 1 and lines:
                entries.append((lines[0], urls.pop(), block, ""))
    found = {}
    for title, url, evidence, company in entries:
        if not matches(title, cfg["titles"]) or matches(title, cfg["exclude_titles"]):
            continue
        place = next((loc for loc in cfg["locations"] if matches(evidence, [loc])), None)
        if place:
            if url.startswith("https://www.pnet.co.za/"):
                ident = "pnet:" + re.search(r"(\d+)(?:-inline)?\.(?:aspx|html)$", url, re.I)[1]
            else:
                ident = url
            found[ident] = (ident, title, source, place, url, company)
    return list(found.values())


def read_alerts(cfg, since):
    password = os.environ["JOB_SMTP_PASSWORD"]
    label = cfg.get("alert_label", "Job Alerts")
    if not re.fullmatch(r"[\w /-]+", label, re.ASCII):
        raise ValueError("Use a simple Gmail label such as Job Alerts")
    with imaplib.IMAP4_SSL("imap.gmail.com", timeout=30) as box:
        box.login(cfg["sender"], password)
        if box.select('"' + label + '"', readonly=True)[0] != "OK":
            raise ValueError("Create the Job Alerts label in Gmail and enable IMAP access to it")
        status, ids = box.uid("search", None, "SINCE", (since - timedelta(days=1)).strftime("%d-%b-%Y"))
        if status != "OK":
            raise RuntimeError("Gmail label search failed")
        for uid in ids[0].split():
            status, data = box.uid("fetch", uid, "(INTERNALDATE BODY.PEEK[])")
            if status != "OK":
                raise RuntimeError("Gmail could not read a labelled message")
            for item in data:
                if isinstance(item, tuple):
                    stamp = re.search(rb'INTERNALDATE "([^"]+)"', item[0])
                    received = datetime.strptime(stamp[1].decode().strip(), "%d-%b-%Y %H:%M:%S %z")
                    if received >= since:
                        yield received, item[1]


def send(cfg, rows):
    msg = EmailMessage()
    msg["To"] = msg["From"] = cfg["sender"]
    msg["Subject"] = f"Job shortlist — {len(rows)} new matches"
    msg.set_content("\n\n".join(f"{title}{company_label} | {source}\nMatched title and location: {loc}\n"
                               f"Alert received: {received[:10]}\n{url}"
                               for _, title, source, loc, url, received, company in rows
                               for company_label in [f" at {company}" if company else ""]))
    with smtplib.SMTP_SSL(cfg["smtp_host"], cfg["smtp_port"], timeout=30,
                          context=ssl.create_default_context()) as mail:
        mail.login(os.environ.get("JOB_SMTP_USER") or cfg["sender"], os.environ["JOB_SMTP_PASSWORD"])
        mail.send_message(msg)


def digest(cfg, db, messages, now, deliver=False):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS leads(id TEXT PRIMARY KEY,title TEXT,source TEXT,location TEXT,
                                         url TEXT,received TEXT,day TEXT);
        CREATE TABLE IF NOT EXISTS batches(day TEXT PRIMARY KEY,status TEXT);
    """)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if "company" not in {r[1] for r in db.execute("PRAGMA table_info(leads)")} :
            db.execute("ALTER TABLE leads ADD COLUMN company TEXT DEFAULT ''")
    days = now.astimezone().date().isoformat()
    cutoff = (now - timedelta(hours=cfg["max_age_hours"])).isoformat()
    count = 0
    with db:
        for received, raw in messages:
            count += 1
            for row in parse_alert(raw, cfg):
                db.execute("INSERT OR IGNORE INTO leads(id,title,source,location,url,company,received) VALUES(?,?,?,?,?,?,?)",
                           (*row, received.astimezone(UTC).isoformat()))
    with db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("SELECT id,title,source,location,url,received,company FROM leads WHERE day IS NULL "
                          "AND received>=? ORDER BY received DESC,rowid LIMIT 5", (cutoff,)).fetchall()
        batch = db.execute("SELECT status FROM batches WHERE day=?", (days,)).fetchone()
        result = {"alerts_read": count, "shortlist": [dict(zip(("title","source","location","url","alert_received","company"), r[1:])) for r in rows]}
        if not deliver or not rows or batch:
            return dict(result, status=batch[0] if batch else "preview" if not deliver else "no matches")
        db.execute("INSERT INTO batches VALUES(?,?)", (days,"check Gmail Sent before retry"))
        db.executemany("UPDATE leads SET day=? WHERE id=?", [(days,r[0]) for r in rows])
    send(cfg, rows)
    with db:
        db.execute("UPDATE batches SET status='sent' WHERE day=?", (days,))
    return dict(result, status="sent")


def run(deliver=False):
    cfg = settings()
    if deliver and cfg.get("alert_digest_enabled") is not True:
        return {"status":"digest disabled"}
    now = datetime.now(UTC)
    with closing(sqlite3.connect(ROOT / "alert-digest.sqlite3", timeout=30)) as db:
        return digest(cfg, db, read_alerts(cfg, now-timedelta(hours=cfg["max_age_hours"])), now, deliver)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["preview","send"])
    print(json.dumps(run(parser.parse_args().command == "send"), indent=2))
