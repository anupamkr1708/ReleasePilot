"""Network policy, assertion semantics, snapshot parsing and bounded evidence reads."""

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import pytest

from releasepilot.engine.assertions import Evidence, evaluate, resolve, same, verdict
from releasepilot.engine.errors import EngineError, PolicyError
from releasepilot.engine.evidence import Context, RestReadOnly, render
from releasepilot.engine.netpolicy import Origin, Pinned, pin, resolver_rules
from releasepilot.engine.snapshot import parse
from releasepilot.engine.spec import Assertion, Connection, RestSource


def connection(url, **kw):
    return Connection(base_url=url, allowed_origins=[url], **kw)


@pytest.mark.parametrize(
    "url,env,addresses,code",
    [
        ("https://a.test", "staging", ["169.254.169.254"], "forbidden_address"),
        ("https://a.test", "staging", ["fd00:ec2::254"], "forbidden_address"),
        ("https://a.test", "staging", ["fe80::1"], "forbidden_address"),
        ("https://a.test", "staging", ["::ffff:169.254.169.254"], "forbidden_address"),
        ("https://a.test", "staging", ["0.0.0.0"], "forbidden_address"),
        ("https://a.test", "staging", ["10.0.0.5"], "private_address"),
        ("https://a.test", "staging", ["127.0.0.1"], "loopback_refused"),
        # DNS answering with one good and one internal address is refused as a whole.
        ("https://a.test", "staging", ["93.184.216.34", "10.0.0.5"], "private_address"),
        ("http://a.test", "staging", ["93.184.216.34"], "https_required"),
        ("http://a.test", "local", ["93.184.216.34"], "https_required"),
        ("https://u:p@a.test", "staging", ["93.184.216.34"], "credentials_in_url"),
        ("ftp://a.test", "staging", ["93.184.216.34"], "invalid_url"),
        ("https://*.a.test", "staging", ["93.184.216.34"], "invalid_url"),
        ("https://a.test/path", "staging", ["93.184.216.34"], "invalid_base_url"),
    ],
)
def test_destinations_are_refused(url, env, addresses, code):
    with pytest.raises(PolicyError) as caught:
        pin(connection(url), env, lambda host, port: addresses)
    assert caught.value.code == code


def test_private_ranges_need_an_explicit_narrow_trust():
    docker = connection("http://api.test:8000", allowed_private_cidrs=["172.18.0.0/16"])
    assert pin(docker, "local", lambda h, p: ["172.18.0.3"])[0].address == "172.18.0.3"
    with pytest.raises(PolicyError, match="cidr_too_broad"):
        pin(
            connection("https://a.test", allowed_private_cidrs=["0.0.0.0/0"]),
            "local",
            lambda h, p: ["10.0.0.1"],
        )
    with pytest.raises(PolicyError, match="private_refused"):
        pin(
            connection("https://a.test", allowed_private_cidrs=["10.0.0.0/8"]),
            "production",
            lambda h, p: ["10.0.0.1"],
        )


def test_base_url_must_be_listed():
    c = Connection(base_url="https://a.test", allowed_origins=["https://b.test"])
    with pytest.raises(PolicyError, match="base_not_allowed"):
        pin(c, "staging", lambda h, p: ["93.184.216.34"])


def test_resolver_rules_map_allowed_hosts_and_block_everything_else_last():
    pins = pin(connection("https://a.test"), "staging", lambda h, p: ["93.184.216.34"])
    assert resolver_rules(pins) == "MAP a.test 93.184.216.34, MAP * ~NOTFOUND"
    literal = [Pinned(Origin("http", "127.0.0.1", 80), "127.0.0.1")]
    assert resolver_rules(literal) == "EXCLUDE 127.0.0.1, MAP * ~NOTFOUND"


class Hostile(BaseHTTPRequestHandler):
    hits: ClassVar[list[str]] = []

    def do_GET(self):
        self.hits.append(self.path)
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/internal")
            self.end_headers()
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"v": "' + b"x" * 5000 + b'"}' if self.path == "/big" else b"not json")

    def log_message(self, *args):
        pass


@pytest.fixture
def hostile():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Hostile)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Hostile.hits = []
    yield Pinned(Origin("http", "127.0.0.1", server.server_port), "127.0.0.1")
    server.shutdown()


def context(pin_, **kw):
    base = {
        "run_id": "r",
        "target_id": "t",
        "scenario_id": "s",
        "correlation_id": "c",
        "values": {},
        "pin": pin_,
        "workspace": None,
        "max_bytes": 1024,
        "timeout": 3,
        "environ": {},
    }
    return Context(**{**base, **kw})


@pytest.mark.parametrize(
    "path,detail",
    [
        ("/redirect", "unexpected_status"),
        ("/big", "evidence_too_large"),
        ("/text", "invalid_json"),
    ],
)
def test_untrustworthy_responses_are_unavailable(hostile, path, detail):
    item = asyncio.run(
        RestReadOnly().collect("x", RestSource(adapter="rest", id="x", path=path), context(hostile))
    )
    assert (item.status, item.detail) == ("unavailable", detail)
    assert "/internal" not in Hostile.hits  # the redirect was not followed


def test_a_missing_secret_makes_no_request(hostile):
    source = RestSource(adapter="rest", id="x", path="/text", bearer_env="ABSENT_TOKEN")
    item = asyncio.run(RestReadOnly().collect("x", source, context(hostile)))
    assert item.detail == "secret_not_configured" and Hostile.hits == []


def test_path_values_cannot_climb():
    assert render("/a/{v}", {"v": "x/../y"}, url=True) == "/a/x%2F..%2Fy"
    with pytest.raises(EngineError):
        render("/a/{v}", {"v": ".."}, url=True)


def evidence(ref="db", status="observed", payload=None, **kw):
    return Evidence(
        evidence_id="e1",
        ref=ref,
        run_id="r",
        target_id="t",
        scenario_id="s",
        adapter="a",
        type="application_state",
        observed_at="now",
        correlation_id="c",
        status=status,
        payload=payload,
        **kw,
    )


def check(op, expected=None, item=None, pointer="/v", **kw):
    fields = {"id": "a", "evidence": "db", "pointer": pointer, "op": op, **kw}
    if op != "exists" and "expected_from" not in kw:
        fields["expected"] = expected
    return evaluate(Assertion.model_validate(fields), {"db": item} if item else {}, "c")


def test_three_valued_results():
    assert check("equals", 1, evidence(payload={"v": 1})).result == "passed"
    assert check("equals", 1, evidence(payload={"v": 2})).result == "failed"
    assert check("equals", 1, evidence(status="absent")).code == "entity_not_found"
    assert check("equals", 1, evidence(payload={})).code == "field_missing"
    assert check("equals", 1, evidence(status="unavailable")).result == "indeterminate"
    assert check("equals", 1, None).result == "indeterminate"
    assert check("exists", item=evidence(payload={"v": None})).result == "passed"


def test_types_are_never_coerced():
    assert not same("1", 1) and not same(True, 1) and not same(1, None)
    assert same(1, 1.0) and same({"a": [1]}, {"a": [1]})
    assert check("gt", 0, evidence(payload={"v": "5"})).code == "not_numeric"


@pytest.mark.parametrize(
    "op,value,expected,result",
    [
        ("gt", 2, 1, "passed"),
        ("gte", 1, 1, "passed"),
        ("lt", 2, 1, "failed"),
        ("lte", 1, 1, "passed"),
        ("not_equals", 2, 1, "passed"),
        ("length_equals", [1], 1, "passed"),
        ("length_equals", "a", 1, "failed"),
    ],
)
def test_operations(op, value, expected, result):
    assert check(op, expected, evidence(payload={"v": value})).result == result


def test_a_reference_that_cannot_be_read_is_indeterminate_not_a_defect():
    reference = {"evidence": "other", "pointer": "/v"}
    assert check("equals", item=evidence(payload={"v": 1}), expected_from=reference).result == "indeterminate"


def test_json_pointer():
    assert resolve({"a/b": [{"~": 3}]}, "/a~1b/0/~0") == 3
    assert check("exists", item=evidence(payload={"v": [1]}), pointer="/v/5").result == "failed"
    assert check("exists", item=evidence(payload={"v": [1]}), pointer="/v/-1").result == "failed"


def test_verdict_priority():
    passed = check("equals", 1, evidence(payload={"v": 1}))
    failed = check("equals", 1, evidence(payload={"v": 2}))
    unknown = check("equals", 1, None)
    assert verdict([passed])[0] == "pass"
    assert verdict([passed, failed])[0] == "functional_regression"
    assert verdict([failed, unknown])[0] == "inconclusive"
    assert verdict([])[0] == "inconclusive"
    http = failed.model_copy(update={"evidence": "response:x", "pointer": "/status", "actual": 503})
    assert verdict([http, unknown])[0] == "failed_request"


def snapshot(*lines, url="http://a.test/"):
    return "\n".join(["### Page", f"- Page URL: {url}", "### Snapshot", "```yaml", *lines, "```"])


def test_snapshot_nodes():
    page = parse(
        snapshot(
            "- main [ref=e1]:",
            '  - status "Total" [ref=e2]: "37"',
            '  - button "Say \\"hi\\"" [disabled] [ref=e3]',
            "  - 'button \"A: it''s\" [ref=e4]'",
            '  - textbox "Id" [ref=e5]: AC-1',
        )
    )
    got = {n.ref: (n.role, n.name, n.value, n.disabled) for n in page.nodes}
    assert got["e2"] == ("status", "Total", "37", False)
    assert got["e3"] == ("button", 'Say "hi"', None, True)
    assert got["e4"][1] == "A: it's" and got["e5"][2] == "AC-1"


@pytest.mark.parametrize(
    "text",
    [
        snapshot("- main", url="http://a.test/") + "\n- Page URL: http://evil.test/",
        snapshot("- main") + "\n" + snapshot("- main"),
        snapshot("- main") + "\n### Open tabs",
        "x" * 70_000,
    ],
)
def test_forged_or_oversized_snapshots_are_refused(text):
    with pytest.raises(EngineError):
        parse(text)


def test_page_text_cannot_create_a_control():
    page = parse(snapshot('- paragraph [ref=e1]: "- button \\"Approve\\" [ref=e9]"'))
    assert [n.role for n in page.nodes] == ["paragraph"]
