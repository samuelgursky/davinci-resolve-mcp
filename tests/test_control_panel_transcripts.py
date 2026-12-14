"""Editing a transcript on the control panel keeps the words, their times, and what was typed."""
from __future__ import annotations

import json
import unittest

from tests._panel_page import NODE, drive


def word(text, start, end):
    return {"word": text, "start_seconds": start, "end_seconds": end}


SEGMENTS = [
    {"index": 0, "start_seconds": 0, "end_seconds": 4, "text": "one two three four", "speaker": "Ann",
     "words": [word("one", 0, 1), word("two", 1, 2), word("three", 2, 3), word("four", 3, 4)]},
    {"index": 1, "start_seconds": 4, "end_seconds": 6, "text": "five six"},
]

OPEN = """
  const segments = %s;
  Object.assign(state.review, { view: 'transcript', currentClipId: 'a', currentClipData: { success: true, card: { clip_id: 'a' } },
    currentTranscriptData: { success: true, available: true, segment_count: 2, revision: 'r1', segments } });
  const edit = (index, typed) => { enterSegmentEdit(index);
    const box = document.querySelector('[data-words-edit], textarea.segment-text-edit');
    if (typed != null) { if (box.tagName === 'TEXTAREA') box.value = typed; else box.textContent = typed; } return box; };
  const press_ = async name => { document.querySelector(name).click(); await settle(); };
  const sent = () => net.sent('/api/clips/a/transcript/corrections', 'POST').map(r => r.body);
  const shape = list => list.map(s => [s.text, s.start_seconds, s.end_seconds, (s.words || []).map(w => [w.word, w.start_seconds, w.end_seconds])]);
"""


class TranscriptPage(unittest.TestCase):
    def page(self, steps):
        return drive(OPEN % json.dumps(SEGMENTS) + steps)


@unittest.skipUnless(NODE, "node is required to run the page")
class Editing(TranscriptPage):
    def test_splitting_uses_what_was_typed(self):
        first, second, _ = self.page("""edit(0, 'one TWO three four'); await press_('[data-structural-op="split"]'); return shape(sent()[0].segments);""")
        self.assertEqual(first, ["one TWO", 0, 2, [["one", 0, 1], ["TWO", 1, 2]]])
        self.assertEqual(second, ["three four", 2, 4, [["three", 2, 3], ["four", 3, 4]]])

    def test_splitting_never_cuts_a_word_or_repeats_text(self):
        for caret, halves in ((6, ["five", "six"]), (0, ["five", "six"]), (2, ["five", "six"]), (8, ["five", "six"])):
            with self.subTest(caret=caret):
                out = self.page(f"""const box = edit(1); box.selectionStart = {caret};
                  await press_('[data-structural-op="split"]'); return shape(sent()[0].segments);""")
                self.assertEqual([s[0] for s in out[1:]], halves)
                self.assertEqual(out[1][2], out[2][1])

    def test_one_word_cannot_be_split(self):
        out = self.page("""edit(1, 'five'); await press_('[data-structural-op="split"]'); return [sent().length, alerts.length];""")
        self.assertEqual(out, [0, 1])

    def test_merging_keeps_the_words_of_both(self):
        out = self.page("""edit(0, 'one two three for'); await press_('[data-structural-op="merge"]'); return sent()[0].segments;""")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["text"], "one two three for five six")
        self.assertEqual([w["word"] for w in out[0]["words"]], out[0]["text"].split())
        times = [t for w in out[0]["words"] for t in (w["start_seconds"], w["end_seconds"])]
        self.assertEqual(times, sorted(times))
        self.assertAlmostEqual(times[-1], 6)

    def test_times_never_run_backwards_after_an_edit(self):
        for typed in ("four one two three", "two one three four", "one one two four", "zero one two three four five"):
            with self.subTest(typed=typed):
                out = self.page(f"edit(0, '{typed}'); await press_('[data-segment-save]'); return sent()[0].segments[0];")
                times = [t for w in out["words"] for t in (w["start_seconds"], w["end_seconds"])]
                self.assertEqual(times, sorted(times))
                self.assertEqual([w["word"] for w in out["words"]], typed.split())

    def test_a_plain_word_change_keeps_every_other_time(self):
        out = self.page("edit(0, 'one 2 three four'); await press_('[data-segment-save]'); return [shape(sent()[0].segments), sent()[0].base_revision, sent()[0].segments[0].speaker];")
        self.assertEqual(out[0][0], ["one 2 three four", 0, 4, [["one", 0, 1], ["2", 1, 2], ["three", 2, 3], ["four", 3, 4]]])
        self.assertEqual(out[1:], ["r1", "Ann"])

    def test_a_refused_save_keeps_what_was_typed(self):
        out = self.page("""edit(1, 'five seven'); await press_('[data-segment-save]');
          await net.answer('/api/clips/a/transcript/corrections', { success: false, error: 'changed elsewhere' }, { method: 'POST', status: 409 });
          return [document.querySelector('textarea.segment-text-edit')?.value, alerts.length];""")
        self.assertEqual(out, ["five seven", 1])

    def test_a_second_save_waits_for_the_first(self):
        out = self.page("""edit(1, 'five seven'); await press_('[data-segment-save]'); await press_('[data-segment-save]'); return sent().length;""")
        self.assertEqual(out, 1)

    def test_a_save_that_lands_after_leaving_does_not_bring_the_clip_back(self):
        out = self.page("""edit(1, 'x y'); await press_('[data-segment-save]'); reviewSetView('bin');
          await net.answer('/api/clips/a/transcript/corrections', { success: true }, { method: 'POST' }); return state.review.view;""")
        self.assertEqual(out, "bin")

    def test_clicking_a_word_being_edited_leaves_resolve_alone(self):
        out = self.page("""renderTranscriptView(); document.querySelector('.transcript-word').click(); await settle();
          const reading = net.sent('/api/resolve/open_clip').length;
          edit(0); document.querySelector('[data-words-edit] .transcript-word').click(); await settle();
          return [reading, net.sent('/api/resolve/open_clip').length];""")
        self.assertEqual(out, [1, 1])


@unittest.skipUnless(NODE, "node is required to run the page")
class Retranscribing(TranscriptPage):
    def test_it_says_edits_are_replaced_and_asks_the_server_to(self):
        out = self.page("""state.review.currentTranscriptData.has_corrections = true;
          let asked; brandedConfirm = async o => { asked = o; return true; };
          regenerateTranscript(); await settle();
          return [asked.body + asked.detail, net.sent('/api/clips/a/transcript/regenerate', 'POST')[0].body];""")
        self.assertRegex(out[0], "edits")
        self.assertEqual(out[1], {"with_words": True, "replace_edits": True})

    def test_without_edits_nothing_is_said_to_be_replaced(self):
        out = self.page("""brandedConfirm = async () => true; regenerateTranscript(); await settle();
          return net.sent('/api/clips/a/transcript/regenerate', 'POST')[0].body;""")
        self.assertEqual(out, {"with_words": True})

    def test_a_finish_on_another_clip_does_not_pull_the_person_back(self):
        out = self.page("""brandedConfirm = async () => true; regenerateTranscript(); await settle();
          reviewSetView('bin'); state.review.currentClipId = 'b';
          await net.answer('/api/clips/a/transcript/regenerate', { success: true }, { method: 'POST' });
          return [state.review.view, net.sent('/api/clips/a/transcript').length];""")
        self.assertEqual(out[0], "bin")

    def test_an_open_edit_must_be_finished_first(self):
        out = self.page("""edit(1, 'x'); let asked = 0; brandedConfirm = async () => { asked += 1; return true; };
          await regenerateTranscript(); return [asked, alerts.length, document.querySelector('textarea.segment-text-edit')?.value];""")
        self.assertEqual(out, [0, 1, "x"])


if __name__ == "__main__":
    unittest.main()
