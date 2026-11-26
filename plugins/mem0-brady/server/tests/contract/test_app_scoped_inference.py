"""App isolation through the INSTALLED mem0 ``Memory.add(infer=True)`` pipeline.

Ported verbatim (bar this header and the patch guard) from the regression tests
that accompany the SDK change in ``patches/mem0ai-2.0.14-app-scoped-inference.patch``.
They run against whatever mem0ai the test interpreter has installed — real
temporary Qdrant (embedded) and SQLite, deterministic embedder/LLM — so they
fail on the pristine PyPI 2.0.14 (3 of 4) and pass once ``patches/apply.py``
has run. That makes them the contract for the patch: a mem0ai bump that drops
or breaks it fails here.

Run after installing the server and applying the patch to that interpreter:

    python patches/apply.py && python -m pytest tests/contract/test_app_scoped_inference.py -v
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mem0.configs.base import MemoryConfig
from mem0.memory.main import AsyncMemory, Memory

import mem0.memory.main as _sdk_main



def test_installed_sdk_carries_app_scope_patch():
    # Not a skip: an unpatched SDK is exactly what this module exists to catch.
    # This names the cause up front instead of leaving it to be inferred from a
    # leaked prompt in the tests below.
    assert callable(getattr(_sdk_main, "_inference_scope", None)), (
        "mem0ai is unpatched: run `python patches/apply.py` with this interpreter"
    )


class Embedder:
    def embed(self, text, memory_action=None):
        return [1.0, 0.0, 0.0, 0.0]

    def embed_batch(self, texts, memory_action=None):
        return [self.embed(text, memory_action) for text in texts]


class ExtractionLLM:
    def __init__(self):
        self.prompts = []
        self.fact = ""

    def generate_response(self, messages, **kwargs):
        self.prompts.append(messages[-1]["content"])
        return json.dumps({"memory": [{"text": self.fact}]})


def make_memory(tmp_path, llm, cls=Memory):
    config = MemoryConfig.model_validate({
        "vector_store": {"provider": "qdrant", "config": {
            "collection_name": "test_memories", "path": str(tmp_path / "qdrant"),
            "embedding_model_dims": 4,
        }},
        "history_db_path": str(tmp_path / "history.db"),
    })
    instance = cls(config)
    return instance, llm


def add(memory, app, message, fact):
    instance, llm = memory
    llm.fact = fact
    return instance.add(message, user_id="test-user", agent_id="test-agent", metadata={"app_id": app})["results"]


class AppInferenceScopeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [
            patch("mem0.memory.main.EmbedderFactory.create", return_value=Embedder()),
            patch("mem0.memory.main.capture_event"),
            patch("mem0.memory.main.MEM0_TELEMETRY", False),
            patch("mem0.memory.main.display_first_run_notice"),
            patch("mem0.memory.main.display_first_run_notice_async"),
            patch("mem0.memory.main.extract_entities_batch", side_effect=lambda texts: [[("person", "Canary")] for _ in texts]),
        ]
        self.llm = ExtractionLLM()
        self.patches.append(patch("mem0.memory.main.LlmFactory.create", return_value=self.llm))
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.memory = make_memory(Path(self.tmp.name), self.llm)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.memory[0].vector_store.client.close)

    def test_cross_app_candidates_history_and_duplicate_isolation(self):
        memory = self.memory
        first = add(memory, "alpha", "Alpha private context marker", "Canary likes paper kites")
        assert len(first) == 1
        second = add(memory, "beta", "Beta context marker", "Canary likes paper kites")
        assert len(second) == 1
        beta_prompt = memory[1].prompts[-1]
        assert "Alpha private context marker" not in beta_prompt
        assert "Canary likes paper kites" not in beta_prompt
        duplicate = add(memory, "beta", "Beta repeat marker", "Canary likes paper kites")
        assert duplicate == []
        beta_repeat_prompt = memory[1].prompts[-1]
        assert "Beta context marker" in beta_repeat_prompt
        assert "Canary likes paper kites" in beta_repeat_prompt
        assert "Alpha private context marker" not in beta_repeat_prompt

    def test_entities_do_not_link_across_apps(self):
        memory = self.memory
        first = add(memory, "alpha", "Alpha conversation", "Canary has a red kite")
        second = add(memory, "beta", "Beta conversation", "Canary has a blue kite")
        assert len(first) == len(second) == 1
        records = memory[0].entity_store.list(filters={"user_id": "test-user"}, top_k=100)[0]
        assert len(records) == 2
        by_app = {row.payload["app_id"]: set(row.payload["linked_memory_ids"]) for row in records}
        assert by_app == {"alpha": {first[0]["id"]}, "beta": {second[0]["id"]}}

    def test_unscoped_history_stays_compatible_and_is_excluded_from_scoped(self):
        instance, llm = self.memory
        llm.fact = "Canary owns a legacy kite"
        first = instance.add("Legacy private marker", user_id="test-user", agent_id="test-agent")["results"]
        assert len(first) == 1
        llm.fact = "Canary owns a scoped kite"
        scoped = instance.add("App private marker", user_id="test-user", agent_id="test-agent", metadata={"app_id": "alpha"})["results"]
        assert len(scoped) == 1
        assert "Legacy private marker" not in llm.prompts[-1]
        assert "Canary owns a legacy kite" not in llm.prompts[-1]
        llm.fact = "Canary owns a second legacy kite"
        instance.add("Legacy second marker", user_id="test-user", agent_id="test-agent")
        assert "Legacy private marker" in llm.prompts[-1]


class AsyncAppInferenceScopeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        llm = ExtractionLLM()
        patches = [
            patch("mem0.memory.main.EmbedderFactory.create", return_value=Embedder()),
            patch("mem0.memory.main.LlmFactory.create", return_value=llm),
            patch("mem0.memory.main.capture_event"),
            patch("mem0.memory.main.MEM0_TELEMETRY", False),
            patch("mem0.memory.main.display_first_run_notice"),
            patch("mem0.memory.main.display_first_run_notice_async"),
            patch("mem0.memory.main.extract_entities_batch", side_effect=lambda texts: [[("person", "Canary")] for _ in texts]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.memory, self.llm = make_memory(Path(self.tmp.name), llm, AsyncMemory)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.memory.vector_store.client.close)

    async def test_async_add_isolates_history_candidates_dedup_and_entities(self):
        async def write(app, message, fact):
            self.llm.fact = fact
            result = await self.memory.add(message, user_id="test-user", agent_id="test-agent", metadata={"app_id": app})
            return result["results"]

        first = await write("alpha", "Alpha private context marker", "Canary likes paper kites")
        second = await write("beta", "Beta context marker", "Canary likes paper kites")
        assert len(first) == len(second) == 1
        assert "Alpha private context marker" not in self.llm.prompts[-1]
        assert "Canary likes paper kites" not in self.llm.prompts[-1]
        assert await write("beta", "Beta repeat marker", "Canary likes paper kites") == []
        assert "Beta context marker" in self.llm.prompts[-1]
        records = self.memory.entity_store.list(filters={"user_id": "test-user"}, top_k=100)[0]
        by_app = {row.payload["app_id"]: set(row.payload["linked_memory_ids"]) for row in records}
        assert by_app == {"alpha": {first[0]["id"]}, "beta": {second[0]["id"]}}
