import json
import urllib.error
import urllib.request

_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never through a proxy from the environment


def get(url):
    try:
        with _DIRECT.open(url, timeout=2) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_longest_prefix_wins_and_unmatched_is_404(http):
    http.reply("GET", "/v1/calls/x", 200, {"which": "short"})
    http.reply("GET", "/v1/calls/x/listen", 200, {"which": "long"})
    assert get(http.url + "/v1/calls/x/listen?after=1")[1] == {"which": "long"}
    assert get(http.url + "/v1/calls/x")[1] == {"which": "short"}
    assert get(http.url + "/other")[0] == 404


def test_replies_on_one_prefix_are_used_in_order_and_the_last_repeats(http):
    http.reply("GET", "/a", 200, {"n": 1})
    http.reply("GET", "/a", 200, {"n": 2})
    assert [get(http.url + "/a")[1]["n"] for _ in range(3)] == [1, 2, 2]
