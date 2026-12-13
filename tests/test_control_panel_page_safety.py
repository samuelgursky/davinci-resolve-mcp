"""Analysis data is shown in the control panel as text, never run as page code.

A clip's analysis file, its name, or a row in the project's database can hold
anything, and the page that shows them holds the token that drives every panel
route. Three layers are pinned here: every value placed in markup is escaped, a
lint that fails when a new template skips that, and a Content-Security-Policy
under which injected markup could not run script anyway.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path

import src.analysis_dashboard as dash
from tests._analysis_folder import analysis_folder
from tests.panel_html_lint import lint, page_script

HARNESS = Path(__file__).with_name("control_panel_page_harness.cjs")
NODE = shutil.which("node")

HOSTILE = "\"'><img src=x onerror=alert(1)><script>alert(2)</script>"
FRIENDLY = "Tom & Jerry <3 \"take\" 'two'"

# The page reads these to pick a view; everything else in a fixture is hostile.
PLAIN_KEYS = {"success", "available", "kind", "corrupt", "result_type", "networked"}


def spread(value, text):
    """The same shape with `text` in place of every other value, numbers included."""
    if isinstance(value, dict):
        return {k: v if k in PLAIN_KEYS else spread(v, text) for k, v in value.items()}
    if isinstance(value, list):
        return [spread(v, text) for v in value]
    return text


def hostile_report(text):
    """An analysis.json with `text` wherever the file allows a value."""
    shot = {
        "shot_index": text, "shot_uuid": text, "description": text, "frame_indices_used": [text, text],
        "time_seconds_start": 1.0, "time_seconds_end": 2.0, "qc_flags": [text], "confidence": {"visual": text},
        "visual": {"shot_size": text, "camera_motion": text}, "content": {"people": [text], "action": text},
        "editorial": {"editorial_role": text}, "editorial_role": text,
    }
    blocks = {
        name: {key: [text] for key in ("genre_indicators", "shot_sizes", "camera_motion", "locations", "actions",
                                       "objects", "visible_text", "notes", "best_moments", "search_tags",
                                       "warnings", "coverage_gaps", "flash_frame_candidates")}
        for name in ("shot_and_style", "content", "cut_understanding", "editing_notes", "cross_shot", "slate", "qc")
    }
    return {
        "clip": {"clip_id": "clip-1", "clip_name": text, "bin_path": text, "file_path": text, "fps": text},
        "analyzed_at": text,
        "technical": {"format": {"duration_seconds": 10.0}, "video": [{"frame_rate": "24/1"}]},
        "visual": {
            "clip_summary": text, "clip_summary_oneliner": text,
            "editorial_classification": {"primary_use": text, "select_potential": text, "energy_arc": text,
                                         "style": text, "genre_indicators": [text], "reason": text},
            "shot_descriptions": [shot, shot], "coverage_groups": [{"name": text}], "continuity_chains": [text],
            "confidence": {"overall": text}, **blocks,
        },
    }


def fixtures(text):
    """What each route answers, the analysis views through the real readers."""
    with analysis_folder() as root:
        folder = Path(root, "clips", "clip-1")
        folder.mkdir(parents=True)
        (folder / "analysis.json").write_text(json.dumps(hostile_report(text)), encoding="utf-8")
        clips = dash.list_analyzed_clips(root)
        clip = dash.get_analyzed_clip(root, "clip-1")
        combined = dash.combined_clip_analysis(root, {"clip_ids": ["clip-1"]})
    assert clips["clips"] and clip["success"] and combined["success"]
    clips["clips"][0]["representative_frame_index"] = text
    combined["sources"][0].update(thumbnail_frame_index=text, shot_count=text)
    plan_row = {"resolve_clip_id": 1, "thumb_frame_index": 1, "shot_index": 1, "clip_name": 1, "description": 1,
                "rationale": 1, "score": 1, "rank": 1, "duration_seconds": 1, "source_frame_range": [1, 2],
                "item_name": 1, "timeline_start_frame": 1, "timeline_end_frame": 2, "track_index": 1,
                "evidence": {"source_gap_seconds": [1, 2]}}

    def plan(kind):
        return spread({"success": True, "plan": {
            "kind": kind, "plan_id": 1, "timeline_name": 1, "summary": 1, "settings": {"a": 1}, "executed_at": 1,
            "saved_at": 1, "execution_summary": {"a": 1}, "decisions": [plan_row], "lifts": [plan_row],
            "keep_ranges": [1], "skipped": [{"item": 1, "reason": 1}], "item": plan_row, "alternates": [plan_row],
            "estimated_duration_seconds": 1}}, text)

    shape = {
        "/api/entities": {"entities": [{"label": 1, "kind_": 1, "description": 1, "shot_count": 1}]},
        "/api/coverage": {"summary": {"clips_total_with_reports": 2, "clips_signed": 1,
                                      "clips_superseded_by_relink": 1, "clips_vision_pending": 1,
                                      "technical_warning_count": 1, "source_trust_distribution": {"x": 1},
                                      "layer_coverage": {"technical": 1, "vision": 1}}},
        "/api/index/query": {"results": [
            {"clip_id": 1, "clip_name": 1, "shot_index": 1, "thumbnail_frame_index": 1, "start_seconds": 1, "fps": 1,
             "snippet": 1, "summary": 1, "result_type": "shot"},
            {"clip_id": 1, "start_seconds": 1, "result_type": "transcript", "summary": 1}]},
        "/api/timeline_versions": {"timelines": [{"timeline_name": 1, "latest_version": 1, "version_count": 1}]},
        "/api/timeline_versions/": {
            "timeline_name": 1,
            "versions": [{"version": 1, "archived_timeline_name": 1, "thumbnail_path": 1, "drt_export_path": 1,
                          "reason": 1, "created_at": 1, "analysis_run_id": 1}, {"version": 2}],
            "edits": [{"edit_type": 1, "before_value": 1, "after_value": 1, "delta": 1, "target_metric": 1,
                       "rationale": 1, "created_at": 1},
                      {"edit_type": 1, "before_value": 1, "after_value": 1, "delta": 1, "archived_timeline_name": 1}]},
        "/api/timeline_versions/action": {
            k: [{"media_pool_item_id": 1, "track_type": 1, "track_index": 1, "in_frame": 1, "out_frame": 1}]
            for k in ("added", "removed", "moved")},
        "/api/edit_plans": {"plans": [{"plan_id": 1, "summary": 1, "executed_at": 1, "saved_at": 1},
                                      {"plan_id": 1, "corrupt": True}]},
        "/api/caps/history": {"history": [{"day_bucket": 1, "vision_tokens": 1}, {"day_bucket": 1}]},
        "/api/caps/refusals": {"events": [{"reason": 1, "clip_id": 1, "job_id": 1, "estimated_vision_tokens": 1,
                                           "occurred_at": 1}]},
        "/api/resolve_ai_usage": {
            "summary": {"totals": {"runs": 1, "successes": 1, "failures": 1, "files_created": 1},
                        "by_op": {text: {"runs": 1, "successes": 1, "files_created": 1, "op_class": 1}}},
            "recent": [{"occurred_at": 1, "op": 1, "actor": 1}]},
        "/api/media_pool_changes": {"changes": [{"action": 1, "target_name": 1, "target_id": 1, "initiator": 1,
                                                 "analysis_run_id": 1, "created_at": 1, "params": {"clip_id": 1}}]},
        "/api/update/history": {"entries": [{"timestamp": 1, "from_version": 1, "to_version": 1, "reason": 1,
                                             "message": 1}]},
        "/api/runs": {"runs": [{"run_id": 1, "label": 1, "status": 1, "started_at": 1, "analysis_run_id": 1}],
                      "current_run_id": 1},
        "/api/advanced/capabilities": {"result": {"core": 1, "optional": {text: {"enables": 1, "install": 1}}}},
        "/api/advanced/lineage?op=list": {"result": {"snapshots": [
            {"snapshot_id": 1, "label": 1, "reel": 1, "cut_count": 1, "created_at": 1}, {"snapshot_id": 2}]}},
        "/api/advanced/lineage?op=verdicts": {
            "result": {"verdicts": [{"cut_index": 1, "verdict": 1, "category": 1, "psnr": 1, "reference_ref": 1}]},
            "tallies": {text: 1}},
        "/api/advanced/lineage?op=diff": {"result": {"a": 1}},
        "/api/mcp/status": {
            "server": {"version": 1, "python_path": 1, "server_path": 1, "resolve_api_path": 1, "resolve_lib_path": 1},
            "transport": {"networked": True, "mode": 1, "url": 1, "token": 1, "has_token": 1},
            "clients": [{"id": 1, "name": 1, "available": True, "notes": 1, "config_path": 1, "installed": 1}]},
        "/api/resolve/media": {
            "project": {"name": 1}, "counts": {"total": 1, "source_clips": 1}, "warnings": [1],
            "clips": [{"clip_id": 1, "clip_name": 1, "name": 1, "bin_path": 1, "file_path": 1, "media_type": 1,
                       "status": 1, "analysis_status": 1, "source_clip": 1, "analyzable": 1, "duration": 1,
                       "resolution": 1, "fps": 1}]},
        "/api/projects": {
            "active": {"project_name": 1, "project_root": 1, "project_id": 1},
            "contexts": [{"project_name": 1, "project_root": 1, "active": 1}],
            "projects": [{"project_name": 1, "project_root": 1, "folder_label": 1, "folder_path": [1],
                          "project_directory": 1}]},
    }
    routes = {path: {**spread(body, text), "success": True} for path, body in shape.items()}
    transcript = spread({"segment_count": 1, "backend": 1, "language": 1, "segments": [
        {"index": 1, "text": 1, "start_seconds": 1, "end_seconds": 1,
         "words": [{"word": 1, "start_seconds": 1, "end_seconds": 1}]}]}, text)
    routes.update({
        "/api/boot": {**spread({"project_name": 1, "project_root": 1, "project_id": 1, "output_root": {"base_root": 1},
                                "resolve": {"product": 1, "version_string": 1, "page": 1}, "mcp_version": 1}, text),
                      "capabilities": {"tools": {text: {"path": text, "install": {"command": text, "notes": text}},
                                                 "ok": {"available": True, "version": text}}},
                      "success": True},
        "/api/clips": clips,
        "/api/clips/": clip,
        "/api/clips/clip-1/transcript": {**transcript, "available": True, "success": True},
        "/api/clips/clip-1/shots/": {
            "success": True, "shot": clip["shots"][0], "corrections": {},
            "frames": [spread({"frame_index": 1, "selection_reason": 1}, text),
                       spread({"frame_index": 1, "time_seconds": 1}, text)]},
        "/api/clips/combined": combined,
        "/api/edit_plans/selects": plan("selects"),
        "/api/edit_plans/tighten": plan("tighten"),
        "/api/edit_plans/swap": plan("swap"),
        "/api/docs": {"success": True, "title": text, "path": "docs/x.md", "content": "\n".join((
            f"# {text}", f"- {text}", f"`{text}` **{text}**", f"![{text}]({text})", f"|{text}|{text}|", "```", text,
            "```"))},
    })
    return routes


STEPS = [
    "await refreshReviewBin()", "await refreshEntitiesCard()", "await refreshReadinessCard()",
    "state.review.selectedBinClipIds.add('clip-1'); renderReviewBin(); state.review.selectedBinClipIds.clear()",
    "await runReviewSearch('img')", "state.review.searchResults = null; await openClipDetail('clip-1')",
    "await openShotDetail(1)", "state.review.editingShot = true; renderShotDetail(); state.review.editingShot = false",
    "await openTranscript('clip-1')",
    "state.review.transcriptFilter = 'img'; renderTranscriptView(); state.review.transcriptFilter = ''",
    "state.review.editingSegmentDraftIndex = 0; renderTranscriptView(); state.review.editingSegmentDraftIndex = null",
    "await openCombinedReview(['clip-1'])",
    "openBinContextMenu({ scope: ['clip-1'], x: 0, y: 0 })",
    "await refreshHistoryTimelines()", "await loadHistoryDetail('t')", "await showDiffBetween('t', 1, 2)",
    "await refreshEditPlans()", "await openEditPlan('selects')", "await openEditPlan('tighten')",
    "await openEditPlan('swap')", "await refreshCapsHistory()", "await refreshCapsRefusals()",
    "await refreshResolveAiOps()", "await refreshMpcTable()", "await refreshUpdateHistory()",
    "await refreshRunScope()", "await refreshAdvancedCapabilities()", "$('cqDbPath').value = 'x'; await cqLoadSnapshots()",
    "await cqShowVerdicts('s')", "await cqShowDiff('a', 'b')", "state.boot = await api('/api/boot'); renderOverview()",
    "await refreshMcpStatus()",
    "state.resolveMedia = await api('/api/resolve/media'); renderResolveMedia(state.resolveMedia); renderOverview()",
    "renderDiagnostics()",
    "state.allProjects = state.projects = await api('/api/projects'); renderProjects(); renderProjectContextSelect()",
    "await loadDoc('readme')", "renderBreadcrumb()",
]


class Page(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.bad, self.text, self.attributes = [], [], []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "iframe", "object", "embed", "base", "form", "link", "meta"):
            self.bad.append(f"<{tag}>")
        for name, value in attrs:
            self.attributes.append(value or "")
            if name.startswith("on") or name == "srcdoc" or (value or "").strip().lower().startswith("javascript:"):
                self.bad.append(f"<{tag} {name}={value!r}>")

    def handle_data(self, data):
        self.text.append(data)


def run_page(script=None, **options):
    if script is None:
        script, _ = page_script(dash.HTML)
    payload = json.dumps({"script": script, **options}).encode("utf-8")
    out = subprocess.run([NODE, str(HARNESS)], input=payload, capture_output=True, check=False, timeout=120)
    if out.returncode:
        raise AssertionError(out.stderr.decode("utf-8", "replace"))
    return json.loads(out.stdout.decode("utf-8"))


@unittest.skipUnless(NODE, "node not on PATH")
class HostileDataInEveryView(unittest.TestCase):
    def test_no_view_lets_a_value_become_markup(self):
        result = run_page(routes=fixtures(HOSTILE), steps=STEPS)
        self.assertEqual(result["errors"], {})
        for step in STEPS:
            with self.subTest(view=step):
                html = result["written"].get(step, [])
                self.assertTrue(html, "this view wrote nothing, so it proves nothing")
                self.assertEqual([b for piece in html for b in Page(piece).bad], [])

    def test_names_with_ampersand_and_angle_bracket_read_as_typed(self):
        result = run_page(routes=fixtures(FRIENDLY), steps=STEPS)
        self.assertEqual(result["errors"], {})
        for step in ("await refreshReviewBin()", "state.review.searchResults = null; await openClipDetail('clip-1')",
                     "await openShotDetail(1)", "await openCombinedReview(['clip-1'])", "await openEditPlan('swap')",
                     "await refreshMpcTable()", "await openTranscript('clip-1')"):
            with self.subTest(view=step):
                pages = [Page(piece) for piece in result["written"][step]]
                text = "\n".join("".join(p.text) for p in pages)
                self.assertIn(FRIENDLY, text)
                shown = text + "\n".join(a for p in pages for a in p.attributes)
                self.assertNotRegex(shown, r"&(amp|lt|gt|quot|#39);", "a value was escaped twice")

    def test_search_highlight_keeps_the_text(self):
        steps = ["$('x').innerHTML = highlightQueryInText('R&D amp <lt>', 'amp lt')",
                 "$('x').innerHTML = renderSearchSnippet('a & [[hi]]<b>[[/hi]] c')"]
        result = run_page(steps=steps)
        self.assertEqual(result["errors"], {})
        self.assertEqual("".join(Page(result["written"][steps[0]][0]).text), "R&D amp <lt>")
        self.assertEqual(result["written"][steps[1]][0], 'a &amp; <mark class="search-hit">&lt;b&gt;</mark> c')

    def test_update_command_quotes_the_folder(self):
        step = "$('x').innerHTML = shellQuote(\"/Users/a b/it's; rm\") + shellQuote('C:\\\\My Files')"
        result = run_page(steps=[step])
        self.assertEqual(result["written"][step], ["'/Users/a b/it'\\''s; rm'\"C:\\My Files\""])


@unittest.skipUnless(NODE, "node not on PATH")
class LaunchTokenInThePage(unittest.TestCase):
    def test_token_leaves_the_address_bar_and_is_used(self):
        for storage in ({}, None):    # None: the browser refuses localStorage
            with self.subTest(storage=storage):
                result = run_page(hash="#token=abc", storage=storage, steps=["panelToken()"])
                self.assertNotIn("load", result["errors"])
                self.assertEqual(result["hash"].find("token="), -1)
                self.assertTrue(result["requests"])
                self.assertEqual({r["authorization"] for r in result["requests"]}, {"Bearer abc"})

    def test_an_open_page_picks_up_the_token_of_a_newer_launch(self):
        steps = ["localStorage.setItem('davinci_panel_token', 'newer')", "fetch(panelToken())"]
        result = run_page(hash="#token=older", storage={}, steps=steps)
        self.assertEqual(result["requests"][-1]["path"], "newer")


class EveryTemplateEscapes(unittest.TestCase):
    def test_the_page_has_no_unescaped_value(self):
        script, first_line = page_script(dash.HTML)
        found = [f"page line {p.line + first_line}: {p.text}" for p in lint(script)]
        self.assertEqual(found, [], "wrap these in escapeHtml(...)")

    def test_the_lint_reports_an_unescaped_value(self):
        for code in (
            "el.innerHTML = `<b>${row.name}</b>`;",
            "el.innerHTML = `<b>${escapeHtml(a)} ${b}</b>`;",
            "el.innerHTML = row.name;",
            "el.innerHTML += '<b>' + row.name;",
            "el.insertAdjacentHTML('beforeend', row.name);",
            "setHtml('x', rows.map(r => `<li>${r.n ?? '?'}</li>`).join(''));",
            "el.innerHTML = `<b>${row.ok ? '' : row.name}</b>`;",
            "el.innerHTML = `<b>${rows.length}</b>`;",
            "el.innerHTML = `<b title=${escapeHtml(row.name)}>x</b>`;",
            "el.outerHTML = '<b></b>';",
            "function f(v) { return `<i>${v}</i>`; } el.innerHTML = f(row.name);",
            "function g(v) { const t = v.name; el.innerHTML = `<i>${t}</i>`; }",
            "function h(rows) { const o = []; o.push(rows[0]); el.innerHTML = o.join(''); }",
            "function k() { let t = ''; t += row.name; el.innerHTML = `<i>${t}</i>`; }",
        ):
            with self.subTest(code=code):
                self.assertTrue(lint(code))

    def test_the_lint_accepts_escaped_values(self):
        for code in (
            "el.innerHTML = `<b>${escapeHtml(row.name)}</b>`;",
            "el.innerHTML = `<b>${row.name ? `<i>${escapeHtml(row.name)}</i>` : ''}</b>`;",
            "el.innerHTML = rows.map((r, i) => `<li>${i + 1} ${escapeHtml(r)}</li>`).join('');",
            "function f(v) { return `<i>${escapeHtml(v)}</i>`; } el.innerHTML = f(row.name);",
            "const ICONS = { a: '<svg></svg>' }; el.innerHTML = `<b>${ICONS[row.icon]}</b>`;",
            "el.textContent = row.name;",
            "alert(`could not open ${row.name}`);",
        ):
            with self.subTest(code=code):
                self.assertEqual(lint(code), [])


class ContentSecurityPolicy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from tests.test_control_panel_auth import _PanelServer
        cls.panel = _PanelServer()
        cls.addClassCleanup(cls.panel.close)
        _, headers, body = cls.panel.request("GET", "/")
        cls.page = body.decode("utf-8")
        cls.policy = dict(part.split(" ", 1) for part in headers["Content-Security-Policy"].split("; "))

    def test_every_script_block_is_allowed_by_its_hash_and_nothing_else_is(self):
        blocks = re.findall(r"<script([^>]*)>(.*?)</script>", self.page, re.S)
        self.assertEqual(len(blocks), len(re.findall(r"<script", self.page)))
        self.assertTrue(blocks)
        expected = []
        for attributes, code in blocks:
            self.assertEqual(attributes, "")
            digest = hashlib.sha256(code.encode("utf-8")).digest()
            expected.append(f"'sha256-{base64.b64encode(digest).decode('ascii')}'")
        self.assertEqual(self.policy["script-src"].split(), expected)

    def test_policy_is_closed_by_default(self):
        self.assertEqual(self.policy["default-src"], "'none'")
        self.assertEqual(self.policy["connect-src"], "'self'")
        for name in ("base-uri", "form-action", "frame-ancestors"):
            self.assertEqual(self.policy[name], "'none'")

    def test_the_page_uses_nothing_the_policy_blocks(self):
        self.assertEqual(re.findall(r"""\son[a-z]+\s*=\s*["'\\{$]""", self.page), [])
        self.assertNotIn("javascript:", self.page.lower())
        self.assertNotRegex(self.page, r"\beval\(|new Function\(")

    def test_images_the_docs_show_may_load(self):
        for doc in dash.DOC_SOURCES.values():
            text = Path(dash._repo_root(), doc["path"]).read_text(encoding="utf-8")
            for url in re.findall(r"!\[[^\]\n]*\]\((https?://[^/)]+)", text):
                self.assertIn(url, self.policy["img-src"].split(), doc["path"])

    def test_data_answers_carry_a_policy_too(self):
        status, headers, _ = self.panel.request("GET", "/api/boot")
        self.assertEqual(status, 401)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")


if __name__ == "__main__":
    unittest.main()
