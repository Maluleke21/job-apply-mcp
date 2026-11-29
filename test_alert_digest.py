import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from unittest.mock import patch
import alert_digest as worker


class AlertDigest(unittest.TestCase):
    cfg = dict(titles=["Data Engineer"], exclude_titles=["Senior"], locations=["Gauteng"], max_age_hours=72)
    now = datetime.now(timezone.utc)

    def alert(self, host, url, title="Data Engineer"):
        msg = EmailMessage()
        msg["From"] = "alerts@" + host
        msg.set_content(f'<div><a href="{url}">{title}</a><p>Bank | Gauteng</p></div>', subtype="html")
        return msg.as_bytes()

    def test_provider_links_and_filters(self):
        for domain, url in [
            ("linkedin.com","https://www.linkedin.com/comm/jobs/view/123?tracking=x"),
            ("indeed.com","https://za.indeed.com/viewjob?jk=abcdefgh&utm=x"),
            ("pnet.co.za","https://www.pnet.co.za/jobs--data-engineer--1234567-inline.html"),
        ]:
            self.assertEqual(len(worker.parse_alert(self.alert(domain,url), self.cfg)),1)
            self.assertFalse(worker.parse_alert(self.alert(domain,url,"Senior Data Engineer"), self.cfg))
            self.assertFalse(worker.parse_alert(self.alert(domain+".example.org",url), self.cfg))

    def test_daily_delivery_and_shared_employer_link(self):
        url = "https://boards.greenhouse.io/example/jobs/123"
        db = sqlite3.connect(":memory:")
        emails = [(self.now,self.alert(host,url)) for host in ("linkedin.com","indeed.com")]
        with patch.object(worker,"send") as mail:
            self.assertEqual(len(worker.digest(self.cfg,db,emails,self.now)["shortlist"]),1)
            worker.digest(self.cfg,db,emails,self.now,True)
            worker.digest(self.cfg,db,emails,self.now,True)
            worker.digest(self.cfg,db,emails,self.now+timedelta(days=1),True)
            mail.assert_called_once()
        db.close()
