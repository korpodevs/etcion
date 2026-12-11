"""Model comparison and diff utilities (EPIC-024, FEAT-24.1 / FEAT-24.2)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic_core import to_jsonable_python

from etcion.metamodel.concepts import Concept, Relationship
from etcion.metamodel.model import Model

__all__: list[str] = [
    "FieldChange",
    "ConceptChange",
    "ModelDiff",
    "diff_models",
]


@dataclass(frozen=True)
class FieldChange:
    """A single field-level change between two concept snapshots."""

    field: str
    old: Any
    new: Any

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of the value pair.

        The returned shape is ``{"old": ..., "new": ...}`` -- intentionally
        without a ``"field"`` key because :class:`FieldChange` instances are
        the values of a field-keyed mapping in :attr:`ConceptChange.changes`,
        and embedding the field name inside the value would duplicate it.
        Callers reconstructing a flat row can use the outer dict key.

        Values are reduced to JSON primitives (e.g. enum members become their
        string value) so the result is ``json.dumps``-clean.  The raw
        :attr:`old` / :attr:`new` attributes are left untouched.
        """
        return {"old": to_jsonable_python(self.old), "new": to_jsonable_python(self.new)}


@dataclass(frozen=True)
class ConceptChange:
    """A concept present in both models whose fields differ."""

    concept_id: str
    concept_type: str
    changes: dict[str, FieldChange]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this change record.

        Useful when persisting per-conflict rows (e.g. each
        :attr:`~etcion.merge.MergeResult.conflicts` entry into an audit
        table) without going through :meth:`ModelDiff.to_dict`.
        """
        return {
            "concept_id": self.concept_id,
            "concept_type": self.concept_type,
            "changes": {k: fc.to_dict() for k, fc in self.changes.items()},
        }


@dataclass(frozen=True)
class ModelDiff:
    """Immutable result of comparing two models."""

    added: tuple[Concept, ...]
    removed: tuple[Concept, ...]
    modified: tuple[ConceptChange, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""

        def _concept_entry(c: Concept) -> dict[str, Any]:
            return {
                "id": c.id,
                "type": type(c).__name__,
                "name": getattr(c, "name", None),
            }

        return {
            "_schema_version": "1.0",
            "added": [_concept_entry(c) for c in self.added],
            "removed": [_concept_entry(c) for c in self.removed],
            "modified": [cc.to_dict() for cc in self.modified],
        }

    def summary(self) -> str:
        """Return a human-readable one-line summary."""
        return (
            f"ModelDiff: {len(self.added)} added, "
            f"{len(self.removed)} removed, "
            f"{len(self.modified)} modified"
        )

    def __str__(self) -> str:
        return self.summary()

    def __bool__(self) -> bool:
        return bool(self.added or self.removed or self.modified)

    def _repr_html_(self) -> str:
        """Return an inline-styled HTML representation for Jupyter notebooks."""
        if not self.added and not self.removed and not self.modified:
            return (
                "<div style='padding:8px;color:#666;font-family:sans-serif;'>"
                "No changes detected.</div>"
            )
        parts = ["<div style='font-family:sans-serif;font-size:13px;'>"]
        parts.append(
            f"<h4 style='margin:4px 0;'>ModelDiff: {len(self.added)} added, "
            f"{len(self.removed)} removed, {len(self.modified)} modified</h4>"
        )
        if self.added:
            parts.append("<table style='border-collapse:collapse;width:100%;margin:4px 0;'>")
            parts.append(
                "<tr style='background:#d4edda;'>"
                "<th style='text-align:left;padding:4px;'>Added</th>"
                "<th style='padding:4px;'>Type</th>"
                "</tr>"
            )
            for c in self.added:
                parts.append(
                    f"<tr style='background:#d4edda;'>"
                    f"<td style='padding:4px;'>{getattr(c, 'name', c.id)}</td>"
                    f"<td style='padding:4px;'>{type(c).__name__}</td>"
                    f"</tr>"
                )
            parts.append("</table>")
        if self.removed:
            parts.append("<table style='border-collapse:collapse;width:100%;margin:4px 0;'>")
            parts.append(
                "<tr style='background:#f8d7da;'>"
                "<th style='text-align:left;padding:4px;'>Removed</th>"
                "<th style='padding:4px;'>Type</th>"
                "</tr>"
            )
            for c in self.removed:
                parts.append(
                    f"<tr style='background:#f8d7da;'>"
                    f"<td style='padding:4px;'>{getattr(c, 'name', c.id)}</td>"
                    f"<td style='padding:4px;'>{type(c).__name__}</td>"
                    f"</tr>"
                )
            parts.append("</table>")
        if self.modified:
            parts.append("<table style='border-collapse:collapse;width:100%;margin:4px 0;'>")
            parts.append(
                "<tr style='background:#fff3cd;'>"
                "<th style='text-align:left;padding:4px;'>Modified</th>"
                "<th style='padding:4px;'>Fields</th>"
                "</tr>"
            )
            for change in self.modified:
                fields = ", ".join(change.changes.keys())
                parts.append(
                    f"<tr style='background:#fff3cd;'>"
                    f"<td style='padding:4px;'>{change.concept_id[:12]}...</td>"
                    f"<td style='padding:4px;'>{fields}</td>"
                    f"</tr>"
                )
            parts.append("</table>")
        parts.append("</div>")
        return "".join(parts)


def _build_key(concept: Concept, match_by: Literal["id", "type_name"]) -> str | tuple[str, str]:
    """Return the lookup key for a concept."""
    if match_by == "id":
        return concept.id
    # match_by == "type_name"
    name = getattr(concept, "name", "") or ""
    return (type(concept).__name__, name)


def _normalize_dump(concept: Concept) -> dict[str, Any]:
    """Return a model_dump() dict with id removed and source/target normalized."""
    d = concept.model_dump()
    d.pop("id", None)
    if isinstance(concept, Relationship):
        d["source"] = concept.source_id
        d["target"] = concept.target_id
    return d


def _diff_fields(dump_a: dict[str, Any], dump_b: dict[str, Any]) -> dict[str, FieldChange]:
    """Compare two normalized dumps, returning changed fields."""
    changes: dict[str, FieldChange] = {}
    all_keys = dump_a.keys() | dump_b.keys()
    for key in all_keys:
        old = dump_a.get(key)
        new = dump_b.get(key)
        if old != new:
            changes[key] = FieldChange(field=key, old=old, new=new)
    return changes


def diff_models(
    model_a: Model,
    model_b: Model,
    *,
    match_by: Literal["id", "type_name"] = "id",
) -> ModelDiff:
    """Compare two models and return a structured diff.

    :param model_a: Baseline ("before") model.
    :param model_b: Revised ("after") model.
    :param match_by: ``"id"`` matches concepts by id; ``"type_name"`` matches
        by ``(type_name, name)`` tuple.
    :returns: A frozen :class:`ModelDiff`.
    """
    lookup_a = {_build_key(c, match_by): c for c in model_a.concepts}
    lookup_b = {_build_key(c, match_by): c for c in model_b.concepts}

    keys_a = set(lookup_a)
    keys_b = set(lookup_b)

    added = tuple(lookup_b[k] for k in keys_b - keys_a)
    removed = tuple(lookup_a[k] for k in keys_a - keys_b)

    modified: list[ConceptChange] = []
    for key in keys_a & keys_b:
        ca, cb = lookup_a[key], lookup_b[key]
        dump_a = _normalize_dump(ca)
        dump_b = _normalize_dump(cb)
        changes = _diff_fields(dump_a, dump_b)
        if changes:
            modified.append(
                ConceptChange(
                    concept_id=ca.id,
                    concept_type=type(ca).__name__,
                    changes=changes,
                )
            )

    return ModelDiff(added=added, removed=removed, modified=tuple(modified))
