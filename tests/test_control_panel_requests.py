"""The control panel shows, and saves to, the thing the person picked last.

Answers can arrive in any order. One that belongs to a clip, a search or a
project the person has since left must be dropped, and a save must go to the clip
whose controls were on screen when the button was pressed.
"""
from __future__ import annotations

import re
import unittest

from tests._panel_page import NODE, ROOT_A, ROOT_B, boot_payload, dash, drive

CLIPS = """
  const clip = (id, extra = {}) => ({ success: true, card: { clip_id: id, clip_name: 'Name ' + id },
    shots: [{ shot_index: 1 }, { shot_index: 2 }], shot_count: 2, corrections: { current: {}, changelog: [] },
    editing_notes: {}, ...extra });
  const shot = (n, extra = {}) => ({ success: true, shot_index: n, frames: [],
    shot: { shot_index: n, shot_uuid: 'uuid-' + n, visual: {}, ...extra }, corrections: { current: {}, changelog: [] } });
  const text = id => document.getElementById(id).textContent;
  const star = id => document.querySelector(`#${id} [data-rating-value="4"]`).click();
"""


def booted(root=ROOT_A, **more):
    return {"/api/session": {"success": True}, "/api/boot": boot_payload(root),
            "/api/projects": {"success": True, "active": boot_payload(root)["current"],
                              "contexts": boot_payload(root)["contexts"]},
            "/api/index/status": {"success": True, "exists": False},
            "/api/mcp/status": {"success": True, "clients": []},
            "/api/resolve/media": {"success": True, "resolve_available": True, "clips": []},
            **more}


@unittest.skipUnless(NODE, "node is required to run the page")
class LateAnswers(unittest.TestCase):
    def test_a_rating_goes_to_the_clip_on_screen(self):
        out = drive(CLIPS + """
          openClipDetail('a'); openClipDetail('b'); await settle();
          await net.answer('/api/clips/b', clip('b'));
          await net.answer('/api/clips/a', clip('a'));
          star('reviewClipRating'); await settle();
          return { shown: text('reviewClipHeader'), saved: net.sent('/api/clips/', 'POST').map(r => r.path) };
        """)
        self.assertIn("Name b", out["shown"])
        self.assertEqual(out["saved"], ["/api/clips/b/corrections"])

    def test_a_clip_still_loading_does_not_take_the_ratings_of_the_one_shown(self):
        out = drive(CLIPS + """
          openClipDetail('a'); await settle(); await net.answer('/api/clips/a', clip('a'));
          openClipDetail('b'); await settle();
          star('reviewClipRating'); await settle();
          return { shown: text('reviewClipHeader'), saved: net.sent('/api/clips/', 'POST').map(r => [r.path, r.body.entity_uuid]) };
        """)
        self.assertIn("Name a", out["shown"])
        self.assertEqual(out["saved"], [["/api/clips/a/corrections", "a"]])

    def test_a_shot_rating_goes_to_the_shot_on_screen(self):
        out = drive(CLIPS + """
          openClipDetail('a'); await settle(); await net.answer('/api/clips/a', clip('a'));
          openShotDetail(1); await settle(); await net.answer('/api/clips/a/shots/1', shot(1));
          openShotDetail(2); await settle();
          star('reviewShotRating'); await settle();
          return net.sent('/api/clips/', 'POST').map(r => [r.path, r.body.entity_uuid, r.body.shot_index]);
        """)
        self.assertEqual(out, [["/api/clips/a/corrections", "uuid-1", 1]])

    def test_going_back_is_not_undone_by_a_late_clip(self):
        out = drive(CLIPS + """
          openClipDetail('a'); await settle();
          reviewSetView('bin');
          await net.answer('/api/clips/a', clip('a'));
          return state.review.view;
        """)
        self.assertEqual(out, "bin")

    def test_a_late_search_does_not_replace_the_newer_one(self):
        out = drive("""
          runReviewSearch('old'); runReviewSearch('new'); await settle();
          await net.answer('/api/index/query?q=new', { success: true, results: [] });
          await net.answer('/api/index/query?q=old', { success: true, results: [{ clip_id: 'x', clip_name: 'Old hit' }] });
          return state.review.searchResults.results.length;
        """)
        self.assertEqual(out, 0)

    def test_a_late_timeline_history_does_not_replace_the_newer_one(self):
        out = drive("""
          const answer = name => ({ success: true, timeline_name: name, versions: [{ version: 1, archived_timeline_name: name + '_v01' }], edits: [] });
          selectHistoryTimeline('one'); selectHistoryTimeline('two'); await settle();
          await net.answer('/api/timeline_versions/two', answer('two'));
          await net.answer('/api/timeline_versions/one', answer('one'));
          return document.querySelector('.history-rollback-btn').dataset.rollbackTimeline;
        """)
        self.assertEqual(out, "two")

    def test_a_transcript_is_saved_to_the_clip_it_was_read_from(self):
        out = drive(CLIPS + """
          const transcript = id => ({ success: true, available: true, clip_id: id, revision: 'r-' + id, segment_count: 1,
            segments: [{ index: 0, start_seconds: 0, end_seconds: 2, text: 'words of ' + id }] });
          openTranscript('a'); await settle(); await net.answer('/api/clips/a', clip('a'));
          await net.answer('/api/clips/a/transcript', transcript('a'));
          openTranscript('b'); await settle(); await net.answer('/api/clips/b', clip('b'));
          enterSegmentEdit(0);
          commitSegmentEdit(0); await settle();
          return net.sent('/api/clips/', 'POST').map(r => [r.path, r.body.segments[0].text, r.body.base_revision]);
        """)
        self.assertEqual(out, [["/api/clips/a/transcript/corrections", "words of a", "r-a"]])

    def test_back_from_a_transcript_found_by_search_shows_its_own_clip(self):
        out = drive(CLIPS + """
          openClipDetail('a'); await settle(); await net.answer('/api/clips/a', clip('a'));
          reviewSetView('bin');
          openTranscript('b'); await settle(); await net.answer('/api/clips/b', clip('b'));
          await net.answer('/api/clips/b/transcript', { success: true, available: false, segments: [] });
          $('reviewBackBtn').click(); await settle();
          star('reviewClipRating'); await settle();
          return { shown: text('reviewClipHeader'), saved: net.sent('/api/clips/', 'POST').map(r => r.path) };
        """)
        self.assertIn("Name b", out["shown"])
        self.assertEqual(out["saved"], ["/api/clips/b/corrections"])

    def test_a_clip_that_failed_to_load_leaves_no_controls_behind(self):
        out = drive(CLIPS + """
          openClipDetail('a'); await settle(); await net.answer('/api/clips/a', clip('a'));
          openClipDetail('gone'); await settle(); await net.answer('/api/clips/gone', { success: false, error: 'no such clip' });
          return document.querySelectorAll('#reviewClipRating [data-rating-value], #reviewClipNotes textarea').length;
        """)
        self.assertEqual(out, 0)

    def test_a_clip_opened_by_folder_name_is_rated_under_its_clip_id(self):
        out = drive(CLIPS + """
          openClipDetail('folder-name'); await settle(); await net.answer('/api/clips/folder-name', clip('real-id'));
          star('reviewClipRating'); await settle();
          return net.sent('/api/clips/', 'POST').map(r => r.body.entity_uuid);
        """)
        self.assertEqual(out, ["real-id"])

    def test_one_clip_still_opens_and_shows_the_rating_given(self):
        out = drive(CLIPS + """
          openClipDetail('a'); await settle(); await net.answer('/api/clips/a', clip('a'));
          star('reviewClipRating'); await settle();
          await net.answer('/api/clips/a/corrections', { success: true });
          return document.querySelector('#reviewClipRating .review-stars').dataset.savedRating;
        """)
        self.assertEqual(out, "4")

    def test_a_search_result_opens_its_shot(self):
        out = drive(CLIPS + """
          window.location.hash = '#analysis/review/clip/a/shot/2'; applyInitialRoute(); await settle();
          await net.answer('/api/clips/a', clip('a')); await net.answer('/api/clips/a/shots/2', shot(2));
          return [state.review.view, state.review.currentShotIndex];
        """)
        self.assertEqual(out, ["shot", 2])

    def test_the_chat_moves_the_view_once(self):
        out = drive(CLIPS + """
          state.activePanel = 'analysis'; state.activeSubpages.analysis = 'review';
          const says = { success: true, state: { updated_at: 't1', last_written_by: 'mcp', current_view: 'clip', current_clip_id: 'a' } };
          net.routes['/api/panel_state'] = says;
          pollPanelStateOnce(); await settle(); await net.answer('/api/clips/a', clip('a'));
          const followed = state.review.currentClipId;
          openClipDetail('b'); await settle(); await net.answer('/api/clips/b', clip('b'));
          pollPanelStateOnce(); await settle();
          return [followed, state.review.currentClipId, net.waiting.filter(w => w.path === '/api/clips/a').length];
        """)
        self.assertEqual(out, ["a", "b", 0])

    def test_a_link_to_a_clip_wins_over_what_the_chat_last_showed(self):
        out = drive(CLIPS + """
          await net.answer('/api/panel_state', { success: true, state: { updated_at: 'old', last_written_by: 'mcp',
            current_view: 'clip', current_clip_id: 'stale' } }).catch(() => {});
          return net.requests.map(r => r.path).filter(p => p.includes('stale'));
        """, hash_="#analysis/review/clip/wanted")
        self.assertEqual(out, [])


@unittest.skipUnless(NODE, "node is required to run the page")
class ProjectChanges(unittest.TestCase):
    SWITCH = """
      const other = { project_root: '%s', project_name: 'Second', project_id: 'second', active: true };
      const become = async () => {
        projectSwitchDialog = async () => true;
        state.projects = { contexts: [other] };
        const run = switchProjectContext(other.project_root).catch(e => alerts.push(String(e)));
        await settle();
        await net.answer('/api/context', { success: true, active: other, projects: { contexts: [other] } });
        return run;
      };
    """ % ROOT_B

    def test_every_request_names_the_project_on_screen(self):
        out = drive("""return [net.sent('/api/resolve/media')[0].headers['X-Panel-Project'],
                                net.sent('/api/index/status')[0].headers['X-Panel-Project']];""",
                    routes=booted())
        self.assertEqual(out, ["%2Fanalysis%2Ffirst"] * 2)

    def test_a_late_inventory_is_not_kept_for_the_new_project(self):
        routes = booted()
        del routes["/api/resolve/media"]
        out = drive(self.SWITCH + """
          become(); await settle();
          const before = net.sent('/api/resolve/media').length;
          await net.answer('/api/resolve/media', { success: true, resolve_available: true, project: { name: 'First' },
            clips: [{ clip_id: '1', clip_name: 'from first', source_clip: true }] });
          const kept = [localStorage.getItem('resolveMcpInventory:%s'), state.resolveMedia && state.resolveMedia.project?.name];
          await net.answer('/api/resolve/media', { success: true, resolve_available: true, project: { name: 'Second' }, clips: [] });
          return { before, kept, now: state.resolveMedia.project.name };
        """ % ROOT_B, routes=routes)
        self.assertEqual(out["before"], 2)
        self.assertEqual(out["kept"], [None, None])
        self.assertEqual(out["now"], "Second")

    def test_a_new_project_starts_with_an_empty_review(self):
        out = drive(CLIPS + self.SWITCH + """
          openClipDetail('a'); await settle(); await net.answer('/api/clips/a', clip('a'));
          state.history.selectedTimeline = 'Edit'; state.review.selectedBinClipIds.add('a'); state.mediaETag = 'old';
          openClipDetail('slow'); await settle();
          await become();
          const late = net.waiting.some(w => w.path === '/api/clips/slow');
          await net.answer('/api/clips/slow', clip('slow'));
          return { late, view: state.review.view, clip: state.review.currentClipId, timeline: state.history.selectedTimeline,
                   picked: state.review.selectedBinClipIds.size };
        """, routes=booted())
        self.assertEqual(out, {"late": True, "view": "bin", "clip": None, "timeline": None, "picked": 0})

    def test_a_change_made_elsewhere_is_followed_and_explained(self):
        out = drive(CLIPS + """
          net.routes['/api/projects'] = { success: true, active: { project_root: '%s', project_name: 'Second' }, contexts: [] };
          openClipDetail('a').catch(() => {}); await settle();
          await net.answer('/api/clips/a', { success: false, code: 'PROJECT_CHANGED', error: 'The panel now shows Second.' }, { status: 409 });
          return { root: state.activeContext.project_root, alerts };
        """ % ROOT_B, routes=booted())
        self.assertEqual(out["root"], ROOT_B)
        self.assertEqual(len(out["alerts"]), 1)
        self.assertIn("Second", out["alerts"][0])


class LoaderRule(unittest.TestCase):
    """Every function that loads something picked by the person checks it is still wanted."""

    # Functions that fetch one named thing, or the project's list of them, and show it.
    SHOWS = re.compile(r"\bsetHtml\(|\.innerHTML\s*=|\brender[A-Z]\w*\(|\breviewSetView\(")
    PICKED = re.compile(r"api\((?:`/api/(?:clips|timeline_versions|edit_plans|search|index/query|advanced/lineage|caps|docs)[/?][^`]*\$\{"
                        r"|endpoint|'/api/(?:clips/combined|timeline_versions|edit_plans|clips)')")

    @staticmethod
    def offenders(source):
        found = []
        for match in re.finditer(r"^    async function (\w+)\(.*?^    }$", source, re.M | re.S):
            body = match.group(0)
            if LoaderRule.PICKED.search(body) and LoaderRule.SHOWS.search(body) and not re.search(r"claim\(|viewClaims|previewGeneration", body):
                found.append(match.group(1))
        return found

    def test_no_loader_skips_the_check(self):
        self.assertEqual(self.offenders(dash.HTML), [])

    def test_the_rule_sees_an_offender(self):
        bad = ("    async function openThing(id) {\n      const data = await api(`/api/clips/${id}`);\n"
               "      $('x').innerHTML = data;\n    }\n")
        self.assertEqual(self.offenders(bad), ["openThing"])


if __name__ == "__main__":
    unittest.main()
