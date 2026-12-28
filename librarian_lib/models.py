"""Contract models for the knowledge-owner <-> librarian catalog surface.

All models are pydantic v2. Design rules enforced here:

- ``project`` is mandatory and non-empty on every record (multi-project
  isolation is load-bearing).
- ``schema_version`` is mandatory and ``>= 1``.
- Records are index cards: ``text`` is embeddable summary text and ``ref``
  points back to the owner for the full payload.
"""

from __future__ import annotations

import json
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

#: Relationship vocabulary shipped with the default spec.
DEFAULT_REL_VOCABULARY = [
    "depends_on",
    "fixes",
    "implements",
    "bundles",
    "backed_by",
    "supersedes",
]

#: Core facet keys whose value types are validated when present.
CORE_FACETS = ["status", "target", "priority"]

#: Default mention-extraction patterns (name -> regex). See mentions.py.
DEFAULT_ID_PATTERNS = {
    # fr_developer_6ecd0c01, fr_ff923ebf, bug_..., ms_..., dog_..., art_...
    "ecosystem_id": r"\b(?:fr|bug|ms|dog|art)_(?:[a-z0-9][a-z0-9_-]*_)?[0-9a-f]{8}\b",
    # 16-char hex corpus hashes, e.g. 8d3bcd64f6e12c25
    "corpus_hash": r"\b[0-9a-f]{16}\b",
    # PR #42 / PR#42
    "pr_number": r"\bPR\s?#\d+\b",
    # repo#42 style cross-references (khonliang-bus#22)
    "repo_issue": r"\b[A-Za-z][A-Za-z0-9_.-]*#\d+\b",
}


class TextQuote(BaseModel):
    """The passage text with its surrounding context (W3C TextQuoteSelector)."""

    prefix: str = ""
    exact: str
    suffix: str = ""


class TextPosition(BaseModel):
    """Character offsets into the record's normalized text (W3C TextPositionSelector)."""

    start: int = Field(ge=0)
    end: int = Field(ge=0)

    @model_validator(mode="after")
    def _ordered(self) -> "TextPosition":
        if self.end < self.start:
            raise ValueError("position end must be >= start")
        return self


class PassageRef(BaseModel):
    """Points at one passage inside a record, not the whole record.

    ``passage_id`` is the owner's stable passage id (ollama-khonliang
    ``PassageStore``). ``path``, ``quote`` and ``position`` are optional
    re-finding hints, shaped like W3C Web Annotation selectors, so a
    reference can still be resolved, or exported as a standard annotation,
    after the owner's text shifts.
    """

    record_id: str
    passage_id: str
    path: Optional[str] = None
    quote: Optional[TextQuote] = None
    position: Optional[TextPosition] = None

    @field_validator("record_id", "passage_id")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("record_id and passage_id must be non-empty")
        return v


class Link(BaseModel):
    """Typed relationship from one index record to another record.

    ``rel`` should come from the catalog spec's ``rel_vocabulary``. Links
    with rels outside the active spec's vocabulary are accepted but flagged
    with ``unknown_rel=True`` (set by :func:`validate_links` /
    ``SelfCatalog.upsert``), never rejected — the vocabulary can grow faster
    than owners redeploy.

    ``target_passage`` narrows the link to one passage of the target
    record; its ``record_id`` must equal ``target_id``. Absent = the whole
    record (every link written before contract 0.2).
    """

    rel: str
    target_source: str
    target_id: str
    unknown_rel: bool = False
    target_passage: Optional[PassageRef] = None

    @model_validator(mode="after")
    def _passage_in_target(self) -> "Link":
        if self.target_passage is not None and self.target_passage.record_id != self.target_id:
            raise ValueError("target_passage.record_id must equal target_id")
        return self


class CatalogSpec(BaseModel):
    """Ecosystem-wide catalog contract, served by the librarian.

    Owners fetch this via :class:`librarian_lib.spec_client.SpecClient`;
    when unavailable they bootstrap on :data:`DEFAULT_SPEC`.
    """

    version: int = 0
    core_facets: list[str] = Field(default_factory=lambda: list(CORE_FACETS))
    rel_vocabulary: list[str] = Field(
        default_factory=lambda: list(DEFAULT_REL_VOCABULARY)
    )
    embedding_model: Optional[str] = None
    embedding_dims: Optional[int] = None
    #: name -> regex used by mentions.extract_mentions
    id_patterns: dict[str, str] = Field(
        default_factory=lambda: dict(DEFAULT_ID_PATTERNS)
    )


#: Spec-absent bootstrap spec (version 0, no embedding model configured).
DEFAULT_SPEC = CatalogSpec()


def validate_links(links: list[Link], spec: Optional[CatalogSpec]) -> list[Link]:
    """Return links with ``unknown_rel`` set for rels outside the spec vocabulary.

    With no spec, the default vocabulary is used. Never raises: unknown rels
    are flagged, not rejected.
    """
    vocab = set((spec or DEFAULT_SPEC).rel_vocabulary)
    out = []
    for link in links:
        out.append(link.model_copy(update={"unknown_rel": link.rel not in vocab}))
    return out


class IndexRecord(BaseModel):
    """One index card in an owner's SelfCatalog.

    Not the payload — ``text`` is embeddable summary text and ``ref`` is the
    owner callback pointer (``{"skill": ..., "args": ...}``) the librarian
    uses to fetch the real thing. A card that indexes one passage of a
    larger record carries ``ref["passage"]``, a :class:`PassageRef` stored
    as its JSON dict; read it with :meth:`passage_ref`.
    """

    model_config = ConfigDict(validate_assignment=True)

    project: str
    source: str
    record_id: str
    schema_version: int = Field(ge=1)
    kind: str
    updated_at: float = 0.0
    facets: dict[str, Any] = Field(default_factory=dict)
    text: str = ""
    links: list[Link] = Field(default_factory=list)
    mentions: list[str] = Field(default_factory=list)
    ref: dict[str, Any] = Field(default_factory=dict)
    #: Absolute epoch seconds after which this record should be flagged
    #: (deliberately absolute, not a relative ttl_seconds — the owner
    #: computes the instant at write time, so a later change to some
    #: global default TTL can never reinterpret an already-written row).
    #: None = never flagged. Independent of refresh_operation: a record
    #: may set expires_at with refresh_operation left None (flag-only,
    #: no auto-refresh call) — that combination is valid, not an error.
    expires_at: Optional[float] = None
    #: Bus skill name on the OWNING agent (this catalog's owner_agent)
    #: that the librarian should call to refresh this record once it is
    #: expired. Opaque to this library — never validated against a real
    #: skill registry here; interpretation is entirely the librarian's
    #: and the owner's problem.
    refresh_operation: Optional[str] = None
    #: JSON-serializable args to pass to refresh_operation. Must be a
    #: dict when present, values may nest, same rigor already applied to
    #: facets/ref (JSON-serializability, not flatness).
    refresh_args: Optional[dict[str, Any]] = None

    @field_validator("refresh_args")
    @classmethod
    def _refresh_args_json_serializable(
        cls, v: Optional[dict[str, Any]]
    ) -> Optional[dict[str, Any]]:
        if v is None:
            return v
        try:
            json.dumps(v, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"refresh_args must be a JSON-serializable dict ({exc})"
            ) from exc
        return v

    @field_validator("ref")
    @classmethod
    def _ref_passage_valid(cls, v: dict[str, Any]) -> dict[str, Any]:
        if "passage" not in v:
            return v
        passage = v["passage"]
        if isinstance(passage, PassageRef):
            passage = passage.model_dump(exclude_none=True)
        else:
            passage = PassageRef.model_validate(passage).model_dump(exclude_none=True)
        return {**v, "passage": passage}

    def passage_ref(self) -> Optional[PassageRef]:
        """The :class:`PassageRef` in ``ref["passage"]``, if this card indexes a passage."""
        passage = self.ref.get("passage")
        return PassageRef.model_validate(passage) if passage is not None else None

    @field_validator("project")
    @classmethod
    def _project_non_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError(
                "project is required and must be non-empty — "
                "records are project-scoped (multi-project isolation)"
            )
        return v

    @field_validator("facets")
    @classmethod
    def _core_facet_types(cls, v: dict[str, Any]) -> dict[str, Any]:
        # Core keys are type-validated when present; arbitrary extension
        # keys pass through untouched.
        for key in ("status", "target"):
            if key in v and not isinstance(v[key], str):
                raise ValueError(f"core facet {key!r} must be a string when present")
        if "priority" in v and (
            isinstance(v["priority"], bool)
            or not isinstance(v["priority"], (str, int))
        ):
            # bool is a subclass of int — exclude it explicitly.
            raise ValueError("core facet 'priority' must be a string or int when present")
        return v


class KnowledgeSourceDescriptor(BaseModel):
    """Self-description an owner agent hands the librarian at registration."""

    source_id: str
    kind: str
    owner_agent: str
    projects: list[str] = Field(default_factory=list)
    contract_version: str
    facet_extensions: dict[str, Any] = Field(default_factory=dict)
    record_count: Optional[int] = None
    freshness: Optional[float] = None
