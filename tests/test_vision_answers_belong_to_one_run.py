"""An answer from the host is stored only for the run that asked, and never over a person's."""
import inspect
import json
import os
import re
import sys
import types
import unittest
from unittest import mock

from src.utils import analysis_store, deep_vision, embeddings, entities, shot_relationships, timeline_brain_db
from tests.test_analysis_store import make_report
from tests.test_deep_vision import DeepVisionBase, deep_entry
from tests.test_entities import EntitiesBase, _vec
from tests.test_shot_relationships import ShotRelationshipsBase


class DeepAnswers(DeepVisionBase):
    def setUp(self):
        super().setUp()
        self.clip, self.report = self._ingest()

    def ask(self, *shots):
        params = {"clip_ref": self.clip, "shot_indices": list(shots) or None}
        first = deep_vision.deepen_clip(self.root, **params)
        return deep_vision.deepen_clip(self.root, **params, confirm_token=first["confirm_token"])

    def answer(self, entries, **params):
        return deep_vision.commit_shot_vision(self.root, shots=entries, clip_ref=self.clip, **params)

    def descriptions(self):
        shots = analysis_store.export_report(self.root, self.clip)["visual"]["shot_descriptions"]
        return {shot["shot_index"]: shot.get("description") for shot in shots}

    def test_the_token_is_required_and_belongs_to_one_run(self):
        first, second = self.ask(2)["vision_token"], self.ask(2)["vision_token"]
        self.assertNotEqual(first, second)
        refused = self.answer([deep_entry(2, "no token")])
        self.assertEqual(refused["code"], "VISION_TOKEN_REQUIRED")
        self.assertTrue(self.answer([deep_entry(2, "first")], vision_token=first)["success"])
        replayed = self.answer([deep_entry(2, "again")], vision_token=first)
        self.assertTrue(replayed["replayed"])
        self.assertEqual(self.descriptions()[2], "first")

    def test_shots_that_changed_since_are_not_described(self):
        token = self.ask(2)["vision_token"]
        self.report["visual"]["shot_descriptions"] = [
            {"shot_index": 1, "time_seconds_start": 0.0, "time_seconds_end": 3.0, "description": "new one"},
            {"shot_index": 2, "time_seconds_start": 3.0, "time_seconds_end": 20.0, "description": "new two"}]
        self.report["analyzed_at"] = "2026-07-01T00:00:00Z"
        self._ingest(self.report)
        refused = self.answer([deep_entry(2, "the old shot")], vision_token=token)
        self.assertFalse(refused["success"])
        self.assertEqual(self.descriptions(), {1: "new one", 2: "new two"})

    def test_only_shots_that_were_shown_can_be_described(self):
        token = self.ask(2)["vision_token"]
        self.assertFalse(self.answer([deep_entry(1, "not shown")], vision_token=token)["success"])
        self.assertFalse(self.answer([deep_entry(2), deep_entry(2)], vision_token=token)["success"])
        self.assertTrue(self.answer([deep_entry(2, "shown")], vision_token=token)["success"])

    def test_part_of_an_answer_is_stored_and_the_rest_named(self):
        result = self.answer([deep_entry(2, "two")], vision_token=self.ask()["vision_token"])
        self.assertTrue(result["success"], result)
        self.assertEqual(result["shots_not_answered"], [1, 3])

    def test_no_frames_is_not_a_request(self):
        for name in os.listdir(os.path.join(self.clip_dir, "frames")):
            os.remove(os.path.join(self.clip_dir, "frames", name))
        result = self.ask(2)
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "no_frames")


class EntityAnswers(EntitiesBase):
    def setUp(self):
        super().setUp()
        self._seed_two_clusters()

    def label(self, payload, *entries, **params):
        return entities.commit_entities(self.root, entities_payload=list(entries),
                                        vision_token=payload["vision_token"], **params)

    def labels(self):
        return {e["entity_uuid"]: e["label"] for e in entities.list_entities(self.root)["entities"]}

    def test_the_token_is_required_and_belongs_to_one_run(self):
        first, second = entities.detect_entities(self.root), entities.detect_entities(self.root)
        self.assertNotEqual(first["vision_token"], second["vision_token"])
        entry = {"entity_index": 1, "label": "x"}
        self.assertFalse(entities.commit_entities(self.root, entities_payload=[entry])["success"])
        self.assertFalse(self.label(first, entry)["success"])
        self.assertTrue(self.label(second, entry)["success"])

    def test_a_merge_survives_the_next_detection(self):
        self.label(entities.detect_entities(self.root), {"entity_index": 1, "label": "driver"},
                   {"entity_index": 2, "merge_with": 1})
        again = entities.detect_entities(self.root)
        self.assertEqual(again["cluster_count"], 1)
        self.assertEqual(list(self.labels().values()), ["driver"])

    def test_one_more_frame_does_not_make_a_second_entity(self):
        self.label(entities.detect_entities(self.root), {"entity_index": 1, "label": "driver"})
        before = self.labels()
        self._add_visual_vector(self.clip_a, 3, _vec(0, 0.08))
        entities.detect_entities(self.root)
        self.assertEqual(self.labels(), before)

    def test_different_things_stay_apart(self):
        self.label(entities.detect_entities(self.root), {"entity_index": 1, "label": "driver"},
                   {"entity_index": 2, "label": "road"})
        self.assertEqual(entities.detect_entities(self.root)["cluster_count"], 2)
        self.assertEqual(sorted(self.labels().values()), ["driver", "road"])

    def test_an_author_name_does_not_make_the_hosts_answer_a_persons(self):
        self.label(entities.detect_entities(self.root), {"entity_index": 1, "label": "driver"}, author="Sam")
        self.assertEqual({e["source"] for e in entities.list_entities(self.root)["entities"]},
                         {"vision_entity_v1", "clustering"})

    def test_a_persons_label_is_never_replaced_or_merged_away(self):
        payload = entities.detect_entities(self.root)
        self.label(payload, {"entity_index": 1, "label": "Ana"}, {"entity_index": 2, "label": "road"})
        with timeline_brain_db.transaction(self.root) as conn:
            conn.execute("UPDATE entities SET source = 'human' WHERE label = 'Ana'")
        payload = entities.detect_entities(self.root)
        result = self.label(payload, {"entity_index": 1, "label": "a driver"}, {"entity_index": 2, "label": "street"})
        self.assertEqual(result["entities_updated"], 1)
        self.assertIn("a person named", result["skipped"][0]["reason"])
        self.label(payload, {"entity_index": 1, "merge_with": 2})
        self.assertEqual(sorted(self.labels().values()), ["Ana", "street"])

    def test_vectors_of_two_models_are_not_mixed(self):
        with timeline_brain_db.transaction(self.root) as conn:
            conn.execute("INSERT INTO embeddings (entity_type, entity_uuid, embedding_kind, model_name, dimension, "
                         "vector, computed_at) VALUES ('frame', ?, 'visual', 'other', 3, ?, '2027')",
                         (f"{self.clip_a}:1", embeddings.pack_vector([1, 0, 0])))
            conn.execute("INSERT INTO embeddings (entity_type, entity_uuid, embedding_kind, model_name, dimension, "
                         "vector, computed_at) VALUES ('frame', 'gone:1', 'visual', 'fake:clip', 8, ?, '2027')",
                         (embeddings.pack_vector(_vec(0)),))
        result = entities.detect_entities(self.root)
        self.assertEqual(result["frame_count"], 5)

    def test_finding_nothing_withdraws_the_earlier_payload(self):
        payload = entities.detect_entities(self.root)
        self.assertEqual(entities.detect_entities(self.root, min_cluster_size=99)["status"], "no_clusters")
        self.assertFalse(self.label(payload, {"entity_index": 1, "label": "x"})["success"])


class CorrectedTextIsUsed(EntitiesBase):
    def test_search_text_and_results_carry_the_correction(self):
        seen = []

        def embed(texts):
            seen.extend(texts)
            return {"success": True, "model": "one", "vectors": [[1.0, 0.5]] * len(texts)}

        with mock.patch.object(embeddings, "embed_texts", side_effect=embed), \
                mock.patch.object(embeddings, "current_model", return_value="one", create=True):
            embeddings.build_embeddings(self.root)
            corrected = analysis_store.record_human_correction(
                self.root, clip_ref=self.clip_a, entity_type="shot", entity_uuid=2, field_path="description",
                value="Ana opens the gate.", author="sam")
            self.assertTrue(corrected["success"], corrected)
            seen.clear()
            embeddings.build_embeddings(self.root)
            self.assertEqual([text.splitlines()[0] for text in seen], ["Ana opens the gate."])
            found = embeddings.find_similar(self.root, text="gate", entity_types=["shot"], limit=20)
        self.assertIn("Ana opens the gate.", [row["description"] for row in found["results"]])


class RelationshipAnswers(ShotRelationshipsBase):
    def setUp(self):
        super().setUp()
        self._seed_vectors()

    def confirm(self, payload, **params):
        return shot_relationships.commit_shot_relationships(
            self.root, relationships_payload=[{"candidate_index": 1, "verdict": "confirm"}],
            vision_token=payload["vision_token"], **params)

    def rows(self):
        return shot_relationships.list_shot_relationships(self.root)["relationships"]

    def test_the_token_is_required_and_belongs_to_one_run(self):
        first = shot_relationships.detect_shot_relationships(self.root)
        second = shot_relationships.detect_shot_relationships(self.root)
        entry = [{"candidate_index": 1, "verdict": "confirm"}]
        self.assertFalse(
            shot_relationships.commit_shot_relationships(self.root, relationships_payload=entry)["success"])
        self.assertFalse(self.confirm(first)["success"])
        self.assertTrue(self.confirm(second)["success"])

    def test_an_author_name_does_not_make_the_hosts_answer_a_persons(self):
        self.confirm(shot_relationships.detect_shot_relationships(self.root), author="Sam")
        self.assertEqual([(r["source"], r["author"]) for r in self.rows()], [("vision_relationship_v1", "Sam")])

    def test_a_persons_link_stays_the_only_one_for_its_pair(self):
        payload = shot_relationships.detect_shot_relationships(self.root)
        pair = shot_relationships._read_state(self.root)["candidates"][0]
        with timeline_brain_db.transaction(self.root) as conn:
            conn.execute(
                "INSERT INTO shot_relationships (source_shot_uuid, target_shot_uuid, relationship_type, source, "
                "author, timestamp) VALUES (?, ?, 'continues_from', 'human', 'Sam', 't')",
                (pair["target_shot_uuid"], pair["source_shot_uuid"]))
        result = self.confirm(payload)
        self.assertEqual(result["confirmed"], 0)
        self.assertIn("a person already linked", result["skipped"][0]["reason"])
        self.assertEqual([r["source"] for r in self.rows()], ["human"])

    def test_finding_nothing_withdraws_the_earlier_payload(self):
        payload = shot_relationships.detect_shot_relationships(self.root)
        none = shot_relationships.detect_shot_relationships(
            self.root, setup_threshold=2, alt_take_threshold=2, continues_band=(2, 2))
        self.assertEqual(none["status"], "no_candidates")
        self.assertFalse(self.confirm(payload)["success"])


class Vectors(EntitiesBase):
    def images(self, model, value=1.0):
        return lambda paths: {"success": True, "model": model, "vectors": [[value, 0.5]] * len(paths)}

    def build(self, model, kind="visual", value=1.0):
        name = {"visual": "embed_images", "text": "embed_texts"}[kind]
        with mock.patch.object(embeddings, name, side_effect=self.images(model, value)), \
                mock.patch.object(embeddings, "current_model", return_value=model, create=True):
            result = embeddings.build_embeddings(self.root, kinds=[kind])
        self.assertTrue(result["success"], result)
        return result[kind]["embedded"]

    def similar(self, model, kind="visual"):
        with mock.patch.object(embeddings, "current_model", return_value=model, create=True):
            return embeddings.find_similar(self.root, clip_ref=self.clip_a, kind=kind, entity_types=["clip"])

    def add_frames(self):
        for clip in (self.clip_a, self.clip_b):
            self._add_visual_vector(clip, 1, _vec(0))
        with timeline_brain_db.transaction(self.root) as conn:
            conn.execute("DELETE FROM embeddings")

    def test_another_model_builds_its_own_vectors(self):
        self.add_frames()
        for kind in ("text", "visual"):
            with self.subTest(kind):
                count = self.build("one", kind)
                self.assertGreater(count, 0)
                self.assertEqual(self.build("one", kind), 0)
                self.assertEqual(self.build("two", kind), count)
                self.assertEqual(self.build("two", kind), 0)
                for model in ("one", "two"):
                    found = self.similar(model, kind)
                    self.assertEqual(found["model"], model)
                    self.assertEqual([r["entity_uuid"] for r in found["results"]], [self.clip_b])

    def test_a_picture_replaced_under_its_name_is_embedded_again(self):
        self.add_frames()
        self.build("one")
        name = f"{self.clip_a}_1.jpg"
        with open(os.path.join(self.frames_dirs[self.clip_a], name), "wb") as handle:
            handle.write(b"another picture")
        self.assertGreater(self.build("one", value=-1.0), 0)

    def test_vectors_of_removed_things_go_and_never_fill_the_results(self):
        self.add_frames()
        self.build("one")
        with timeline_brain_db.transaction(self.root) as conn:
            for index in range(12):
                conn.execute("INSERT INTO embeddings (entity_type, entity_uuid, embedding_kind, model_name, dimension, "
                             "vector, computed_at) VALUES ('clip', ?, 'visual', 'one', 2, ?, '2026')",
                             (f"gone-{index}", embeddings.pack_vector([1.0, 0.5])))
        self.assertEqual([r["entity_uuid"] for r in self.similar("one")["results"]], [self.clip_b])
        self.build("one")
        left = timeline_brain_db.connect(self.root).execute(
            "SELECT COUNT(*) FROM embeddings WHERE entity_uuid LIKE 'gone%'").fetchone()[0]
        self.assertEqual(left, 0)

    def test_a_vector_that_is_not_a_number_is_not_stored(self):
        self.add_frames()
        self.assertEqual(self.build("one", value=float("nan")), 0)
        self.assertGreater(self.build("one"), 0)

    def test_one_unreadable_picture_does_not_stop_the_rest(self):
        class Opened:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def convert(self, mode):
                return self

        class Features(list):
            def norm(self, **_):
                return 1

            def __truediv__(self, _):
                return self

            def __getitem__(self, _):
                return types.SimpleNamespace(tolist=lambda: [1.0, 2.0])

        def open_image(path):
            if path.endswith("bad.jpg"):
                raise OSError("truncated")
            return Opened()

        image = types.SimpleNamespace(open=open_image, DecompressionBombError=type("Bomb", (Exception,), {}))
        model = types.SimpleNamespace(encode_image=lambda _: Features())
        torch = types.SimpleNamespace(no_grad=Opened)
        paths = [os.path.join(self.root, name) for name in ("good.jpg", "bad.jpg", "also.jpg")]
        for path in paths:
            with open(path, "wb") as handle:
                handle.write(b"x")
        with mock.patch.object(embeddings, "detect_embedding_capabilities",
                               return_value={"visual": {"available": True}, "install_guidance": {}}), \
                mock.patch.object(embeddings, "_clip_model", return_value=(
                    model, lambda picture: types.SimpleNamespace(unsqueeze=lambda _: picture), torch)), \
                mock.patch.dict(sys.modules, {"PIL": types.SimpleNamespace(Image=image), "PIL.Image": image}):
            result = embeddings.embed_images(paths)
        self.assertEqual(result.get("vectors"), [[1.0, 2.0], None, [1.0, 2.0]], result)

    def test_a_named_server_needs_no_local_install(self):
        answer = mock.MagicMock()
        answer.__enter__.return_value.read.return_value = json.dumps(
            {"models": [{"name": embeddings.OLLAMA_TEXT_MODEL}]}).encode("utf-8")
        with mock.patch.object(embeddings.shutil, "which", return_value=None), \
                mock.patch.object(embeddings.urllib.request, "urlopen", return_value=answer) as opened:
            with mock.patch.dict(os.environ, {"DAVINCI_RESOLVE_MCP_OLLAMA_URL": "http://10.0.0.5:11434"}):
                self.assertTrue(embeddings._ollama_state()["model_present"])
            opened.reset_mock()
            with mock.patch.dict(os.environ):
                os.environ.pop("DAVINCI_RESOLVE_MCP_OLLAMA_URL", None)
                self.assertFalse(embeddings._ollama_state()["serving"])
            opened.assert_not_called()


class EveryVisionAnswerNeedsItsToken(unittest.TestCase):
    def test_every_commit_of_a_host_answer_checks_the_token(self):
        from src.utils import media_analysis

        checked = 0
        for module in (media_analysis, deep_vision, entities, shot_relationships):
            for name, function in inspect.getmembers(module, inspect.isfunction):
                if (re.match(r"commit_", name) and function.__module__ == module.__name__
                        and "vision_token" in inspect.signature(function).parameters):
                    checked += 1
                    self.assertIn("token_refusal(", inspect.getsource(function), name)
        self.assertEqual(checked, 4)


if __name__ == "__main__":
    unittest.main()
