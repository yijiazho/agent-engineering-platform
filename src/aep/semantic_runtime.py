"""Opt-in single-host semantic composition; index builds remain explicit."""
from pathlib import Path

from aep.embedding_provider import EmbeddingError
from aep.hybrid_retrieval import HybridRetriever
from aep.repository_knowledge import InMemoryRepositoryKnowledgeProvider
from aep.resource_loader import ResourceRef
from aep.semantic_index import LocalSemanticIndex


class SemanticRuntime:
    def __init__(self, retrievers):
        self._retrievers = retrievers

    def retrieve(self, *, task, **kwargs):
        key = (task["metadata"]["name"], task["metadata"]["version"])
        if key not in self._retrievers:
            raise EmbeddingError("INVALID_CONFIGURATION")
        return self._retrievers[key].retrieve(task=task, **kwargs)


def compose_semantic_context(*, resources, tasks, snapshot, knowledge,
                             runtime_store, state_root, models, source_reader):
    """Return unchanged lexical context unless an exact Task opts in."""
    opted = [task for task in tasks if "hybridRetrieval" in task.data["spec"]]
    if not opted:
        return knowledge, None
    try:
        index = LocalSemanticIndex(Path(state_root) / "semantic" / "repository.sqlite")
    except OSError:
        raise EmbeddingError("INDEX_UNAVAILABLE") from None
    retrievers = {}
    for task in opted:
        references = []
        for raw in task.data["spec"].get("knowledgeBases", ()):
            reference = ResourceRef.from_mapping(raw)
            resource = resources.get(reference)
            if resource and resource.data["spec"].get("indexing", {}).get("semantic"):
                references.append(reference)
        if len(references) != 1:
            raise EmbeddingError("INVALID_CONFIGURATION")
        _, model, _, _, _ = index._resolve(resources, references[0])
        provider, coordinator = models.embedding_runtime(model)
        retrievers[(task.name, task.version)] = HybridRetriever.for_execution(
            runtime_store=runtime_store, index=index, resources=resources,
            knowledge_ref=references[0], provider=provider, coordinator=coordinator,
            source_reader=source_reader)
    return InMemoryRepositoryKnowledgeProvider(snapshot, semantic_index=index), SemanticRuntime(retrievers)
