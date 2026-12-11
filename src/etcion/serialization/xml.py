"""XML serialization for the ArchiMate Exchange Format.

Reference: ADR-031.
"""

from __future__ import annotations

import json
import re
import uuid
import warnings
from pathlib import Path
from typing import Any, Literal

try:
    from lxml import etree
except ImportError as exc:
    raise ImportError(
        "lxml is required for XML serialization. Install it with: pip install etcion[xml]"
    ) from exc

from etcion.enums import InfluenceSign, JunctionType
from etcion.exceptions import InvalidExchangeIdentifierError
from etcion.metamodel.concepts import Concept, Element, Relationship
from etcion.metamodel.model import Model
from etcion.metamodel.profiles import Profile
from etcion.metamodel.relationships import Influence, Junction
from etcion.metamodel.viewpoints import View, Viewpoint
from etcion.serialization.registry import (
    ARCHIMATE_NS,
    ARCHIMATE_SCHEMA_LOCATION,
    DEFAULT_LANG,
    NSMAP,
    TYPE_REGISTRY,
    XML_NS,
    XSI_NS,
)

# Reverse registry: xml_tag -> concrete Concept subclass.
# Built once at module load from TYPE_REGISTRY.
_TAG_TO_TYPE: dict[str, type[Concept]] = {desc.xml_tag: cls for cls, desc in TYPE_REGISTRY.items()}

# Python type <-> XSD type mapping for propertyDefinition/@type.
_PY_TO_XSD_TYPE: dict[str, str] = {
    "str": "string",
    "int": "number",
    "float": "number",
    "bool": "boolean",
}
_XSD_TO_PY_TYPE: dict[str, type] = {
    "string": str,
    "number": float,
    "boolean": bool,
}

# Allowed Python type name strings for constraint deserialization.
_ALLOWED_TYPES: dict[str, type] = {"str": str, "int": int, "float": float, "bool": bool}


def _coerce_attr_value(text: str, py_type: type) -> Any:  # noqa: ANN401
    """Coerce a serialized attribute value back to *py_type*.

    Handles the bool special case where ``bool("False") is True``.  All other
    types use the type constructor directly.  The return type is intentionally
    ``Any`` because *py_type* is itself dynamic (str/int/float/bool from the
    propdef map).
    """
    if py_type is bool:
        return text.strip().lower() in {"true", "1", "yes"}
    return py_type(text)


# Well-known propertyDefinition identifier for the specialization field.
_SPECIALIZATION_PROPDEF_ID = "propdef-specialization"

# Custom namespace for etcion-specific extension elements (Issue #52).
# These elements are written outside the XSD-governed portion of the
# Exchange Format and are captured / re-emitted via the _opaque_xml mechanism.
_ETCION_NS = "https://etcion.dev/xml/1.0"
_ETCION_NSMAP: dict[str | None, str] = {**NSMAP, "etcion": _ETCION_NS}

# Opaque ArchiMate-namespace model children that ModelType places before
# <elements>, with their relative order (#122).
_HEAD_OPAQUE_RANK: dict[str, int] = {"properties": 1, "metadata": 2}


def _to_exchange_id(internal_id: str) -> str:
    """Wrap bare UUID as ``id-{uuid}``; pass through if already prefixed."""
    return internal_id if internal_id.startswith("id-") else f"id-{internal_id}"


# Policy governing identifiers that are not valid XML NCNames on write (#117).
OnInvalidId = Literal["raise", "sanitize", "allow"]

# XML NCName character classes (XML 1.0 NameStartChar/NameChar minus ':').
# Covers ASCII plus the common Unicode ranges; the rarely-used astral planes
# (>= U+10000) are omitted for simplicity.
_NCNAME_START = (
    "A-Za-z_"
    "\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u02ff\u0370-\u037d\u037f-\u1fff"
    "\u200c-\u200d\u2070-\u218f\u2c00-\u2fef\u3001-\ud7ff\uf900-\ufdcf\ufdf0-\ufffd"
)
_NCNAME_CHAR = _NCNAME_START + "\\-.0-9\u00b7\u0300-\u036f\u203f-\u2040"
_NCNAME_START_RE = re.compile(f"[{_NCNAME_START}]")
_NCNAME_CHAR_RE = re.compile(f"[{_NCNAME_CHAR}]")
_NCNAME_RE = re.compile(f"^[{_NCNAME_START}][{_NCNAME_CHAR}]*$")


def _ncname_violation(value: str) -> str | None:
    """Return a human-readable reason *value* is not a valid NCName, else ``None``."""
    if value == "":
        return "empty identifier"
    if _NCNAME_RE.match(value):
        return None
    if not _NCNAME_START_RE.match(value[0]):
        return f"must start with a letter or underscore, not {value[0]!r}"
    illegal = sorted({c for c in value if not _NCNAME_CHAR_RE.match(c)})
    if illegal:
        chars = ", ".join(repr(c) for c in illegal)
        return f"contains characters not allowed in an NCName: {chars}"
    return "not a valid NCName"  # pragma: no cover - defensive


def _sanitize_ncname(value: str) -> str:
    """Rewrite *value* into a valid NCName by replacing illegal characters with ``-``."""
    out = "".join(c if _NCNAME_CHAR_RE.match(c) else "-" for c in value)
    if not out or not _NCNAME_START_RE.match(out[0]):
        out = "_" + out
    return out


class _IdMapper:
    """Maps internal/raw identifiers to NCName-safe Exchange Format identifiers.

    A single instance is shared across a whole ``serialize_model`` call so that
    every reference to a given identifier (an element id and the ``source`` /
    ``target`` / ``elementRef`` / ``relationshipRef`` that point at it, or a
    ``propertyDefinition`` id and the ``propertyDefinitionRef`` that cites it)
    resolves to the same output — keeping ID/IDREF pairings intact even when
    sanitization rewrites a value (ADR-031 addendum, #117).

    When ``sanitize`` is false, invalid identifiers pass through verbatim and are
    recorded in :attr:`invalid`; the caller decides whether to raise (``"raise"``)
    or emit them anyway (``"allow"``).
    """

    def __init__(self, *, sanitize: bool) -> None:
        self._sanitize = sanitize
        self._cache: dict[str, str] = {}
        self._used: set[str] = set()
        self.invalid: dict[str, str] = {}

    def concept(self, internal_id: str) -> str:
        """Map a concept's internal id to its (validated) Exchange Format id."""
        return self._map(_to_exchange_id(internal_id))

    def propdef(self, raw_id: str) -> str:
        """Map a ``propdef-*`` identifier (built from a user-supplied attr name)."""
        return self._map(raw_id)

    def _map(self, raw: str) -> str:
        cached = self._cache.get(raw)
        if cached is not None:
            return cached
        reason = _ncname_violation(raw)
        if reason is None:
            # In sanitize mode, dedupe even already-valid ids so a sanitized
            # value can never collide with a verbatim one (xs:ID uniqueness).
            result = self._unique(raw) if self._sanitize else raw
        elif self._sanitize:
            result = self._unique(_sanitize_ncname(raw))
        else:
            self.invalid[raw] = reason
            result = raw
        self._cache[raw] = result
        self._used.add(result)
        return result

    def _unique(self, candidate: str) -> str:
        if candidate not in self._used:
            return candidate
        suffix = 2
        while f"{candidate}-{suffix}" in self._used:
            suffix += 1
        return f"{candidate}-{suffix}"


def _default_mapper(id_mapper: _IdMapper | None) -> _IdMapper:
    """Return *id_mapper* or a permissive standalone mapper (verbatim, never raises)."""
    return id_mapper if id_mapper is not None else _IdMapper(sanitize=False)


def _expanded_attribute_extensions(
    profile: Profile, present_types: set[type[Concept]]
) -> dict[type[Concept], dict[str, Any]]:
    """Fan abstract profile keys out to concrete concept types in the model.

    Profile.get_constraints honors abstract bases via issubclass matching, but
    the XML Exchange Format keys property definitions by concrete type tag.
    Abstract keys (e.g. ``Element``, ``Relationship``, ``Concept``) are absent
    from TYPE_REGISTRY, so this helper expands each abstract entry to one
    entry per concrete type of the right shape present in the model.  Concrete
    keys pass through unchanged.  On (type, attr) collisions the later-declared
    entry wins — matching Profile.get_constraints' merge order.
    """
    expanded: dict[type[Concept], dict[str, Any]] = {}
    for cls, attrs in profile.attribute_extensions.items():
        if cls in TYPE_REGISTRY:
            targets: list[type[Concept]] = [cls]
        else:
            targets = [c for c in present_types if issubclass(c, cls)]
        for tgt in targets:
            expanded.setdefault(tgt, {}).update(attrs)
    return expanded


# Junctions serialize as <element xsi:type="AndJunction"|"OrJunction"> because
# the XSD's RelationshipConnectorType extends ElementType (#118).
_JUNCTION_TYPE_TO_TAG: dict[JunctionType, str] = {
    JunctionType.AND: "AndJunction",
    JunctionType.OR: "OrJunction",
}
_TAG_TO_JUNCTION_TYPE: dict[str, JunctionType] = {v: k for k, v in _JUNCTION_TYPE_TO_TAG.items()}

# InfluenceSign values that round-trip through @modifier (#118).
_MODIFIER_TO_SIGN: dict[str, InfluenceSign] = {s.value: s for s in InfluenceSign}


def serialize_junction(junction: Junction, *, id_mapper: _IdMapper | None = None) -> etree._Element:
    """Serialize a Junction as an ``<element>`` node.

    Per the Exchange Format XSD a junction is an element whose ``xsi:type`` is
    ``AndJunction`` or ``OrJunction`` (RelationshipConnectorType extends
    ElementType).  It carries no name, documentation, or source/target (#118).
    """
    mapper = _default_mapper(id_mapper)
    el = etree.Element(f"{{{ARCHIMATE_NS}}}element", nsmap=NSMAP)
    el.set("identifier", mapper.concept(junction.id))
    el.set(f"{{{XSI_NS}}}type", _JUNCTION_TYPE_TO_TAG[junction.junction_type])
    return el


def serialize_element(elem: Element, *, id_mapper: _IdMapper | None = None) -> etree._Element:
    """Serialize a single Element to an lxml element node.

    *id_mapper* (internal) carries the NCName-safety policy across a full model
    serialization; when omitted, identifiers are emitted verbatim (#117).
    """
    mapper = _default_mapper(id_mapper)
    desc = TYPE_REGISTRY[type(elem)]
    el = etree.Element(f"{{{ARCHIMATE_NS}}}element", nsmap=NSMAP)
    el.set("identifier", mapper.concept(elem.id))
    el.set(f"{{{XSI_NS}}}type", desc.xml_tag)

    name_el = etree.SubElement(el, f"{{{ARCHIMATE_NS}}}name")
    name_el.set(f"{{{XML_NS}}}lang", DEFAULT_LANG)
    name_el.text = elem.name

    if elem.description:
        doc_el = etree.SubElement(el, f"{{{ARCHIMATE_NS}}}documentation")
        doc_el.set(f"{{{XML_NS}}}lang", DEFAULT_LANG)
        doc_el.text = elem.description

    has_props = bool(elem.specialization or elem.extended_attributes)
    if has_props:
        props_container = etree.SubElement(el, f"{{{ARCHIMATE_NS}}}properties")

        if elem.specialization:
            prop_el = etree.SubElement(props_container, f"{{{ARCHIMATE_NS}}}property")
            prop_el.set("propertyDefinitionRef", _SPECIALIZATION_PROPDEF_ID)
            val_el = etree.SubElement(prop_el, f"{{{ARCHIMATE_NS}}}value")
            val_el.set(f"{{{XML_NS}}}lang", DEFAULT_LANG)
            val_el.text = elem.specialization

        if elem.extended_attributes:
            type_name = TYPE_REGISTRY[type(elem)].xml_tag
            for attr_name, value in elem.extended_attributes.items():
                prop_el = etree.SubElement(props_container, f"{{{ARCHIMATE_NS}}}property")
                prop_el.set(
                    "propertyDefinitionRef", mapper.propdef(f"propdef-{type_name}-{attr_name}")
                )
                val_el = etree.SubElement(prop_el, f"{{{ARCHIMATE_NS}}}value")
                val_el.set(f"{{{XML_NS}}}lang", DEFAULT_LANG)
                val_el.text = str(value)

    return el


def serialize_relationship(
    rel: Relationship, *, id_mapper: _IdMapper | None = None
) -> etree._Element:
    """Serialize a single Relationship to an lxml element node.

    Per ADR-050, ``extended_attributes`` declared on a Relationship are
    emitted as a ``<properties>`` block mirroring the Element path.  The
    propdef-id scheme namespaces by the relationship's xml_tag so collisions
    with element propdefs are not possible (relationship and element xml_tag
    spaces are disjoint).

    *id_mapper* (internal) carries the NCName-safety policy across a full model
    serialization; when omitted, identifiers are emitted verbatim (#117).
    """
    mapper = _default_mapper(id_mapper)
    desc = TYPE_REGISTRY[type(rel)]
    el = etree.Element(f"{{{ARCHIMATE_NS}}}relationship", nsmap=NSMAP)
    el.set("identifier", mapper.concept(rel.id))
    el.set("source", mapper.concept(rel.source_id))
    el.set("target", mapper.concept(rel.target_id))
    el.set(f"{{{XSI_NS}}}type", desc.xml_tag)

    if rel.name:
        name_el = etree.SubElement(el, f"{{{ARCHIMATE_NS}}}name")
        name_el.set(f"{{{XML_NS}}}lang", DEFAULT_LANG)
        name_el.text = rel.name

    if rel.extended_attributes:
        props_container = etree.SubElement(el, f"{{{ARCHIMATE_NS}}}properties")
        type_name = desc.xml_tag
        for attr_name, value in rel.extended_attributes.items():
            prop_el = etree.SubElement(props_container, f"{{{ARCHIMATE_NS}}}property")
            prop_el.set("propertyDefinitionRef", mapper.propdef(f"propdef-{type_name}-{attr_name}"))
            val_el = etree.SubElement(prop_el, f"{{{ARCHIMATE_NS}}}value")
            val_el.set(f"{{{XML_NS}}}lang", DEFAULT_LANG)
            val_el.text = str(value)

    for attr_name, extractor in desc.extra_attrs.items():
        val = extractor(rel)
        if val is not None:
            el.set(attr_name, str(val))

    return el


def _serialize_view(
    view: View, parent: etree._Element, *, id_mapper: _IdMapper | None = None
) -> None:
    """Serialize a single View as a ``<view>`` element appended to *parent*.

    Emits ``<node>`` children for every :class:`~etcion.metamodel.concepts.Element`
    in the view and ``<connection>`` children for every
    :class:`~etcion.metamodel.concepts.Relationship`.  Nodes are laid out on an
    auto-grid (5 columns, 200 px horizontal / 100 px vertical spacing).
    Connections whose source or target element is absent from the view are
    silently skipped.
    """
    mapper = _default_mapper(id_mapper)
    view_id = f"id-view-{uuid.uuid4()}"
    view_el = etree.SubElement(parent, f"{{{ARCHIMATE_NS}}}view")
    view_el.set("identifier", view_id)
    view_el.set(f"{{{XSI_NS}}}type", "Diagram")

    name_el = etree.SubElement(view_el, f"{{{ARCHIMATE_NS}}}name")
    name_el.set(f"{{{XML_NS}}}lang", DEFAULT_LANG)
    name_el.text = view.governing_viewpoint.name

    # Separate elements from relationships within the view's concept list.
    view_elements = [c for c in view.concepts if isinstance(c, Element)]
    view_relationships = [c for c in view.concepts if isinstance(c, Relationship)]

    # Map element exchange-id -> node identifier for connection source/target.
    elem_exchange_id_to_node_id: dict[str, str] = {}

    _columns = 5
    _x_spacing = 200
    _y_spacing = 100
    _node_w = 120
    _node_h = 55

    for index, elem in enumerate(view_elements):
        col = index % _columns
        row = index // _columns
        node_id = f"id-node-{uuid.uuid4()}"
        exchange_id = mapper.concept(elem.id)
        elem_exchange_id_to_node_id[exchange_id] = node_id

        node_el = etree.SubElement(view_el, f"{{{ARCHIMATE_NS}}}node")
        node_el.set("identifier", node_id)
        node_el.set("elementRef", exchange_id)
        node_el.set(f"{{{XSI_NS}}}type", "Element")
        node_el.set("x", str(col * _x_spacing))
        node_el.set("y", str(row * _y_spacing))
        node_el.set("w", str(_node_w))
        node_el.set("h", str(_node_h))

    for rel in view_relationships:
        src_exchange_id = mapper.concept(rel.source_id)
        tgt_exchange_id = mapper.concept(rel.target_id)
        src_node_id = elem_exchange_id_to_node_id.get(src_exchange_id)
        tgt_node_id = elem_exchange_id_to_node_id.get(tgt_exchange_id)
        # Skip connections whose endpoints have no node in this view.
        if src_node_id is None or tgt_node_id is None:
            continue

        conn_el = etree.SubElement(view_el, f"{{{ARCHIMATE_NS}}}connection")
        conn_el.set("identifier", f"id-conn-{uuid.uuid4()}")
        conn_el.set("relationshipRef", mapper.concept(rel.id))
        conn_el.set(f"{{{XSI_NS}}}type", "Relationship")
        conn_el.set("source", src_node_id)
        conn_el.set("target", tgt_node_id)


def serialize_model(
    model: Model,
    *,
    model_name: str = "Untitled Model",
    on_invalid_id: OnInvalidId = "raise",
) -> etree._ElementTree:
    """Serialize a Model to a complete Exchange Format ElementTree.

    *on_invalid_id* governs identifiers that are not valid XML ``NCName`` values
    once written (element/relationship ids, relationship ``source``/``target``,
    and ``extended_attributes`` keys — the only user-controlled values that
    reach ``xs:ID``/``xs:IDREF`` slots; see ADR-031 addendum, #117):

    - ``"raise"`` (default): collect every offending identifier and raise
      :class:`~etcion.exceptions.InvalidExchangeIdentifierError`.
    - ``"sanitize"``: rewrite offending identifiers to valid NCNames, keeping
      ID/IDREF pairings consistent. The *model* object is not mutated.
    - ``"allow"``: emit identifiers verbatim (pre-#117 behavior).
    """
    mapper = _IdMapper(sanitize=(on_invalid_id == "sanitize"))
    root = etree.Element(f"{{{ARCHIMATE_NS}}}model", nsmap=NSMAP)
    root.set("identifier", "id-model-root")
    root.set(f"{{{XSI_NS}}}schemaLocation", ARCHIMATE_SCHEMA_LOCATION)

    name_el = etree.SubElement(root, f"{{{ARCHIMATE_NS}}}name")
    name_el.set(f"{{{XML_NS}}}lang", DEFAULT_LANG)
    name_el.text = model_name

    # Junctions are RelationshipConnectors — neither model.elements nor
    # model.relationships include them, so collect them explicitly (#118).
    # Junction is the only concrete RelationshipConnector.
    connectors = [c for c in model.concepts if isinstance(c, Junction)]

    # The XSD makes <elements>/<relationships> optional (minOccurs=0) but
    # non-empty (ElementsType/RelationshipsType require >=1 child), so only emit
    # a container when it has content (#121).
    if model.elements or connectors:
        elements_container = etree.SubElement(root, f"{{{ARCHIMATE_NS}}}elements")
        for elem in model.elements:
            elements_container.append(serialize_element(elem, id_mapper=mapper))
        for junction in connectors:
            elements_container.append(serialize_junction(junction, id_mapper=mapper))

    if model.relationships:
        rels_container = etree.SubElement(root, f"{{{ARCHIMATE_NS}}}relationships")
        for rel in model.relationships:
            rels_container.append(serialize_relationship(rel, id_mapper=mapper))

    # Opaque children captured by deserialize_model.  ModelType orders its
    # children as: name+, documentation*, ##other*, properties?, metadata?,
    # elements?, relationships?, organizations*, propertyDefinitions?, views?.
    # Foreign-namespace nodes, <properties> and <metadata> therefore belong
    # before <elements> and are inserted after <name> once the tree is complete
    # (#122); everything else (e.g. <organizations>) stays here.
    head_opaque: list[tuple[int, etree._Element]] = []
    for node in getattr(model, "_opaque_xml", []):
        qname = etree.QName(node)
        if qname.namespace != ARCHIMATE_NS:
            head_opaque.append((0, node))
        elif qname.localname in _HEAD_OPAQUE_RANK:
            head_opaque.append((_HEAD_OPAQUE_RANK[qname.localname], node))
        else:
            root.append(node)

    # XSD requires <propertyDefinitions> after elements, relationships, and
    # organizations (see ModelType in archimate3_Model.xsd).
    # Collect every propdef identifier actually referenced by elements so that
    # no dangling propertyDefinitionRef values remain.
    has_specializations = any(e.specialization for e in model.elements)

    # Concrete concept types actually present in the model — drives expansion
    # of abstract profile keys (Issue #110).  Includes both elements and
    # relationships since ADR-050 broadened attribute_extensions keys from
    # Element to Concept.
    present_concept_types: set[type[Concept]] = {
        type(c) for c in (*model.elements, *model.relationships)
    }

    # Build set of profile-declared propdef ids and collect all element refs.
    declared_ids: set[str] = set()
    for profile in model.profiles:
        for cls, attrs in _expanded_attribute_extensions(profile, present_concept_types).items():
            type_name = TYPE_REGISTRY[cls].xml_tag
            for attr_name in attrs:
                declared_ids.add(f"propdef-{type_name}-{attr_name}")

    # Discover undeclared extended attributes on elements and relationships.
    # Per ADR-050 the propdef discovery walk includes relationships so that the
    # <propertyDefinitions> block is complete for any concept that carries a
    # property bag; the element/relationship xml_tag spaces are disjoint, so
    # propdef ids cannot collide.
    undeclared: dict[str, str] = {}  # propdef_id -> attr_name
    for concept in (*model.elements, *model.relationships):
        if concept.extended_attributes:
            type_name = TYPE_REGISTRY[type(concept)].xml_tag
            for attr_name in concept.extended_attributes:
                pid = f"propdef-{type_name}-{attr_name}"
                if pid not in declared_ids:
                    undeclared[pid] = attr_name

    if has_specializations or declared_ids or undeclared:
        propdefs = etree.SubElement(root, f"{{{ARCHIMATE_NS}}}propertyDefinitions")

        if has_specializations:
            pd = etree.SubElement(propdefs, f"{{{ARCHIMATE_NS}}}propertyDefinition")
            pd.set("identifier", _SPECIALIZATION_PROPDEF_ID)
            pd.set("type", "string")
            pd_name = etree.SubElement(pd, f"{{{ARCHIMATE_NS}}}name")
            pd_name.set(f"{{{XML_NS}}}lang", DEFAULT_LANG)
            pd_name.text = "specialization"

        for profile in model.profiles:
            for cls, attrs in _expanded_attribute_extensions(
                profile, present_concept_types
            ).items():
                type_name = TYPE_REGISTRY[cls].xml_tag
                for attr_name, raw_value in attrs.items():
                    # Resolve the Python type whether raw_value is a bare type or dict.
                    attr_type: type = (
                        raw_value if isinstance(raw_value, type) else raw_value["type"]
                    )
                    pd = etree.SubElement(propdefs, f"{{{ARCHIMATE_NS}}}propertyDefinition")
                    pd.set("identifier", mapper.propdef(f"propdef-{type_name}-{attr_name}"))
                    pd.set("type", _PY_TO_XSD_TYPE.get(attr_type.__name__, "string"))
                    pd_name = etree.SubElement(pd, f"{{{ARCHIMATE_NS}}}name")
                    pd_name.set(f"{{{XML_NS}}}lang", DEFAULT_LANG)
                    pd_name.text = attr_name

        for pid, attr_name in undeclared.items():
            pd = etree.SubElement(propdefs, f"{{{ARCHIMATE_NS}}}propertyDefinition")
            pd.set("identifier", mapper.propdef(pid))
            pd.set("type", "string")
            pd_name = etree.SubElement(pd, f"{{{ARCHIMATE_NS}}}name")
            pd_name.set(f"{{{XML_NS}}}lang", DEFAULT_LANG)
            pd_name.text = attr_name

    # Emit constraint metadata for profiles that use the dict constraint form
    # (Issue #52).  This element lives in the etcion custom namespace and is
    # parsed explicitly by deserialize_model.  It is placed in ModelType's
    # strict ##other wildcard directly after <name> (#122) -- the only
    # schema-valid extension point at the model root.  etcion.xsd declares it
    # for validate_exchange_format; tools validating with the plain Open Group
    # XSDs (e.g. Archi) see a "strict wildcard, no declaration" error, which
    # Archi deliberately ignores on import.
    # Format:
    #   <etcion:profileConstraints xmlns:etcion="...">
    #     <etcion:profile name="ProfileName">
    #       <etcion:elementType tag="ApplicationService">
    #         <etcion:attr name="risk_score">{"type":"str","allowed":["low","high"]}</etcion:attr>
    #       </etcion:elementType>
    #     </etcion:profile>
    #   </etcion:profileConstraints>
    constraint_profiles = _collect_constraint_profiles(model, present_concept_types)
    pc_root: etree._Element | None = None
    if constraint_profiles:
        pc_root = etree.Element(f"{{{_ETCION_NS}}}profileConstraints")
        for prof_name, type_attrs in constraint_profiles.items():
            p_el = etree.SubElement(pc_root, f"{{{_ETCION_NS}}}profile")
            p_el.set("name", prof_name)
            for xml_tag, attr_map in type_attrs.items():
                et_el = etree.SubElement(p_el, f"{{{_ETCION_NS}}}elementType")
                et_el.set("tag", xml_tag)
                for attr_name, constraint_dict in attr_map.items():
                    a_el = etree.SubElement(et_el, f"{{{_ETCION_NS}}}attr")
                    a_el.set("name", attr_name)
                    a_el.text = json.dumps(constraint_dict, ensure_ascii=False)

    # XSD requires <views> to come after <propertyDefinitions>.
    if model.views:
        views_el = etree.SubElement(root, f"{{{ARCHIMATE_NS}}}views")
        diagrams_el = etree.SubElement(views_el, f"{{{ARCHIMATE_NS}}}diagrams")
        for view in model.views:
            _serialize_view(view, diagrams_el, id_mapper=mapper)

    # Head-of-model content goes directly after <name>, in schema order:
    # etcion extension, other foreign nodes, <properties>, <metadata> (#122).
    head: list[etree._Element] = [] if pc_root is None else [pc_root]
    head.extend(node for _, node in sorted(head_opaque, key=lambda pair: pair[0]))
    insert_at = root.index(name_el) + 1
    for offset, node in enumerate(head):
        root.insert(insert_at + offset, node)

    # Under the default "raise" policy, fail once with every offending id rather
    # than emitting XML that violates the bundled XSD (ADR-031 addendum, #117).
    if on_invalid_id == "raise" and mapper.invalid:
        raise InvalidExchangeIdentifierError(mapper.invalid)

    return etree.ElementTree(root)


def _collect_constraint_profiles(
    model: Model, present_concept_types: set[type[Concept]]
) -> dict[str, dict[str, dict[str, Any]]]:
    """Collect constraint metadata from profiles that use the dict constraint form.

    Returns a nested dict::

        {profile_name: {xml_tag: {attr_name: constraint_dict}}}

    where ``constraint_dict`` is a JSON-serializable representation of the
    constraint with the ``type`` key replaced by the type's ``__name__`` string.

    Only profiles that have at least one dict-form constraint are included.

    Abstract profile keys (e.g. ``Element``) are fanned out to the concrete
    element types present in the model (Issue #110); the emitted metadata
    matches the concrete propdef ids written elsewhere in the serializer.
    """
    result: dict[str, dict[str, dict[str, Any]]] = {}
    for profile in model.profiles:
        type_map: dict[str, dict[str, Any]] = {}
        for cls, attrs in _expanded_attribute_extensions(profile, present_concept_types).items():
            xml_tag = TYPE_REGISTRY[cls].xml_tag
            attr_map: dict[str, Any] = {}
            for attr_name, raw_value in attrs.items():
                if not isinstance(raw_value, type):
                    # Dict constraint form — serialize 'type' as __name__ string.
                    serialized = dict(raw_value)
                    serialized["type"] = raw_value["type"].__name__
                    attr_map[attr_name] = serialized
            if attr_map:
                type_map[xml_tag] = attr_map
        if type_map:
            result[profile.name] = type_map
    return result


def write_model(
    model: Model,
    path: str | Path,
    *,
    model_name: str = "Untitled Model",
    on_invalid_id: OnInvalidId = "raise",
) -> None:
    """Write a Model to an XML file in Exchange Format.

    *on_invalid_id* controls handling of identifiers that are not valid XML
    ``NCName`` values; see :func:`serialize_model` (#117).
    """
    tree = serialize_model(model, model_name=model_name, on_invalid_id=on_invalid_id)
    etree.indent(tree, space="  ")
    tree.write(
        str(path),
        xml_declaration=True,
        encoding="UTF-8",
        pretty_print=True,
    )


# ---------------------------------------------------------------------------
# Deserialization (FEAT-19.5)
# ---------------------------------------------------------------------------


def _from_exchange_id(exchange_id: str) -> str:
    """Strip the ``id-`` prefix if present, returning the bare internal ID."""
    return exchange_id[3:] if exchange_id.startswith("id-") else exchange_id


def _deserialize_element(
    node: etree._Element,
    propdef_map: dict[str, tuple[str, type]] | None = None,
) -> Concept | None:
    """Deserialize a single ``<element>`` node.

    Returns ``None`` and emits a :func:`warnings.warn` when the ArchiMate
    type attribute is not registered in ``_TAG_TO_TYPE``.

    ``<element xsi:type="AndJunction"|"OrJunction">`` nodes are reconstructed as
    :class:`~etcion.metamodel.relationships.Junction` instances (#118); these
    carry no name or properties.

    ``propdef_map`` maps a propertyDefinitionRef identifier to a tuple of
    ``(attr_name, python_type)`` and is used to reconstruct extended
    attributes.  Pass ``None`` (default) for models without profiles.
    """
    type_attr = node.get(f"{{{XSI_NS}}}type")
    if type_attr in _TAG_TO_JUNCTION_TYPE:
        internal_id = _from_exchange_id(node.get("identifier", ""))
        return Junction(id=internal_id, junction_type=_TAG_TO_JUNCTION_TYPE[type_attr])
    if type_attr not in _TAG_TO_TYPE:
        warnings.warn(f"Unknown element type: {type_attr}", stacklevel=2)
        return None
    cls = _TAG_TO_TYPE[type_attr]
    internal_id = _from_exchange_id(node.get("identifier", ""))
    name_node = node.find(f"{{{ARCHIMATE_NS}}}name")
    name: str = name_node.text or "" if name_node is not None else ""
    doc_node = node.find(f"{{{ARCHIMATE_NS}}}documentation")
    desc: str | None = doc_node.text if doc_node is not None else None

    specialization: str | None = None
    extended_attributes: dict[str, Any] = {}
    props_node = node.find(f"{{{ARCHIMATE_NS}}}properties")
    if props_node is not None:
        for prop_node in props_node:
            ref = prop_node.get("propertyDefinitionRef", "")
            val_node = prop_node.find(f"{{{ARCHIMATE_NS}}}value")
            if val_node is None or not val_node.text:
                continue
            if ref == _SPECIALIZATION_PROPDEF_ID:
                specialization = val_node.text
            elif propdef_map and ref in propdef_map:
                attr_name, attr_type = propdef_map[ref]
                extended_attributes[attr_name] = _coerce_attr_value(val_node.text, attr_type)

    kwargs: dict[str, Any] = {}
    if specialization:
        kwargs["specialization"] = specialization
    if extended_attributes:
        kwargs["extended_attributes"] = extended_attributes
    return cls(id=internal_id, name=name, description=desc, **kwargs)  # type: ignore[call-arg]


def _deserialize_relationship(
    node: etree._Element,
    id_map: dict[str, Concept],
    propdef_map: dict[str, tuple[str, type]] | None = None,
) -> Relationship | None:
    """Deserialize a single ``<relationship>`` node.

    Source and target are resolved from ``id_map`` (keyed by exchange-format
    IDs, e.g. ``id-<uuid>``).  Returns ``None`` and emits a warning when the
    type is unknown or a reference cannot be resolved.

    Per ADR-050, ``<properties>`` children declared on a relationship are
    re-hydrated into ``extended_attributes`` via ``propdef_map`` (the same
    mapping used by :func:`_deserialize_element`).  Pass ``None`` for models
    without profile-declared relationship properties.
    """
    type_attr = node.get(f"{{{XSI_NS}}}type")
    if type_attr not in _TAG_TO_TYPE:
        warnings.warn(f"Unknown relationship type: {type_attr}", stacklevel=2)
        return None
    cls = _TAG_TO_TYPE[type_attr]
    internal_id = _from_exchange_id(node.get("identifier", ""))
    source_ref = node.get("source", "")
    target_ref = node.get("target", "")
    source = id_map.get(source_ref)
    target = id_map.get(target_ref)
    if source is None or target is None:
        warnings.warn(f"Unresolved ref in relationship {internal_id}", stacklevel=2)
        return None
    name_node = node.find(f"{{{ARCHIMATE_NS}}}name")
    name: str = name_node.text or "" if name_node is not None else ""

    extended_attributes: dict[str, Any] = {}
    props_node = node.find(f"{{{ARCHIMATE_NS}}}properties")
    if props_node is not None and propdef_map:
        for prop_node in props_node:
            ref = prop_node.get("propertyDefinitionRef", "")
            val_node = prop_node.find(f"{{{ARCHIMATE_NS}}}value")
            if val_node is None or not val_node.text:
                continue
            if ref in propdef_map:
                attr_name, attr_type = propdef_map[ref]
                extended_attributes[attr_name] = _coerce_attr_value(val_node.text, attr_type)

    # Extra attrs (access_mode, direction, etc.) are deferred; Serving has none.
    kwargs: dict[str, Any] = {}
    if extended_attributes:
        kwargs["extended_attributes"] = extended_attributes

    # Influence folds sign/strength into @modifier (#118): a value matching an
    # InfluenceSign restores sign; anything else is free-text strength.
    if cls is Influence:
        modifier = node.get("modifier")
        if modifier is not None:
            sign = _MODIFIER_TO_SIGN.get(modifier)
            if sign is not None:
                kwargs["sign"] = sign
            else:
                kwargs["strength"] = modifier

    return cls(id=internal_id, name=name, source=source, target=target, **kwargs)  # type: ignore[call-arg, return-value]


def deserialize_model(tree: etree._ElementTree) -> Model:
    """Deserialize an Exchange Format :class:`lxml.etree._ElementTree` into a
    :class:`~etcion.metamodel.model.Model`.

    Uses a four-phase approach:

    1. Parse ``<propertyDefinitions>`` to build a ``propdef_map`` and
       ``attr_extensions`` for profile reconstruction.
    2. Parse all ``<element>`` nodes into a list (not yet added to the model),
       collecting specialization names per element type.
    3. Reconstruct a synthetic ``"Imported"`` profile from the gathered data
       and apply it to the model.
    4. Add elements to the model, then parse relationships.
    """
    root = tree.getroot()
    model = Model()

    # Phase 1: parse propertyDefinitions.
    # Per ADR-050 the synthetic "Imported" profile may target any Concept
    # subclass (Element, Relationship, or RelationshipConnector), so the
    # attr_extensions registry is keyed on Concept rather than Element only.
    propdef_map: dict[str, tuple[str, type]] = {}
    attr_extensions: dict[type[Concept], dict[str, type]] = {}
    propdefs_node = root.find(f"{{{ARCHIMATE_NS}}}propertyDefinitions")
    if propdefs_node is not None:
        for pd_node in propdefs_node:
            pd_id = pd_node.get("identifier", "")
            pd_type_str = pd_node.get("type", "string")
            py_type: type = _XSD_TO_PY_TYPE.get(pd_type_str, str)
            pd_name_node = pd_node.find(f"{{{ARCHIMATE_NS}}}name")
            attr_name = pd_name_node.text if pd_name_node is not None and pd_name_node.text else ""
            propdef_map[pd_id] = (attr_name, py_type)
            # Identifier scheme: "propdef-TypeName-attr_name"
            parts = pd_id.split("-", 2)
            if len(parts) == 3 and parts[1] in _TAG_TO_TYPE:
                concept_cls: type[Concept] = _TAG_TO_TYPE[parts[1]]
                if concept_cls not in attr_extensions:
                    attr_extensions[concept_cls] = {}
                attr_extensions[concept_cls][attr_name] = py_type

    # Phase 1b: parse <etcion:profileConstraints> if present (Issue #52).
    # This element carries the full constraint metadata for profiles that use
    # the dict constraint form and was written by serialize_model.
    # Constraint metadata is indexed by (xml_tag, attr_name) to allow overlay
    # onto the attr_extensions built from <propertyDefinitions>.
    imported_constraints: dict[type[Concept], dict[str, Any]] = {}
    pc_node = root.find(f"{{{_ETCION_NS}}}profileConstraints")
    if pc_node is not None:
        for prof_el in pc_node:
            for et_el in prof_el:
                xml_tag = et_el.get("tag", "")
                elem_cls_raw = _TAG_TO_TYPE.get(xml_tag)
                if elem_cls_raw is None:
                    continue
                concept_cls_ct: type[Concept] = elem_cls_raw
                for a_el in et_el:
                    a_name = a_el.get("name", "")
                    raw_text = a_el.text or "{}"
                    try:
                        constraint_dict: dict[str, Any] = json.loads(raw_text)
                        # Resolve type string back to a Python type.
                        constraint_dict["type"] = _ALLOWED_TYPES.get(
                            constraint_dict.get("type", "str"), str
                        )
                        if concept_cls_ct not in imported_constraints:
                            imported_constraints[concept_cls_ct] = {}
                        imported_constraints[concept_cls_ct][a_name] = constraint_dict
                    except (json.JSONDecodeError, KeyError):
                        pass  # gracefully skip malformed constraint entries

    # Merge imported_constraints on top of attr_extensions (constraint dict
    # form takes precedence over bare-type form from propertyDefinitions).
    for cls, attrs in imported_constraints.items():
        if cls not in attr_extensions:
            attr_extensions[cls] = {}
        attr_extensions[cls].update(attrs)

    # Phase 2: parse elements (collect, do not add yet); gather specializations.
    # Junctions deserialize here too (as <element xsi:type="*Junction">) but are
    # RelationshipConnectors with no specialization, so they are skipped below.
    id_map: dict[str, Concept] = {}
    parsed_elements: list[Concept] = []
    specializations: dict[type[Element], list[str]] = {}
    elements_node = root.find(f"{{{ARCHIMATE_NS}}}elements")
    if elements_node is not None:
        for el_node in elements_node:
            concept = _deserialize_element(el_node, propdef_map if propdef_map else None)
            if concept is not None:
                id_map[el_node.get("identifier", "")] = concept
                parsed_elements.append(concept)
                if isinstance(concept, Element) and concept.specialization:
                    cls_type = type(concept)
                    if cls_type not in specializations:
                        specializations[cls_type] = []
                    if concept.specialization not in specializations[cls_type]:
                        specializations[cls_type].append(concept.specialization)

    # Phase 3: reconstruct and apply synthetic profile (if any profile data exists)
    if attr_extensions or specializations:
        profile = Profile(
            name="Imported",
            specializations=specializations,
            attribute_extensions=attr_extensions,
        )
        model.apply_profile(profile)

    # Phase 4: add elements to model
    for elem in parsed_elements:
        model.add(elem)

    # Phase 5: relationships.  Per ADR-050 the propdef_map is also threaded
    # into the relationship deserializer so that <properties> on a
    # <relationship> rehydrate into rel.extended_attributes.
    rels_node = root.find(f"{{{ARCHIMATE_NS}}}relationships")
    if rels_node is not None:
        for rel_node in rels_node:
            rel = _deserialize_relationship(rel_node, id_map, propdef_map if propdef_map else None)
            if rel is not None:
                model.add(rel)
                # Keep id_map up to date so views can reference relationships.
                id_map[rel_node.get("identifier", "")] = rel

    # Phase 6: reconstruct View objects from <views>/<diagrams>/<view> nodes.
    from etcion.enums import ContentCategory, PurposeCategory

    views_node = root.find(f"{{{ARCHIMATE_NS}}}views")
    if views_node is not None:
        diagrams_node = views_node.find(f"{{{ARCHIMATE_NS}}}diagrams")
        if diagrams_node is not None:
            for view_node in diagrams_node.findall(f"{{{ARCHIMATE_NS}}}view"):
                # Resolve element concepts via <node elementRef="..."> entries.
                elem_concepts: list[Concept] = []
                for node_el in view_node.findall(f"{{{ARCHIMATE_NS}}}node"):
                    elem_ref = node_el.get("elementRef", "")
                    elem_concept: Concept | None = id_map.get(elem_ref)
                    if elem_concept is not None:
                        elem_concepts.append(elem_concept)

                # Resolve relationship concepts via <connection relationshipRef="..."> entries.
                rel_concepts: list[Concept] = []
                for conn_el in view_node.findall(f"{{{ARCHIMATE_NS}}}connection"):
                    rel_ref = conn_el.get("relationshipRef", "")
                    rel_concept: Concept | None = id_map.get(rel_ref)
                    if rel_concept is not None:
                        rel_concepts.append(rel_concept)

                resolved_concepts: list[Concept] = elem_concepts + rel_concepts

                # Extract the view name from the <name> child element.
                name_node = view_node.find(f"{{{ARCHIMATE_NS}}}name")
                view_name: str = name_node.text or "" if name_node is not None else "Imported View"

                permitted_types: frozenset[type[Concept]] = frozenset(
                    {type(c) for c in resolved_concepts}
                )

                vp = Viewpoint(
                    name=view_name,
                    purpose=PurposeCategory.DESIGNING,
                    content=ContentCategory.DETAILS,
                    permitted_concept_types=permitted_types,
                )
                view = View(governing_viewpoint=vp, underlying_model=model)
                for c in resolved_concepts:
                    view.add(c)
                model.add_view(view)

    # Capture opaque children for lossless round-trip.
    # <views> and <etcion:profileConstraints> are parsed explicitly above and
    # must not be captured as opaque (to avoid double-emission on round-trip).
    opaque: list[etree._Element] = []
    for child in root:
        child_qname = etree.QName(child.tag)
        tag_local = child_qname.localname
        tag_ns = child_qname.namespace
        # Skip etcion-namespace elements: they are parsed explicitly.
        if tag_ns == _ETCION_NS:
            continue
        _opaque_skip = (
            "elements",
            "relationships",
            "name",
            "documentation",
            "propertyDefinitions",
            "views",
        )
        if tag_local not in _opaque_skip:
            opaque.append(child)
    model._opaque_xml = opaque  # type: ignore[attr-defined]

    return model


def read_model(path: str | Path) -> Model:
    """Parse an Exchange Format XML file from *path* and return a
    :class:`~etcion.metamodel.model.Model`.
    """
    tree = etree.parse(str(path))
    return deserialize_model(tree)


# ---------------------------------------------------------------------------
# Exchange Format XSD validation (FEAT-19.6)
# ---------------------------------------------------------------------------

# Validate against the most-inclusive bundled schema: archimate3_Diagram.xsd
# <xs:include>s archimate3_View.xsd, which <xs:include>s archimate3_Model.xsd,
# which <xs:import>s xml.xsd — so loading Diagram pulls in the whole set and
# also checks the diagram side (view/node/connection, elementRef/relationshipRef
# IDREFs), which the Model schema alone does not cover (#119).
_XSD_PATH = Path(__file__).parent / "schema" / "archimate3_Diagram.xsd"

# Declares the etcion-namespace extension elements (e.g. profileConstraints)
# that sit in ModelType's strict ##other wildcard (#122).
_ETCION_XSD_PATH = Path(__file__).parent / "schema" / "etcion.xsd"


def _load_exchange_schema() -> etree.XMLSchema:
    """Build the validation schema: the Open Group set plus etcion.xsd.

    A strict wildcard needs a declaration for every foreign element, so the
    etcion schema is imported via a small in-memory wrapper that includes the
    Diagram XSD (and, transitively, View and Model).
    """
    wrapper = (
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" '
        f'targetNamespace="{ARCHIMATE_NS}" elementFormDefault="qualified">'
        f'<xs:import namespace="{_ETCION_NS}" schemaLocation="{_ETCION_XSD_PATH.as_uri()}"/>'
        f'<xs:include schemaLocation="{_XSD_PATH.as_uri()}"/>'
        "</xs:schema>"
    )
    parser = etree.XMLParser(no_network=True)
    return etree.XMLSchema(etree.fromstring(wrapper.encode(), parser=parser))


def validate_exchange_format(tree: etree._ElementTree) -> list[str]:
    """Validate a serialized Exchange Format tree against the bundled XSD set.

    Loads the full schema set (Model + View + Diagram) so the diagram side is
    validated as well as the model side (#119), plus ``etcion.xsd`` for the
    etcion extension elements (#122).

    Returns a list of validation error strings (empty list means valid).
    Raises :exc:`FileNotFoundError` if the XSD has not been bundled yet.
    """
    for path in (_XSD_PATH, _ETCION_XSD_PATH):
        if not path.exists():
            raise FileNotFoundError(f"XSD not found at {path}")
    schema = _load_exchange_schema()
    if schema.validate(tree):
        return []
    return [str(e) for e in schema.error_log]
