"""DASH BaseURL inheritance and absolute SegmentTemplate references (#87).

Each MPD/Period/AdaptationSet/Representation level resolves its BaseURL against
its parent's, sibling scopes stay separate, and absolute templates stay proxied
with their $...$ placeholders and query intact.
"""

import os
import sys
import xml.etree.ElementTree as ET
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from fastapi.responses import Response
from fastapi.testclient import TestClient

import api
from stream_manager import DashProcessor

NS = "urn:mpeg:dash:schema:mpd:2011"
PROXY = "/dash/s1"
SEGMENT_PREFIX = f"{PROXY}/segment/cid-1/"
MANIFEST_BASE = "https://origin.test/manifests/"


def _mpd(body: str) -> str:
    return f'<MPD xmlns="{NS}" type="static">{body}</MPD>'


def _process(body: str) -> ET.Element:
    processor = DashProcessor(PROXY, "cid-1", stream_id="s1")
    return ET.fromstring(processor.process_manifest(_mpd(body), PROXY, MANIFEST_BASE))


def _q(tag: str) -> str:
    return f"{{{NS}}}{tag}"


def _decode(proxied: str) -> str:
    """Upstream directory behind a rewritten BaseURL or template prefix."""
    assert proxied.startswith(SEGMENT_PREFIX), proxied
    token = proxied[len(SEGMENT_PREFIX) :].split("/", 1)[0]
    base = DashProcessor.verify_base(token, "s1")
    assert base is not None
    return base


def _bases(elem: ET.Element) -> list:
    return [_decode(b.text) for b in elem.findall(_q("BaseURL"))]


def _first(root: ET.Element, path: str) -> ET.Element:
    return root.find(path.replace("{}", "{" + NS + "}"))


ISSUE_MANIFEST = """<BaseURL>https://cdn.test/root/</BaseURL><Period>
<BaseURL>period/</BaseURL><AdaptationSet><Representation id="v">
<BaseURL>video/</BaseURL><SegmentTemplate media="seg-$Number$.m4s"/>
</Representation></AdaptationSet></Period>"""


class TestBaseUrlHierarchy:
    def test_nested_bases_resolve_through_every_level(self):
        root = _process(ISSUE_MANIFEST)

        assert _bases(root) == ["https://cdn.test/root/"]
        period = _first(root, "{}Period")
        assert _bases(period) == ["https://cdn.test/root/period/"]
        representation = _first(root, ".//{}Representation")
        assert _bases(representation) == ["https://cdn.test/root/period/video/"]
        # A plain relative template still resolves against that BaseURL
        template = representation.find(_q("SegmentTemplate"))
        assert template.get("media") == "seg-$Number$.m4s"

    def test_sibling_scopes_do_not_share_bases(self):
        root = _process(
            "<Period><BaseURL>p/</BaseURL>"
            '<AdaptationSet id="a"><BaseURL>audio/</BaseURL></AdaptationSet>'
            '<AdaptationSet id="b"><Representation id="r">'
            "<BaseURL>video/</BaseURL></Representation></AdaptationSet>"
            "</Period>"
        )
        a, b = root.findall(f".//{_q('AdaptationSet')}")
        assert _bases(a) == [MANIFEST_BASE + "p/audio/"]
        assert _bases(b) == []
        assert _bases(b.find(_q("Representation"))) == [MANIFEST_BASE + "p/video/"]

    def test_manifest_with_only_nested_bases_gets_an_mpd_base(self):
        root = _process(
            '<Period id="1"><BaseURL>one/</BaseURL></Period>'
            '<Period id="2"><AdaptationSet><SegmentTemplate media="s-$Number$.m4s"/>'
            "</AdaptationSet></Period>"
        )
        # Period 2 has no BaseURL, so it must fall back to the manifest location,
        # not to the proxy's own manifest path.
        assert _bases(root) == [MANIFEST_BASE]
        first, second = root.findall(_q("Period"))
        assert _bases(first) == [MANIFEST_BASE + "one/"]
        assert _bases(second) == []

    def test_alternative_bases_each_get_the_child_path(self):
        root = _process(
            '<BaseURL serviceLocation="a">https://a.test/</BaseURL>'
            '<BaseURL serviceLocation="b">https://b.test/</BaseURL>'
            "<Period><BaseURL>p/</BaseURL></Period>"
        )
        assert _bases(root) == ["https://a.test/", "https://b.test/"]
        period_bases = _first(root, "{}Period").findall(_q("BaseURL"))
        assert [_decode(b.text) for b in period_bases] == [
            "https://a.test/p/",
            "https://b.test/p/",
        ]
        assert [b.get("serviceLocation") for b in period_bases] == ["a", "b"]

    def test_empty_root_base_becomes_the_manifest_location(self):
        root = _process(
            "<BaseURL/><Period><AdaptationSet>"
            '<SegmentTemplate media="s-$Number$.m4s"/></AdaptationSet></Period>'
        )
        assert _bases(root) == [MANIFEST_BASE]

    def test_empty_child_base_is_the_parent_base(self):
        root = _process("<BaseURL>https://a.test/</BaseURL><Period><BaseURL/></Period>")
        assert _bases(_first(root, "{}Period")) == ["https://a.test/"]

    def test_child_location_under_several_hosts_keeps_them_apart(self):
        root = _process(
            '<BaseURL serviceLocation="a">https://a.test/</BaseURL>'
            '<BaseURL serviceLocation="b">https://b.test/</BaseURL>'
            '<Period><BaseURL serviceLocation="x">p/</BaseURL></Period>'
        )
        period_bases = _first(root, "{}Period").findall(_q("BaseURL"))
        assert [b.get("serviceLocation") for b in period_bases] == ["a", "b"]

    def test_child_location_kept_under_a_single_host(self):
        root = _process(
            '<BaseURL serviceLocation="a">https://a.test/</BaseURL>'
            '<Period><BaseURL serviceLocation="x">p/</BaseURL></Period>'
        )
        (period_base,) = _first(root, "{}Period").findall(_q("BaseURL"))
        assert period_base.get("serviceLocation") == "x"

    def test_absolute_child_base_ignores_parent(self):
        root = _process(
            "<BaseURL>https://a.test/</BaseURL>"
            "<Period><BaseURL>https://other.test/x/</BaseURL>"
            "<AdaptationSet><BaseURL>y/</BaseURL></AdaptationSet></Period>"
        )
        assert _bases(_first(root, "{}Period")) == ["https://other.test/x/"]
        assert _bases(_first(root, ".//{}AdaptationSet")) == ["https://other.test/x/y/"]


class TestSegmentTemplateReferences:
    def _template(self, attrs: str, levels: str = "") -> ET.Element:
        root = _process(
            f"<Period><AdaptationSet>{levels}<Representation id='v'>"
            f"<SegmentTemplate {attrs}/></Representation></AdaptationSet></Period>"
        )
        return _first(root, ".//{}SegmentTemplate")

    def test_absolute_media_and_initialization_stay_proxied(self):
        template = self._template(
            'media="https://cdn.test/video/seg-$Number$.m4s?token=synthetic" '
            'initialization="https://cdn.test/video/init.mp4"'
        )
        media = template.get("media")
        assert _decode(media) == "https://cdn.test/video/"
        assert media.endswith("/seg-$Number$.m4s?token=synthetic")
        init = template.get("initialization")
        assert _decode(init) == "https://cdn.test/video/"
        assert init.endswith("/init.mp4")

    def test_placeholder_in_directory_stays_for_the_player(self):
        template = self._template(
            'media="https://cdn.test/$RepresentationID$/$Time$.m4s"'
        )
        media = template.get("media")
        assert _decode(media) == "https://cdn.test/"
        assert media.endswith("/$RepresentationID$/$Time$.m4s")

    def test_query_before_any_path_placeholder(self):
        template = self._template('media="https://cdn.test/live.m4s?n=$Number$"')
        media = template.get("media")
        assert _decode(media) == "https://cdn.test/"
        assert media.endswith("/live.m4s?n=$Number$")

    def test_parent_relative_template_is_resolved_upstream(self):
        template = self._template('media="../shared/seg-$Number$.m4s"')
        media = template.get("media")
        assert _decode(media) == "https://origin.test/shared/"
        assert media.endswith("/seg-$Number$.m4s")

    def test_parent_relative_template_left_when_a_deeper_base_decides(self):
        root = _process(
            "<Period><AdaptationSet>"
            '<SegmentTemplate media="../seg-$Number$.m4s"/>'
            "<Representation id='v'><BaseURL>v1/</BaseURL></Representation>"
            "</AdaptationSet></Period>"
        )
        template = _first(root, ".//{}SegmentTemplate")
        assert template.get("media") == "../seg-$Number$.m4s"

    def test_empty_deeper_base_does_not_block_the_rewrite(self):
        root = _process(
            "<Period><AdaptationSet>"
            '<SegmentTemplate media="../seg-$Number$.m4s"/>'
            "<Representation id='v'><BaseURL/></Representation>"
            "</AdaptationSet></Period>"
        )
        media = _first(root, ".//{}SegmentTemplate").get("media")
        assert _decode(media) == "https://origin.test/"
        assert media.endswith("/seg-$Number$.m4s")

    def test_root_relative_segment_url_goes_through_file_route(self):
        root = _process(
            "<Period><AdaptationSet><Representation id='v'><SegmentList>"
            '<SegmentURL media="/vod/seg1.m4s?t=1"/></SegmentList>'
            "</Representation></AdaptationSet></Period>"
        )
        media = _first(root, ".//{}SegmentURL").get("media")
        assert media.startswith(f"{PROXY}/file?")
        assert parse_qs(urlparse(media).query)["url"] == [
            "https://origin.test/vod/seg1.m4s?t=1"
        ]


def test_expanded_absolute_template_reaches_the_signed_upstream():
    """What the player does with the rewritten template: expand it, request it."""
    template = TestSegmentTemplateReferences()._template(
        'media="https://cdn.test/video/seg-$Number$.m4s?token=synthetic"'
    )
    request_path = template.get("media").replace("$Number$", "7")

    with patch("api.stream_manager") as sm:
        sm.register_client = AsyncMock()
        sm.proxy_dash_segment = AsyncMock(return_value=Response(b"segment"))
        resp = TestClient(api.app).get(request_path)

    assert resp.status_code == 200
    assert (
        sm.proxy_dash_segment.await_args.args[2]
        == "https://cdn.test/video/seg-7.m4s?token=synthetic"
    )
