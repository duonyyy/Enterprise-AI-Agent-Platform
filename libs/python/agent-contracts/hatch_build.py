"""Bundle the canonical schema in both source and wheel distributions."""

from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CanonicalSchemaBuildHook(BuildHookInterface):
    def initialize(self, version: str, build_data: dict[str, object]) -> None:
        project = Path(self.root)
        includes = build_data["force_include"]
        if not isinstance(includes, dict):
            raise TypeError("Hatch force_include must be a mapping")
        for name in (
            "agent-spec",
            "execution-grant",
            "execution-state",
            "run-result",
            "knowledge-api",
            "knowledge-processing",
            "knowledge-indexing",
            "knowledge-compaction-annotations",
            "knowledge-compaction-receipt",
            "knowledge-publication-cloud-event",
            "knowledge-retrieval",
            "model-context-profile",
            "context-build-request",
            "context-build-result",
            "context-build-error",
            "compaction-candidate",
            "compaction-outcome",
            "compaction-request",
            "context-compaction-state",
            "extractive-summary",
        ):
            relative = Path("agent_contracts/schemas") / (name + ".v1.schema.json")
            canonical = (project / "../../../contracts/jsonschema" / relative.name).resolve()
            embedded = project / "src" / relative
            source = canonical if canonical.is_file() else embedded
            if not source.is_file():
                raise FileNotFoundError("A required canonical schema is missing: " + name)
            destination = Path("src") / relative if self.target_name == "sdist" else relative
            includes[str(source)] = destination.as_posix()
        for filename in (
            "execution-state.v2.schema.json",
            "execution-state.v3.schema.json",
            "run-result.v2.schema.json",
            "document-qa.v1.schema.json",
            "tool-spec.v2.schema.json",
            "execution-grant.v2.schema.json",
            "tool-call.v1.schema.json",
            "tool-result.v1.schema.json",
        ):
            relative = Path("agent_contracts/schemas") / filename
            canonical = (project / "../../../contracts/jsonschema" / filename).resolve()
            source = canonical if canonical.is_file() else project / "src" / relative
            if not source.is_file():
                raise FileNotFoundError("Required document QA contract unavailable")
            destination = Path("src") / relative if self.target_name == "sdist" else relative
            includes[str(source)] = destination.as_posix()
