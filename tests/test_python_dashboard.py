import json
import unittest
from unittest.mock import patch
from datetime import datetime, timezone, timedelta
from email.message import Message
from email.utils import format_datetime
from urllib.error import HTTPError
from urllib.parse import urlsplit, parse_qs
from wsgiref.util import setup_testing_defaults
from python_dashboard import (Cache, ORG, KINDS, Unavailable, checked_url, next_link,
                              params, snapshot, collect_kind, make_app, render,
                              fetch, retry_after_seconds, TTL)
from time import monotonic
from urllib.parse import urlencode

NOW = datetime(2026, 12, 24, 20, tzinfo=timezone.utc)

def row(name, *, private=False, date=NOW.isoformat()):
    return {"id": ORG + "/" + name, "private":private, "likes":0, "downloads":7, "lastModified":date}

def link(kind, cursor):
    return '<https://huggingface.co/api/' + kind + '?' + urlencode({**params(kind), "cursor":cursor}) + '>; rel="next"'

def transport(url, timeout):
    kind=urlsplit(url).path.rsplit("/",1)[-1]
    cursor=parse_qs(urlsplit(url).query).get("cursor",[""])[0]
    if kind == "models":
        return ([row(f"model-{i}") for i in range(16,25)],"") if cursor else ([row(f"model-{i}") for i in range(16)],link(kind,"second"))
    return [row(kind+"-0")],""

class TestInventory(unittest.TestCase):
    def test_all_pages_and_full_window(self):
        v,_=snapshot(transport,NOW)
        self.assertEqual(v["counts"]["models"],{"state":"OBSERVED","count":25,"pages":2})
        self.assertEqual(v["models_updated_24h"],25)
        self.assertEqual(len(v["latest_models"]),15)
        self.assertEqual(v["state"],"COMPLETE")
        self.assertEqual(len(v["snapshot_sha256"]),64)

    def test_response_finishing_after_budget_is_not_complete(self):
        with patch("python_dashboard.time.monotonic", side_effect=[0, 2]):
            with self.assertRaisesRegex(Unavailable, "TIME_BUDGET"):
                collect_kind("models", lambda url, timeout: ([row("a")], ""), 1)

    def test_provider_body_ambiguous_json_rejected(self):
        from python_dashboard import decode_inventory
        for data in (b'{"id":"one","id":"two"}', b'{"number":NaN}',
                     b'{"number":1e1000}', '[{}]'.encode("utf-16")):
            with self.subTest(data=data), self.assertRaises((ValueError, UnicodeError)):
                decode_inventory(data)
        self.assertEqual(decode_inventory(b'[{"id":"ok"}]'), [{"id": "ok"}])

    def test_provider_error_not_zero(self):
        def bad(url,t):
            if "/models?" in url: raise Unavailable("HTTP_500")
            return transport(url,t)
        v,_=snapshot(bad,NOW)
        self.assertEqual(v["counts"]["models"]["state"],"UNKNOWN")
        self.assertIsNone(v["counts"]["models"]["count"])
        self.assertEqual(v["state"],"PARTIAL")

    def test_throttle_stops_all_further_calls(self):
        calls=[]
        def bad(url,t):
            calls.append(url)
            raise Unavailable("HTTP_429",120,True)
        v,wait=snapshot(bad,NOW)
        self.assertEqual(len(calls),1)
        self.assertEqual(wait,120)
        self.assertIsNone(v["counts"]["datasets"]["count"])

    def test_retry_after_delta_and_http_date(self):
        future = format_datetime(NOW + timedelta(seconds=121), usegmt=True)
        past = format_datetime(NOW - timedelta(seconds=1), usegmt=True)
        for value, expected in (("120", 120), ("0", 0), (" \t120\t ", 120),
                                (future, 121), (past, 0),
                                (format_datetime(NOW, usegmt=True), 0)):
            with self.subTest(value=value):
                self.assertEqual(retry_after_seconds(value, NOW), expected)
        self.assertEqual(retry_after_seconds(future, NOW + timedelta(microseconds=1)), 121)
        offset = timezone(timedelta(hours=-5))
        self.assertEqual(retry_after_seconds(future, NOW.astimezone(offset)), 121)

    def test_retry_after_obsolete_http_dates(self):
        # Legacy HTTP-date forms are GMT too, including timezone-less asctime.
        self.assertEqual(retry_after_seconds("Thursday, 24-Dec-26 20:02:00 GMT", NOW), 120)
        self.assertEqual(retry_after_seconds("Thu Dec 24 20:02:00 2026", NOW), 120)
        nov = datetime(2026, 11, 6, 8, 49, 0, tzinfo=timezone.utc)
        self.assertEqual(retry_after_seconds("Fri Nov  6 08:49:37 2026", nov), 37)
        # Two-digit years are relative to current time, not email's fixed pivot.
        target = datetime(2069, 11, 18, tzinfo=timezone.utc)
        self.assertEqual(retry_after_seconds("Monday, 18-Nov-69 00:00:00 GMT", NOW),
                         int((target - NOW).total_seconds()))
        self.assertEqual(retry_after_seconds("Friday, 25-Dec-76 20:00:00 GMT", NOW), 0)

    def test_malformed_retry_after_falls_back_to_ttl(self):
        for value in (None, "", "-1", "1.5", "１２", "1" * 12, " " * 129,
                      "Thu, 32 Dec 2026 20:00:00 GMT", "Thu, 24 Dec 2026 20:00:00 EST",
                      "Thu, 24 Dec 2026 20:00:00 GMT junk", "120\r\n", "120, 121"):
            with self.subTest(value=value):
                self.assertEqual(retry_after_seconds(value, NOW), TTL)

    def test_missing_timestamp_unknown_24h(self):
        def f(url,t):
            return [row("undated",date=None)],""
        v,_=snapshot(f,NOW)
        self.assertEqual(v["counts"]["models"]["count"],1)
        self.assertIsNone(v["models_updated_24h"])
        self.assertFalse(v["latest_models_complete"])

    def test_future_timestamp_unknown(self):
        v,_=snapshot(lambda u,t:([row("future",date=(NOW+timedelta(days=1)).isoformat())],""),NOW)
        self.assertIsNone(v["models_updated_24h"])

    def test_invalid_scope_and_row(self):
        for x in [row("private",private=True),{"id":"OTHER/a","private":False},row("<script>"),{"id":ORG+"/valid"}]:
            with self.subTest(x=x):
                with self.assertRaises(Unavailable): collect_kind("models",lambda u,t:([x],""),monotonic()+5)

    def test_duplicate_id_rejected(self):
        def duplicate(u,t): return [row("a")],link("models","2")
        with self.assertRaisesRegex(Unavailable,"DUPLICATE_ID"):
            collect_kind("models",duplicate,monotonic()+5)

    def test_pagination_wrong_host_or_scope(self):
        for x in (link("models","ok").replace("huggingface.co","evil.invalid"),link("models","ok").replace(ORG,"OTHER"),link("models","ok")+' , '+link("models","bad"),'<bad>; rel="last"'):
            with self.assertRaises(Unavailable): next_link("models",x)

    def test_loop(self):
        i=iter([row("a"),row("b")])
        with self.assertRaisesRegex(Unavailable,"PAGINATION_LOOP"):
            collect_kind("models",lambda u,t:([next(i)],link("models","2")),monotonic()+5)

    def test_malformed_page_and_empty_cursor(self):
        for p,h in (({}, ""),([],link("models","2"))):
            with self.assertRaises(Unavailable): collect_kind("models",lambda u,t:(p,h),monotonic()+5)

    def test_valid_zero_count(self):
        v,_=snapshot(lambda u,t:([],""),NOW)
        self.assertEqual(v["counts"]["models"]["count"],0)
        self.assertEqual(v["models_updated_24h"],0)


class TestHTTP(unittest.TestCase):
    def request(self,app,path,method="GET"):
        result={}
        environ={};setup_testing_defaults(environ)
        environ.update(PATH_INFO=path,REQUEST_METHOD=method)
        def start(status,headers):
            result.update(status=status,headers=dict(headers))
        result["body"]=b"".join(app(environ,start))
        return result

    def test_routes_and_cache(self):
        calls=[]
        def collector():
            calls.append(1);return snapshot(transport,NOW)
        app=make_app(Cache(collector))
        self.assertEqual(self.request(app,"/readyz")["status"],"503 Service Unavailable")
        self.assertEqual(self.request(app,"/healthz")["status"],"200 OK")
        self.assertEqual(calls,[])
        res=self.request(app,"/")
        self.assertEqual(res["status"],"200 OK")
        self.assertIn(b'25',res["body"])
        self.assertIn(b'lang="en"',res["body"])
        self.assertEqual(res["headers"]["X-Content-Type-Options"],"nosniff")
        self.assertIn("default-src 'none'",res["headers"]["Content-Security-Policy"])
        self.assertEqual(json.loads(self.request(app,"/api/snapshot")["body"])["models_updated_24h"],25)
        self.assertEqual(self.request(app,"/readyz")["status"],"200 OK")
        self.assertEqual(len(calls),1)
        self.assertEqual(self.request(app,"/missing")["status"],"404 Not Found")
        self.assertEqual(self.request(app,"/","POST")["status"],"405 Method Not Allowed")

    def test_partial_and_cache_expire(self):
        clock=[0]
        v,_=snapshot(transport,NOW)
        def collector():return v,0
        app=make_app(Cache(collector,lambda:clock[0]))
        self.assertEqual(self.request(app,"/")["status"],"200 OK")
        clock[0]=61
        self.assertEqual(self.request(app,"/readyz")["status"],"503 Service Unavailable")
        p=make_app(Cache(lambda:({"state":"PARTIAL","counts":{},"latest_models":[]},0)))
        self.assertEqual(self.request(p,"/api/snapshot")["status"],"503 Service Unavailable")

    def test_retry_hold_does_not_extend_snapshot_freshness(self):
        clock = [0]
        calls = []
        def collector():
            calls.append(1)
            return {"state":"PARTIAL", "counts":{}, "latest_models":[]}, 120
        app = make_app(Cache(collector, lambda: clock[0]))
        first = self.request(app, "/api/snapshot")
        self.assertEqual(json.loads(first["body"])["state"], "PARTIAL")
        clock[0] = 61
        later = self.request(app, "/api/snapshot")
        self.assertEqual(json.loads(later["body"])["state"], "UNKNOWN")
        self.assertEqual(later["status"], "503 Service Unavailable")
        self.assertEqual(len(calls), 1)
        clock[0] = 120
        self.request(app, "/api/snapshot")
        self.assertEqual(len(calls), 2)

    def test_http_date_throttle_respects_hold_and_expires_snapshot(self):
        # Exercise the actual HTTPError -> snapshot -> Cache -> WSGI path.
        clock = [0]
        headers = Message()
        headers["Retry-After"] = format_datetime(NOW + timedelta(seconds=120), usegmt=True)
        error = HTTPError("https://huggingface.co/api/models", 429, "rate limited", headers, None)
        app = make_app(Cache(lambda: snapshot(fetch, NOW), lambda: clock[0]))
        with patch("python_dashboard.build_opener") as opener, \
                patch("python_dashboard.datetime", wraps=datetime) as wall:
            opener.return_value.open.side_effect = error
            wall.now.return_value = NOW
            first = self.request(app, "/api/snapshot")
            self.assertEqual(first["status"], "503 Service Unavailable")
            count = json.loads(first["body"])["counts"]
            self.assertEqual(count["models"]["reason"], "HTTP_429")
            self.assertEqual(count["datasets"]["reason"], "UPSTREAM_STOP")
            self.assertEqual(opener.return_value.open.call_count, 1)
            clock[0] = 60
            wall.now.return_value = NOW + timedelta(days=1)
            later = self.request(app, "/api/snapshot")
            self.assertEqual(json.loads(later["body"])["state"], "UNKNOWN")
            self.assertEqual(later["status"], "503 Service Unavailable")
            self.assertEqual(self.request(app, "/readyz")["status"], "503 Service Unavailable")
            clock[0] = 119.99
            self.assertEqual(json.loads(self.request(app, "/api/snapshot")["body"])["state"], "UNKNOWN")
            self.assertEqual(opener.return_value.open.call_count, 1)
            clock[0] = 120
            self.assertEqual(json.loads(self.request(app, "/api/snapshot")["body"])["state"], "PARTIAL")
            self.assertEqual(opener.return_value.open.call_count, 2)

    def test_partial_list_is_labelled(self):
        obj = {"state":"PARTIAL", "counts":{}, "latest_models":[],
               "latest_models_complete":False}
        self.assertIn(b"Model ordering incomplete", render(obj))

    def test_escape_defense_in_depth(self):
        body=render({"state":"COMPLETE","counts":{},"latest_models":[{"id":"<script>alert(1)</script>","likes":None,"downloads":None,"modified":None}]})
        self.assertNotIn(b'<script>',body)
        self.assertIn(b'&lt;script&gt;',body)

if __name__=='__main__':unittest.main()
