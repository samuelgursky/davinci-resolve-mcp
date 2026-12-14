"""What the control panel's buttons, boxes and dialogs do when they are used."""
from __future__ import annotations

import re
import unittest

from tests._panel_page import NODE, dash, drive
from tests.test_control_panel_requests import booted

MEDIA = {"success": True, "resolve_available": True, "project": {"name": "First"}, "clips": [
    {"clip_id": n, "clip_name": f"clip {n}", "source_clip": True, "analyzable": True, "status": "online",
     "analysis_status": "not analyzed"} for n in ("one", "two", "three")]}
CLIENTS = {"success": True, "clients": [{"id": "cursor", "name": "Cursor", "installed": True, "available": True}]}


def defaults(**media):
    payload = {"vision_default": "on", "transcription_default": "yes", "max_timed_markers_per_clip": 12,
               "timed_markers_default": "ask", "slate_detection_default": "ask", "analysis_persistence": "session_only",
               "report_format": "compact", "metadata_overwrite_policy": "preserve_human", "marker_custom_data": "minimal",
               "default_post_operation_page": "stay_put", **media}
    return {"success": True, "defaults": {"media_analysis": payload, "updates": {
        "mode": "notify", "check_interval_hours": 24, "snooze_hours": 24}}}


def routes(**more):
    return booted(**{"/api/resolve/media": MEDIA, "/api/mcp/status": CLIENTS, "/api/setup/defaults": defaults(),
                     "/api/setup/schema": {"success": True, "defaults": {}}, **more})


@unittest.skipUnless(NODE, "node is required to run the page")
class Dialogs(unittest.TestCase):
    ASK = "let said = 'open'; %s.then(v => { said = v; }); await settle();"

    def test_enter_on_cancel_cancels(self):
        for opener in ("brandedConfirm({ title: 'Delete?', tone: 'danger', cancelLabel: 'Keep' })",
                       "projectSwitchDialog('one', 'two')"):
            for button in ("confirmModalCancel", "projectSwitchCancel"):
                if ("projectSwitch" in button) != ("projectSwitch" in opener):
                    continue
                with self.subTest(button=button):
                    out = drive(self.ASK % opener + f"$('{button}').focus(); press('Enter'); await settle(); return said;")
                    self.assertIs(out, False)

    def test_enter_on_the_offered_button_confirms(self):
        for opener in ("brandedConfirm({ title: 'Go?' })", "projectSwitchDialog('one', 'two')"):
            with self.subTest(opener=opener):
                self.assertIs(drive(self.ASK % opener + "press('Enter'); await settle(); return said;"), True)

    def test_enter_with_nothing_focused_still_confirms_and_escape_cancels(self):
        self.assertIs(drive(self.ASK % "brandedConfirm({ title: 'Go?' })"
                            + "document.activeElement.blur(); press('Enter'); await settle(); return said;"), True)
        self.assertIs(drive(self.ASK % "brandedConfirm({ title: 'Go?' })" + "press('Escape'); await settle(); return said;"), False)

    def test_a_button_inside_a_clip_card_keeps_its_own_keys(self):
        out = drive("""
          state.review.clipList = { success: true, clips: [{ clip_id: 'a', clip_name: 'A' }] };
          reviewSetView('bin'); renderReviewBin(); const box = document.querySelector('.review-card-select');
          box.focus(); press('Enter'); await settle();
          const after = [state.review.view, state.review.selectedBinClipIds.size];
          document.querySelector('.review-clip-card').focus(); press('Enter'); await settle();
          return [after, net.sent('/api/clips/a').length];
        """, routes=booted())
        self.assertEqual(out, [["bin", 1], 1])

    def test_a_page_wide_enter_key_never_decides_for_a_button(self):
        """A document-level Enter handler must leave a focused button alone."""
        for handler in re.findall(r"const onKeydown = \(?event\)? => \{.*?\n        \};", dash.HTML, re.S):
            if "'Enter'" in handler:
                self.assertIn("'BUTTON'", handler)


@unittest.skipUnless(NODE, "node is required to run the page")
class Selection(unittest.TestCase):
    def test_unchecking_one_clip_keeps_the_others(self):
        out = drive("""
          const boxes = [...document.querySelectorAll('.clip-select')];
          boxes[0].click();
          return [boxes.map(b => b.checked), selectedPromptClips().map(c => c.clip_id), text()];
          function text() { return $('mediaSelectedCount').textContent; }
        """, routes=routes())
        self.assertEqual(out, [[False, True, True], ["two", "three"], "2 selected"])

    def test_unchecking_every_clip_leaves_none(self):
        out = drive("""document.querySelectorAll('.clip-select').forEach(b => b.click());
                       return selectedPromptClips().length;""", routes=routes())
        self.assertEqual(out, 0)


@unittest.skipUnless(NODE, "node is required to run the page")
class Clients(unittest.TestCase):
    def test_a_client_button_works_once_per_click(self):
        out = drive("""
          state.boot.repo_root = '/repo';
          const button = document.querySelector('[data-analyze-client]');
          button.click(); await settle();
          return { label: button.textContent, disabled: button.disabled, copied: copied.length, says: $('copyPromptStatus').textContent };
        """, routes=routes())
        self.assertEqual(out["label"], "Analyze in Cursor")
        self.assertFalse(out["disabled"])
        self.assertEqual(out["copied"], 1)
        self.assertIn("Opening Cursor", out["says"])

    def test_an_editor_link_survives_a_windows_path(self):
        out = drive("""return [CLIENT_LAUNCHERS.vscode.url('', { repo_root: 'C:\\\\Users\\\\sam #1\\\\what?' }),
                                CLIENT_LAUNCHERS.cursor.url('', { repo_root: '/Users/sam/my repo' })];""")
        self.assertEqual(out, ["vscode://file/C:/Users/sam%20%231/what%3F", "cursor://file/Users/sam/my%20repo"])

    def test_every_button_drawn_later_has_a_handler(self):
        """A listener added once to what is on the page at load never reaches a button drawn later."""
        script = dash.HTML.split("<script>")[-1]
        for attribute in set(re.findall(r'role="menuitem" (data-[\w-]+)=', script)):
            self.assertRegex(script, rf"closest\('[^']*\[{attribute}\]")


@unittest.skipUnless(NODE, "node is required to run the page")
class Menus(unittest.TestCase):
    def test_review_in_the_menu_leaves_the_history(self):
        out = drive("""
          const pick = view => document.querySelector(`[data-subpage-target="review"][data-review-view="${view}"]`).click();
          pick('history'); await settle(); const there = state.review.view;
          pick('bin'); await settle(); return [there, state.review.view];
        """)
        self.assertEqual(out, ["history", "bin"])


@unittest.skipUnless(NODE, "node is required to run the page")
class Prompts(unittest.TestCase):
    def prompt(self, **media):
        return drive("await copyMcpPrompt(); return copied[0];", routes=routes(**{"/api/setup/defaults": defaults(**media)}))

    def test_saved_opt_outs_are_in_the_prompt(self):
        text = self.prompt(vision_default="off", transcription_default="no")
        self.assertRegex(text, r'"vision": \{\s*"enabled": false\s*\}')
        self.assertRegex(text, r'"transcription": \{\s*"enabled": false\s*\}')
        self.assertNotIn("commit_vision", text)
        self.assertRegex(self.prompt(vision_default="technical_only"), r'"vision": \{\s*"enabled": false')

    def test_the_prompt_asks_when_the_saved_choice_is_ask(self):
        text = self.prompt(vision_default="ask", transcription_default="ask")
        self.assertIn("Ask me first", text)

    def test_by_default_both_layers_run_and_pending_vision_is_not_done(self):
        text = self.prompt()
        self.assertIn('"provider": "host_chat_paths"', text)
        self.assertIn('"allow_model_download": true', text)
        self.assertIn("commit_vision", text)
        self.assertRegex(text, r"not finished while .* vision")

    def test_no_prompt_is_made_before_the_choices_are_known(self):
        waiting = routes()
        del waiting["/api/setup/defaults"]
        out = drive("copyMcpPrompt().catch(() => {}); await settle(); return copied.length;", routes=waiting)
        self.assertEqual(out, 0)


@unittest.skipUnless(NODE, "node is required to run the page")
class Settings(unittest.TestCase):
    CAPS = {"success": True, "preset": "standard", "overrides": {"frames_per_clip": 9, "vision_tokens_per_day": None},
            "presets_available": {"standard": {"frames_per_clip": 8}, "minimal": {"frames_per_clip": 2}}}

    def saves(self, steps):
        return drive(steps + """ await settle(); timers.splice(0).forEach(run => run()); await settle();
          return net.sent('/api/caps', 'POST').map(r => r.body);""", routes=routes(**{"/api/caps": self.CAPS}))

    def test_one_cap_edit_sends_only_that_cap(self):
        out = self.saves("""const box = $('capsOvVisionClip'); box.value = '5000';
                            box.dispatchEvent(new PageEvent('input')); box.dispatchEvent(new PageEvent('change'));""")
        self.assertEqual(out, [{"set_overrides": {"vision_tokens_per_clip": "5000"}}])

    def test_choosing_a_preset_sends_no_caps(self):
        out = self.saves("document.querySelector('[data-preset-card=\"minimal\"]').click();")
        self.assertEqual(out, [{"preset": "minimal"}])

    def test_emptying_a_cap_removes_only_that_one(self):
        out = self.saves("""const box = $('capsOvFramesClip'); box.value = '';
                            box.dispatchEvent(new PageEvent('input')); box.dispatchEvent(new PageEvent('change'));""")
        self.assertEqual(out, [{"set_overrides": {"frames_per_clip": ""}}])

    def test_saved_caps_are_shown(self):
        out = drive("return [$('capsOvFramesClip').value, $('capsOvVisionDay').value, $('capsOvVisionClip').value];",
                    routes=routes(**{"/api/caps": self.CAPS}))
        self.assertEqual(out, ["9", "unlimited", ""])

    def test_the_auto_save_box_shows_and_saves_the_setting(self):
        out = drive("""
          await refreshSetupDefaults();
          const box = $('prefAutoSaveAfterArchive'), shown = box.checked;
          delete net.routes['/api/setup/defaults'];
          box.click(); await settle();
          const sent = net.sent('/api/setup/defaults', 'POST').map(r => r.body);
          await net.answer('/api/setup/defaults', { success: false, error: 'disk full' }, { method: 'POST', status: 400 });
          return { shown, sent, after: box.checked, alerts };
        """, routes=routes(**{"/api/setup/defaults": defaults(timeline_versioning_auto_save_after_archive=True)}))
        self.assertTrue(out["shown"])
        self.assertEqual(out["sent"], [{"media_analysis": {"timeline_versioning_auto_save_after_archive": False}}])
        self.assertTrue(out["after"], "a save that failed leaves the box as it was")
        self.assertIn("disk full", out["alerts"][0])

    def test_saving_preferences_sends_only_what_changed(self):
        out = drive("""
          await refreshSetupDefaults();
          $('prefReportFormat').value = 'full';
          await savePreferences();
          return net.sent('/api/setup/defaults', 'POST').map(r => r.body);
        """, routes=routes())
        self.assertEqual(out, [{"media_analysis": {"report_format": "full"}}])


@unittest.skipUnless(NODE, "node is required to run the page")
class Updates(unittest.TestCase):
    STATUS = {"success": True, "status": "update_available", "update_available": True,
              "current_version": "1.0", "latest_version": "2.0"}

    def test_the_badge_learns_of_an_update(self):
        out = drive("""await refreshUpdateStatus({ force: true });
          return [$('versionBadge').classList.contains('has-update'), $('updateStatusBadge').textContent,
                  net.sent('/api/update/status').map(r => r.path).at(-1)];""",
                    routes=routes(**{"/api/update/status": self.STATUS}))
        self.assertEqual(out, [True, "update available: 1.0 → 2.0", "/api/update/status?force=1"])

    def test_an_update_is_confirmed_and_started_once(self):
        out = drive("""
          answers.confirm = false;
          const asks = []; brandedConfirm = async options => { asks.push(options.title); return asks.length > 1; };
          applyUpdateFromUI(); await settle();
          const declined = net.sent('/api/update/apply').length;
          applyUpdateFromUI(); await settle(); applyUpdateFromUI(); await settle();
          return { asks: asks.length, declined, sent: net.sent('/api/update/apply').length };
        """, routes=routes(**{"/api/update/status": self.STATUS}))
        self.assertEqual(out, {"asks": 2, "declined": 0, "sent": 1})

    def test_a_refusal_says_why(self):
        out = drive("""
          brandedConfirm = async () => true;
          const run = applyUpdateFromUI(); await settle();
          await net.answer('/api/update/apply', { success: false, reason: 'dirty_working_tree', message: 'Commit or stash your changes first.' });
          await run; return $('updateActionResult').textContent;
        """, routes=routes(**{"/api/update/status": self.STATUS, "/api/update/history": {"success": True, "entries": []},
                              "/api/restart_needed": {"needed": False}}))
        self.assertIn("Commit or stash your changes first.", out)

    def test_no_function_is_declared_twice(self):
        names = re.findall(r"^    (?:async )?function (\w+)\(", dash.HTML, re.M)
        self.assertGreater(len(names), 200)
        self.assertEqual(sorted({n for n in names if names.count(n) > 1}), [])


@unittest.skipUnless(NODE, "node is required to run the page")
class Errors(unittest.TestCase):
    def said(self, payload, status=200):
        return drive(f"""const asked = api('/api/thing').then(() => 'fine', e => e.message); await settle();
          await net.answer('/api/thing', {payload}, {{ status: {status} }}); return asked;""")

    def test_structured_errors_are_put_in_words(self):
        self.assertEqual(self.said("{ success: false, error: { message: 'No timeline.', remediation: 'Open one.' } }"),
                         "No timeline. Open one.")
        self.assertEqual(self.said("{ error: { message: 'No timeline.' } }"), "No timeline.")
        self.assertEqual(self.said("{ success: false, reason: 'not_a_git_repo' }"), "not a git repo")
        self.assertEqual(self.said("{ success: false, error: 'plain' }", 400), "plain")

    def test_an_answer_that_only_mentions_an_error_is_still_an_answer(self):
        self.assertEqual(self.said("{ success: true, resolve_available: false, error: 'Resolve is closed' }"), "fine")
        self.assertEqual(self.said("{ status: 'confirmation_required', confirm_token: 'x' }"), "fine")


@unittest.skipUnless(NODE, "node is required to run the page")
class ResolveButtons(unittest.TestCase):
    def test_marks_that_did_not_take_are_reported(self):
        out = drive("""
          openClipInResolveAt('a', 5, 9); await settle();
          await net.answer('/api/resolve/open_clip', { success: true, mark_set: { applied: false, error: 'refused' } });
          openClipInResolveAt('a', 5, 9); await settle();
          await net.answer('/api/resolve/open_clip', { success: true, mark_set: { applied: true } });
          return alerts;
        """)
        self.assertEqual(len(out), 1)
        self.assertIn("marks", out[0])

    def test_a_new_timeline_is_reported_under_the_name_it_got(self):
        out = drive("""
          const told = []; brandedConfirm = async options => { told.push(options); return true; };
          sendSelectionToResolveTimeline(['a', 'b']); await settle();
          await net.answer('/api/resolve/create_timeline_from_clips', { success: true, name: 'Real name 2' });
          return told[0].title + ' ' + told[0].body;
        """)
        self.assertIn("Real name 2", out)
        self.assertNotIn("in order", out)

    def test_combined_review_sends_only_the_clips_it_shows(self):
        out = drive("""
          openCombinedReview(['a', 'gone', 'b']); await settle();
          await net.answer('/api/clips/combined', { success: true, clip_count: 2, sources: [{ clip_id: 'a' }, { clip_id: 'b' }],
                                                    missing_clip_ids: ['gone'] });
          $('combinedSendToResolveBtn').click(); await settle();
          return [net.sent('/api/resolve/create_timeline_from_clips').map(r => r.body.clip_ids), $('reviewCombinedMeta').textContent];
        """)
        self.assertEqual(out[0], [["a", "b"]])
        self.assertIn("1 clip left out", out[1])

    def test_a_dropped_connection_is_shown(self):
        out = drive("""
          state.boot = { resolve: { available: true } };
          state.resolveMedia = { resolve_available: false, error: 'Resolve closed' }; renderDiagnostics();
          const now = document.querySelector('#diagnosticsResolve .status-pill').textContent;
          state.resolveMedia = null; renderDiagnostics();
          return [now, document.querySelector('#diagnosticsResolve .status-pill').textContent];
        """)
        self.assertEqual(out, ["Offline", "Connected"])


@unittest.skipUnless(NODE, "node is required to run the page")
class History(unittest.TestCase):
    def test_a_comparison_needs_no_resolve_and_shows_trims(self):
        out = drive("""
          showDiffBetween('Edit', 1, 2); await settle();
          const asked = net.requests.filter(r => r.path.includes('timeline_versions')).map(r => [r.method, r.path]);
          await net.answer('/api/timeline_versions/diff', { success: true, added: [], removed: [], moved: [],
            trimmed: [{ media_pool_item_id: 'm1', track_type: 'video', track_index: 1, in_frame: 0, out_frame: 40, out_frame_before: 90 }] });
          return [asked, $('historyDiffBody').textContent];
        """)
        self.assertEqual(out[0], [["GET", "/api/timeline_versions/diff?timeline_name=Edit&from_version=1&to_version=2"]])
        self.assertIn("trimmed (1)", out[1])
        self.assertIn("0–90", out[1])

    def test_edits_are_listed_under_the_version_saved_before_them(self):
        out = drive("""
          renderHistoryDetail({ timeline_name: 'Edit', versions: [
              { version: 1, archived_timeline_name: 'Edit_archived_v01', created_at: '2026-01-01T10:00:00Z', analysis_run_id: 'r1' },
              { version: 2, archived_timeline_name: 'Edit_archived_v02', created_at: '2026-01-01T12:00:00Z', analysis_run_id: 'r2' }],
            edits: [{ edit_type: 'first', timeline_before: 'Edit', timeline_after: 'Edit', created_at: '2026-01-01T10:00:05Z' },
                    { edit_type: 'second', timeline_before: 'Edit', timeline_after: 'Edit', created_at: '2026-01-01T12:00:05Z' },
                    { edit_type: 'earlier', timeline_before: 'Edit', timeline_after: 'Edit', created_at: '2025-12-31T00:00:00Z' }] });
          return [...document.querySelectorAll('.history-version-card')].map(c => [
            c.querySelector('.version-label').textContent, [...c.querySelectorAll('.edit-type')].map(e => e.textContent)]);
        """)
        self.assertEqual(out, [["v2", ["second"]], ["v1", ["first"]],
                               ["Recent edits (no matching archive)", ["earlier"]]])


@unittest.skipUnless(NODE, "node is required to run the page")
class ShotEditor(unittest.TestCase):
    OPEN = """
      state.review.currentClipId = 'a'; state.review.view = 'shot'; state.review.currentShotIndex = 1;
      state.review.currentShotData = { success: true, frames: [], corrections: { current: {
          'shot:u1:visual.framing': { value: 'group', source: 'human' } } },
        shot: { shot_uuid: 'u1', visual: { framing: 'single', lighting: 'soft' },
                content: { objects_of_note: ['lamp', 'desk'], visible_text: [] }, editorial: { best_moment: { time: 3, why: 'smile' } } } };
      state.review.editingShot = true; renderShotDetail();
      const field = p => document.querySelector(`[data-field-input="${p}"]`);
      const save = async p => { document.querySelector(`[data-save-field="${p}"]`).click(); await settle();
        return net.sent('/api/clips/a/corrections', 'POST').at(-1)?.body.new_value; };
    """

    def test_the_editor_starts_from_the_corrected_value(self):
        self.assertEqual(drive(self.OPEN + "return field('visual.framing').value;"), "group")

    def test_lists_and_objects_keep_their_shape(self):
        out = drive(self.OPEN + """return [await save('content.objects_of_note'), await save('editorial.best_moment')];""")
        self.assertEqual(out, [["lamp", "desk"], {"time": 3, "why": "smile"}])

    def test_a_list_can_be_edited(self):
        out = drive(self.OPEN + """field('content.objects_of_note').value = '["lamp", "chair"]'; return save('content.objects_of_note');""")
        self.assertEqual(out, ["lamp", "chair"])

    def test_a_broken_list_is_not_saved(self):
        out = drive(self.OPEN + """field('content.objects_of_note').value = '["lamp"'; await save('content.objects_of_note');
                                   return [net.sent('/api/clips/a/corrections', 'POST').length, alerts.length];""")
        self.assertEqual(out, [0, 1])

    def test_text_is_still_text(self):
        out = drive(self.OPEN + """field('visual.lighting').value = 'hard'; return save('visual.lighting');""")
        self.assertEqual(out, "hard")


@unittest.skipIf(NODE is None, "needs Node")
class Translating(unittest.TestCase):
    """Choosing Chinese translates the panel's own words, never the user's."""

    SHOW = """
      const show = html => { const box = document.createElement('div'); box.innerHTML = html; document.body.appendChild(box);
                             localizeControlPanelTree(box); return box.textContent; };
      setControlPanelLocale('zh-CN');
    """

    def test_text_the_user_typed_is_left_alone(self):
        for html in ('<div contenteditable="true"><span>Media</span></div>', '<textarea>Media</textarea>', "<pre>Media</pre>",
                     '<b translate="no">Media</b>'):
            with self.subTest(html=html):
                self.assertEqual(drive(self.SHOW + f"return show({html!r});"), "Media")

    def test_words_that_are_also_javascript_names_stay_text(self):
        for word in ("constructor", "toString", "valueOf"):
            with self.subTest(word=word):
                self.assertEqual(drive(self.SHOW + f"return show('<b>{word}</b>');"), word)

    def test_labels_are_translated(self):
        self.assertEqual(drive(self.SHOW + "return show('<b>Media</b>');"), "\u5a92\u4f53")

    def test_names_and_transcripts_on_the_page_are_marked_as_the_users(self):
        script = dash.HTML
        for shown in ("clip.clip_name || 'Untitled'", "clip.clip_name || ''", "project.project_name || 'Untitled'", "tl.timeline_name",
                      "card.clip_name || ''", "row.clip_name || row.clip_key || ''", "clip.clip_summary_oneliner"):
            found = re.findall(r"<(?:b|div|span)([^<>]*)>\$\{escapeHtml\(" + re.escape(shown) + r"\)\}", script)
            with self.subTest(shown=shown):
                self.assertTrue(found)
                for attributes in found:
                    self.assertIn('translate="no"', attributes)


@unittest.skipIf(NODE is None, "needs Node")
class BulkTag(unittest.TestCase):
    def test_a_tag_is_added_to_the_corrected_list(self):
        out = drive("""
          await handleBulkAddTag(['a'], 'beach'); await settle();
          return net.sent('/api/clips/a/corrections', 'POST').map(r => r.body.new_value);
        """, routes={"/api/clips/a": {"success": True, "editing_notes": {"search_tags": ["old"]}, "corrections": {"current": {
            "clip:a:editing_notes.search_tags": {"value": ["old", "added before"], "source": "human"}}}},
            "/api/clips/a/corrections": {"success": True}})
        self.assertEqual(out, [["old", "added before", "beach"]])


class Styles(unittest.TestCase):
    css = dash.HTML.split("<script>")[0]

    def test_every_css_variable_used_is_defined(self):
        defined = set(re.findall(r"(--[\w-]+)\s*:", dash.HTML))
        used = set(re.findall(r"var\((--[\w-]+)\s*\)", dash.HTML))
        self.assertEqual(sorted(used - defined), [])

    def test_the_context_menu_is_above_the_fixed_bars(self):
        def layer(selector):
            block = re.search(rf"^\s*{re.escape(selector)} \{{(.*?)\}}", self.css, re.M | re.S).group(1)
            return int(re.search(r"z-index:\s*(\d+)", block).group(1))
        self.assertGreater(layer(".context-menu"), layer(".lab-navbar"))

    def test_narrow_windows_do_not_cut_off_the_menus(self):
        for media in re.findall(r"@media \(max-width: 980px\) \{(.*?)\n    \}", self.css, re.S):
            for rule in re.findall(r"\.control-tabs\s*\{(.*?)\}", media, re.S):
                self.assertNotRegex(rule, r"overflow(-x)?:\s*(auto|scroll|hidden)")

    def test_editable_and_copyable_text_can_be_selected(self):
        block = re.search(r"([^{}]*)\{[^{}]*user-select:\s*text", self.css)
        self.assertIsNotNone(block)
        for selector in ('[contenteditable="true"]', "pre", "code"):
            self.assertIn(selector, block.group(1))


if __name__ == "__main__":
    unittest.main()
