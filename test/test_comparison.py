"""Merged tests: test_feat241_diff_engine, test_feat242_diff_serialization."""

from __future__ import annotations

import json

import pytest

from etcion.comparison import ConceptChange, FieldChange, ModelDiff, diff_models
from etcion.enums import AccessMode
from etcion.metamodel.business import BusinessActor, BusinessObject, BusinessRole
from etcion.metamodel.model import Model
from etcion.metamodel.relationships import Access, Association

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def actor_alice() -> BusinessActor:
    return BusinessActor(id="actor-1", name="Alice")


@pytest.fixture()
def actor_bob() -> BusinessActor:
    return BusinessActor(id="actor-2", name="Bob")


# ---------------------------------------------------------------------------
# Dataclass basics
# ---------------------------------------------------------------------------


class TestDataclassesAreFrozen:
    def test_field_change_frozen(self) -> None:
        fc = FieldChange(field="name", old="a", new="b")
        with pytest.raises(AttributeError):
            fc.field = "x"  # type: ignore[misc]

    def test_concept_change_frozen(self) -> None:
        cc = ConceptChange(concept_id="1", concept_type="BusinessActor", changes={})
        with pytest.raises(AttributeError):
            cc.concept_id = "2"  # type: ignore[misc]

    def test_model_diff_frozen(self) -> None:
        md = ModelDiff(added=(), removed=(), modified=())
        with pytest.raises(AttributeError):
            md.added = ()  # type: ignore[misc]


# ---------------------------------------------------------------------------
# diff_models -- match_by="id" (default)
# ---------------------------------------------------------------------------


class TestDiffById:
    def test_identical_models_empty_diff(self, actor_alice: BusinessActor) -> None:
        m1 = Model(concepts=[actor_alice])
        m2 = Model(concepts=[actor_alice])
        diff = diff_models(m1, m2)
        assert diff.added == ()
        assert diff.removed == ()
        assert diff.modified == ()

    def test_added_element(self, actor_alice: BusinessActor, actor_bob: BusinessActor) -> None:
        m1 = Model(concepts=[actor_alice])
        m2 = Model(concepts=[actor_alice, actor_bob])
        diff = diff_models(m1, m2)
        assert len(diff.added) == 1
        assert diff.added[0].id == "actor-2"
        assert diff.removed == ()
        assert diff.modified == ()

    def test_removed_element(self, actor_alice: BusinessActor, actor_bob: BusinessActor) -> None:
        m1 = Model(concepts=[actor_alice, actor_bob])
        m2 = Model(concepts=[actor_alice])
        diff = diff_models(m1, m2)
        assert diff.added == ()
        assert len(diff.removed) == 1
        assert diff.removed[0].id == "actor-2"

    def test_modified_element_name_change(self) -> None:
        a = BusinessActor(id="a1", name="Alice")
        b = BusinessActor(id="a1", name="Alicia")
        m1 = Model(concepts=[a])
        m2 = Model(concepts=[b])
        diff = diff_models(m1, m2)
        assert diff.added == ()
        assert diff.removed == ()
        assert len(diff.modified) == 1
        change = diff.modified[0]
        assert change.concept_id == "a1"
        assert change.concept_type == "BusinessActor"
        assert "name" in change.changes
        assert change.changes["name"].old == "Alice"
        assert change.changes["name"].new == "Alicia"

    def test_modified_element_description_change(self) -> None:
        a = BusinessActor(id="a1", name="X", description="old")
        b = BusinessActor(id="a1", name="X", description="new")
        m1 = Model(concepts=[a])
        m2 = Model(concepts=[b])
        diff = diff_models(m1, m2)
        assert len(diff.modified) == 1
        assert diff.modified[0].changes["description"].old == "old"
        assert diff.modified[0].changes["description"].new == "new"

    def test_relationship_source_retarget(self) -> None:
        a1 = BusinessActor(id="a1", name="A1")
        a2 = BusinessActor(id="a2", name="A2")
        a3 = BusinessActor(id="a3", name="A3")
        r_before = Association(id="r1", name="link", source=a1, target=a2)
        r_after = Association(id="r1", name="link", source=a1, target=a3)
        m1 = Model(concepts=[a1, a2, a3, r_before])
        m2 = Model(concepts=[a1, a2, a3, r_after])
        diff = diff_models(m1, m2)
        assert len(diff.modified) == 1
        assert "target" in diff.modified[0].changes
        assert diff.modified[0].changes["target"].old == "a2"
        assert diff.modified[0].changes["target"].new == "a3"

    def test_empty_models(self) -> None:
        diff = diff_models(Model(), Model())
        assert diff.added == ()
        assert diff.removed == ()
        assert diff.modified == ()


# ---------------------------------------------------------------------------
# diff_models -- match_by="type_name"
# ---------------------------------------------------------------------------


class TestDiffByTypeName:
    def test_match_by_type_name_same_name(self) -> None:
        a = BusinessActor(id="id-aaa", name="Alice")
        b = BusinessActor(id="id-bbb", name="Alice")
        m1 = Model(concepts=[a])
        m2 = Model(concepts=[b])
        diff = diff_models(m1, m2, match_by="type_name")
        # Same type+name -> matched, not added/removed
        assert diff.added == ()
        assert diff.removed == ()

    def test_match_by_type_name_different_names(self) -> None:
        a = BusinessActor(id="id-aaa", name="Alice")
        b = BusinessActor(id="id-bbb", name="Bob")
        m1 = Model(concepts=[a])
        m2 = Model(concepts=[b])
        diff = diff_models(m1, m2, match_by="type_name")
        assert len(diff.added) == 1
        assert len(diff.removed) == 1

    def test_match_by_type_name_detects_description_change(self) -> None:
        a = BusinessActor(id="x", name="Alice", description="v1")
        b = BusinessActor(id="y", name="Alice", description="v2")
        m1 = Model(concepts=[a])
        m2 = Model(concepts=[b])
        diff = diff_models(m1, m2, match_by="type_name")
        assert len(diff.modified) == 1
        assert "description" in diff.modified[0].changes


# ---------------------------------------------------------------------------
# Mixed elements and relationships
# ---------------------------------------------------------------------------


class TestMixedConcepts:
    def test_added_relationship_detected(self) -> None:
        a1 = BusinessActor(id="a1", name="A1")
        a2 = BusinessActor(id="a2", name="A2")
        r = Association(id="r1", name="link", source=a1, target=a2)
        m1 = Model(concepts=[a1, a2])
        m2 = Model(concepts=[a1, a2, r])
        diff = diff_models(m1, m2)
        assert len(diff.added) == 1
        assert diff.added[0].id == "r1"


# ---------------------------------------------------------------------------
# to_dict()
# ---------------------------------------------------------------------------


class TestToDict:
    def test_empty_diff_to_dict(self) -> None:
        diff = ModelDiff(added=(), removed=(), modified=())
        d = diff.to_dict()
        assert d == {"_schema_version": "1.0", "added": [], "removed": [], "modified": []}

    def test_added_entry_structure(self) -> None:
        actor = BusinessActor(id="a1", name="Alice")
        diff = ModelDiff(added=(actor,), removed=(), modified=())
        d = diff.to_dict()
        assert len(d["added"]) == 1
        entry = d["added"][0]
        assert entry["id"] == "a1"
        assert entry["type"] == "BusinessActor"
        assert entry["name"] == "Alice"

    def test_removed_entry_structure(self) -> None:
        actor = BusinessActor(id="a1", name="Bob")
        diff = ModelDiff(added=(), removed=(actor,), modified=())
        d = diff.to_dict()
        assert len(d["removed"]) == 1
        assert d["removed"][0]["id"] == "a1"
        assert d["removed"][0]["name"] == "Bob"

    def test_modified_entry_structure(self) -> None:
        cc = ConceptChange(
            concept_id="a1",
            concept_type="BusinessActor",
            changes={"name": FieldChange(field="name", old="Alice", new="Alicia")},
        )
        diff = ModelDiff(added=(), removed=(), modified=(cc,))
        d = diff.to_dict()
        assert len(d["modified"]) == 1
        mod = d["modified"][0]
        assert mod["concept_id"] == "a1"
        assert mod["concept_type"] == "BusinessActor"
        assert mod["changes"]["name"] == {"old": "Alice", "new": "Alicia"}

    def test_to_dict_is_json_serializable(self) -> None:
        a = BusinessActor(id="a1", name="Alice")
        b = BusinessActor(id="a1", name="Alicia")
        m1 = Model(concepts=[a])
        m2 = Model(concepts=[b])
        diff = diff_models(m1, m2)
        # Must not raise
        result = json.dumps(diff.to_dict())
        assert isinstance(result, str)

    def test_to_dict_round_trip_keys(self) -> None:
        a1 = BusinessActor(id="a1", name="A")
        a2 = BusinessActor(id="a2", name="B")
        a1_v2 = BusinessActor(id="a1", name="A-renamed")
        a3 = BusinessActor(id="a3", name="C")
        m1 = Model(concepts=[a1, a2])
        m2 = Model(concepts=[a1_v2, a3])
        diff = diff_models(m1, m2)
        d = diff.to_dict()
        assert set(d.keys()) == {"_schema_version", "added", "removed", "modified"}
        assert len(d["added"]) == 1  # a3
        assert len(d["removed"]) == 1  # a2
        assert len(d["modified"]) == 1  # a1 renamed

    def test_to_dict_has_schema_version(self) -> None:
        diff = ModelDiff(added=(), removed=(), modified=())
        d = diff.to_dict()
        assert d["_schema_version"] == "1.0"


class TestFieldChangeToDict:
    """Issue #105: FieldChange.to_dict() returns {"old", "new"}."""

    def test_basic_shape(self) -> None:
        fc = FieldChange(field="name", old="Alice", new="Alicia")
        assert fc.to_dict() == {"old": "Alice", "new": "Alicia"}

    def test_does_not_include_field_key(self) -> None:
        """The field name is the outer dict key on the parent ConceptChange.

        Embedding it inside the value would duplicate the data; this test
        pins that contract.
        """
        fc = FieldChange(field="name", old="A", new="B")
        assert "field" not in fc.to_dict()

    def test_none_values_preserved(self) -> None:
        fc = FieldChange(field="description", old=None, new="some text")
        assert fc.to_dict() == {"old": None, "new": "some text"}

    def test_nested_dict_value_passthrough(self) -> None:
        """to_dict must not sanitize values; that is json.dumps's job."""
        fc = FieldChange(field="extended_attributes", old={"a": 1}, new={"a": 2, "b": 3})
        assert fc.to_dict() == {"old": {"a": 1}, "new": {"a": 2, "b": 3}}

    def test_enum_values_reduced_to_json_primitives(self) -> None:
        """Enum-valued fields (e.g. Access.access_mode) must be json.dumps-clean (Issue #109)."""
        fc = FieldChange(field="access_mode", old=AccessMode.READ, new=AccessMode.WRITE)
        assert fc.to_dict() == {"old": "Read", "new": "Write"}
        json.dumps(fc.to_dict())

    def test_raw_values_untouched(self) -> None:
        """Only the dict form is reduced; old/new keep their original types for apply_diff."""
        fc = FieldChange(field="access_mode", old=AccessMode.READ, new=AccessMode.WRITE)
        fc.to_dict()
        assert fc.new is AccessMode.WRITE

    def test_model_diff_with_enum_change_is_json_serializable(self) -> None:
        a = BusinessActor(id="a", name="A")
        o = BusinessObject(id="o", name="O")
        before = Model(
            concepts=[a, o, Access(id="r", source=a, target=o, access_mode=AccessMode.READ)]
        )
        after = Model(
            concepts=[a, o, Access(id="r", source=a, target=o, access_mode=AccessMode.WRITE)]
        )
        d = diff_models(before, after).to_dict()
        assert d["modified"][0]["changes"]["access_mode"] == {"old": "Read", "new": "Write"}
        json.dumps(d)


class TestConceptChangeToDict:
    """Issue #105: ConceptChange.to_dict() exposes the per-row serialization helper."""

    def test_full_shape(self) -> None:
        cc = ConceptChange(
            concept_id="a1",
            concept_type="BusinessActor",
            changes={
                "name": FieldChange(field="name", old="Alice", new="Alicia"),
                "description": FieldChange(field="description", old=None, new="primary user"),
            },
        )
        assert cc.to_dict() == {
            "concept_id": "a1",
            "concept_type": "BusinessActor",
            "changes": {
                "name": {"old": "Alice", "new": "Alicia"},
                "description": {"old": None, "new": "primary user"},
            },
        }

    def test_empty_changes_dict(self) -> None:
        """Edge case: a ConceptChange with no field-level changes still serializes cleanly."""
        cc = ConceptChange(concept_id="a1", concept_type="BusinessActor", changes={})
        assert cc.to_dict() == {
            "concept_id": "a1",
            "concept_type": "BusinessActor",
            "changes": {},
        }

    def test_to_dict_is_json_serializable(self) -> None:
        cc = ConceptChange(
            concept_id="a1",
            concept_type="BusinessActor",
            changes={"name": FieldChange(field="name", old="A", new="B")},
        )
        # Must not raise.
        result = json.dumps(cc.to_dict())
        assert isinstance(result, str)


class TestModelDiffToDictUnchangedShape:
    """Issue #105: ModelDiff.to_dict() output must be byte-identical after the refactor.

    This is the contract anchor: ModelDiff.to_dict() now delegates to
    ConceptChange.to_dict() (which delegates to FieldChange.to_dict()), but
    the wire shape is unchanged. _schema_version stays at "1.0".
    """

    def test_modeldiff_shape_unchanged_for_modified_entries(self) -> None:
        """The fixed dict literal pins the wire shape across the refactor."""
        cc = ConceptChange(
            concept_id="a1",
            concept_type="BusinessActor",
            changes={"name": FieldChange(field="name", old="Alice", new="Alicia")},
        )
        diff = ModelDiff(added=(), removed=(), modified=(cc,))
        assert diff.to_dict() == {
            "_schema_version": "1.0",
            "added": [],
            "removed": [],
            "modified": [
                {
                    "concept_id": "a1",
                    "concept_type": "BusinessActor",
                    "changes": {"name": {"old": "Alice", "new": "Alicia"}},
                }
            ],
        }

    def test_full_diff_shape_unchanged(self) -> None:
        """Comprehensive shape pin: added + removed + modified all in one dict."""
        added = BusinessActor(id="new1", name="New")
        removed = BusinessActor(id="gone1", name="Gone")
        cc = ConceptChange(
            concept_id="mod1",
            concept_type="BusinessActor",
            changes={"name": FieldChange(field="name", old="Old", new="New name")},
        )
        diff = ModelDiff(added=(added,), removed=(removed,), modified=(cc,))
        assert diff.to_dict() == {
            "_schema_version": "1.0",
            "added": [{"id": "new1", "type": "BusinessActor", "name": "New"}],
            "removed": [{"id": "gone1", "type": "BusinessActor", "name": "Gone"}],
            "modified": [
                {
                    "concept_id": "mod1",
                    "concept_type": "BusinessActor",
                    "changes": {"name": {"old": "Old", "new": "New name"}},
                }
            ],
        }


# ---------------------------------------------------------------------------
# summary()
# ---------------------------------------------------------------------------


class TestSummary:
    def test_empty_summary(self) -> None:
        diff = ModelDiff(added=(), removed=(), modified=())
        assert diff.summary() == "ModelDiff: 0 added, 0 removed, 0 modified"

    def test_summary_with_counts(self) -> None:
        a = BusinessActor(id="a1", name="A")
        b = BusinessActor(id="a2", name="B")
        cc = ConceptChange(concept_id="x", concept_type="T", changes={})
        diff = ModelDiff(added=(a,), removed=(b,), modified=(cc, cc, cc))
        assert diff.summary() == "ModelDiff: 1 added, 1 removed, 3 modified"

    def test_summary_includes_counts_from_real_diff(self) -> None:
        a1 = BusinessActor(id="a1", name="A")
        a2 = BusinessActor(id="a2", name="B")
        m1 = Model(concepts=[a1])
        m2 = Model(concepts=[a2])
        diff = diff_models(m1, m2)
        s = diff.summary()
        assert "1 added" in s
        assert "1 removed" in s
        assert "0 modified" in s


# ---------------------------------------------------------------------------
# __str__
# ---------------------------------------------------------------------------


class TestStr:
    def test_str_delegates_to_summary(self) -> None:
        diff = ModelDiff(added=(), removed=(), modified=())
        assert str(diff) == diff.summary()


# ---------------------------------------------------------------------------
# __bool__
# ---------------------------------------------------------------------------


class TestBool:
    def test_empty_diff_is_falsy(self) -> None:
        diff = ModelDiff(added=(), removed=(), modified=())
        assert not diff
        assert bool(diff) is False

    def test_diff_with_added_is_truthy(self) -> None:
        a = BusinessActor(id="a1", name="A")
        diff = ModelDiff(added=(a,), removed=(), modified=())
        assert diff
        assert bool(diff) is True

    def test_diff_with_removed_is_truthy(self) -> None:
        a = BusinessActor(id="a1", name="A")
        diff = ModelDiff(added=(), removed=(a,), modified=())
        assert diff

    def test_diff_with_modified_is_truthy(self) -> None:
        cc = ConceptChange(concept_id="x", concept_type="T", changes={})
        diff = ModelDiff(added=(), removed=(), modified=(cc,))
        assert diff


# ---------------------------------------------------------------------------
# Exports from etcion.__init__
# ---------------------------------------------------------------------------


class TestExports:
    def test_field_change_importable(self) -> None:
        from etcion import FieldChange as FC

        assert FC is FieldChange

    def test_concept_change_importable(self) -> None:
        from etcion import ConceptChange as CC

        assert CC is ConceptChange

    def test_model_diff_importable(self) -> None:
        from etcion import ModelDiff as MD

        assert MD is ModelDiff

    def test_diff_models_importable(self) -> None:
        from etcion import diff_models as dm

        assert dm is diff_models
