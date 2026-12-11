# ADR-031: EPIC-019 -- Open Group Exchange Format Serialization

## Status

PROPOSED

## Date

2026-03-25

## Context

EPIC-019 introduces the primary persistence layer: reading and writing ArchiMate models in the Open Group ArchiMate Model Exchange File Format. A secondary JSON serialization path is also in scope. No serialization code exists in the codebase today.

The metamodel is fully built out through EPIC-018. `Concept.id` uses UUID4 strings (ADR-006). `Model` is a plain Python class with `add()`, `__getitem__`, and `validate()` (ADR-010). All concrete element and relationship types are Pydantic `BaseModel` subclasses with `_type_name` properties. `lxml` is not currently a dependency.

Prior decisions accepted without re-litigation:

- `Concept` as root ABC; `Element` and `Relationship` as direct subtypes (ADR-006, ADR-007).
- `Model` as the top-level container (ADR-010).
- Pydantic `BaseModel` as the foundation for all domain types (ADR-006).
- Exports deferred to EPIC-020 (ADR-026 pattern).

Spec reference: [Open Group ArchiMate Model Exchange File Format](https://publications.opengroup.org/standards/archimate), ArchiMate 3.2.

## Decisions

### 1. File Placement

| Artifact | Location |
|---|---|
| Package root | `src/etcion/serialization/__init__.py` |
| XML serializer | `src/etcion/serialization/xml.py` |
| JSON serializer | `src/etcion/serialization/json.py` |
| Type registry | `src/etcion/serialization/registry.py` |

Serialization is an infrastructure concern orthogonal to the metamodel. A dedicated package keeps it isolated from `etcion.metamodel`.

### 2. XML Library: `lxml` as Optional Dependency

| Option | Pros | Cons | Verdict |
|---|---|---|---|
| `xml.etree.ElementTree` (stdlib) | Zero dependencies | No XSD validation, limited XPath, slower on large trees | **Rejected** |
| `lxml` | XSD validation, full XPath, C-speed parsing, namespace-aware | External C dependency | **Accepted** |

`lxml` is added as an optional dependency: `pip install etcion[xml]`. The `etcion.serialization.xml` module raises `ImportError` with a descriptive message (`pip install etcion[xml]`) if `lxml` is not installed. The core library remains dependency-light.

`pyproject.toml` gains:

```toml
[project.optional-dependencies]
xml = ["lxml>=5.0,<6.0"]
```

### 3. External Type Registry (Not Methods on Domain Classes)

| Approach | Description | Verdict |
|---|---|---|
| `to_xml()` / `from_xml()` on each class | Serialization logic lives inside metamodel classes | **Rejected** -- violates single-responsibility; metamodel classes should not know about XML |
| Visitor / strategy pattern | Double-dispatch through accept/visit | **Rejected** -- over-engineered for a mapping that is fundamentally a lookup table |
| External registry | A `TypeRegistry` maps `type[Concept]` to XML tag names and attribute extractors | **Accepted** |

The registry is a module-level dict in `serialization/registry.py` mapping `type[Concept]` to dataclass descriptors containing: XML tag name, attribute extraction callables, and attribute injection callables (for deserialization). Concrete types self-register via a decorator or explicit registration calls during module import. The metamodel classes remain unaware of serialization.

### 4. Identifier Format: Internal UUID, Exchange Format on Serialization

The Exchange Format uses `id-XXXXXXXX-XXXX-...` prefixed identifiers. `Concept.id` currently stores bare UUID4 strings (ADR-006).

Decision: the serializer maintains a bidirectional `dict[str, str]` mapping between internal UUIDs and Exchange Format IDs during serialization/deserialization. On write, IDs lacking the `id-` prefix are wrapped as `id-{uuid}`. On read, the `id-` prefix is stripped if present, or the raw identifier is preserved. This keeps the internal ID format stable while producing spec-compliant output.

### 5. Standalone Functions, Not Model Methods

| Approach | Verdict |
|---|---|
| `Model.to_xml()` / `Model.from_xml()` | **Rejected** -- couples Model to lxml, forces the optional dependency into the core |
| Standalone functions in `etcion.serialization.xml` | **Accepted** |

Public API:

```python
def serialize_model(model: Model) -> etree._ElementTree: ...
def deserialize_model(tree: etree._ElementTree) -> Model: ...
```

`Model` remains a plain container with no serialization knowledge.

### 6. File I/O Convenience Functions

```python
def write_model(model: Model, path: str | Path) -> None: ...
def read_model(path: str | Path) -> Model: ...
```

Both live in `etcion.serialization.xml`. `write_model` emits UTF-8 encoded XML with `<?xml version="1.0"?>` declaration and 2-space indentation. `read_model` delegates to `lxml.etree.parse` then `deserialize_model`.

### 7. Round-Trip Fidelity

| Data category | Guarantee |
|---|---|
| Elements (type, id, name, documentation) | **Full** -- lossless round-trip |
| Relationships (type, source, target, type-specific fields) | **Full** -- `access_mode`, `sign`, `direction`, etc. preserved |
| Profiles and specializations | **Full** -- see Decision 7a below |
| Extended attributes | **Full** -- see Decision 7b below |
| Visual/diagrammatic data (views, coordinates, bendpoints) | **Best-effort** -- stored as opaque `lxml` subtrees, re-emitted verbatim on write |

Unknown XML elements encountered during read are preserved as raw `lxml.etree.Element` nodes attached to the `Model` (via an internal `_opaque_xml: list[etree._Element]` field) and re-emitted during write. This prevents data loss when round-tripping files produced by tools with proprietary extensions.

### 7a. Profile and Specialization Serialization (XML)

Profiles declared via `Model.apply_profile()` are serialized to XML using the ArchiMate Exchange Format's `<propertyDefinitions>` mechanism:

1. **Write path:** `serialize_model()` emits a `<propertyDefinitions>` block at the model level. Each entry in `Profile.attribute_extensions` produces a `<propertyDefinition>` with an identifier, name, and type. The `specialization` field on elements is emitted as an element attribute when present.
2. **Read path:** `deserialize_model()` reads `<propertyDefinitions>`, reconstructs `Profile` objects, and calls `model.apply_profile()` before adding elements. This ensures `model.validate()` passes immediately after deserialization without the consumer needing to manually reapply profiles.

### 7b. Extended Attribute Serialization (XML)

Extended attributes stored in `Element.extended_attributes` are serialized using the Exchange Format's `<properties>` mechanism:

1. **Write path:** `serialize_element()` emits `<properties>` sub-elements for each non-empty `extended_attributes` entry, referencing the corresponding `<propertyDefinition>` by identifier.
2. **Read path:** `_deserialize_element()` reads `<properties>` sub-elements and populates the element's `extended_attributes` dict. Elements with empty `extended_attributes` do not produce `<properties>` nodes.

### 8. XSD Validation: Optional, Explicit

```python
def validate_exchange_format(tree: etree._ElementTree) -> list[str]: ...
```

Validates a serialized tree against the Exchange Format XSD. Returns a list of error strings (empty on success). Not invoked automatically on read or write -- the caller opts in. The XSD is bundled in `src/etcion/serialization/schema/` or loaded from a configurable path.

### 9. JSON Serialization: Pydantic-Native

JSON serialization lives in `etcion.serialization.json` and leverages Pydantic's `model_dump()` / `model_validate()` with a custom encoder that emits `type[Concept]` references as `_type_name` strings. No `lxml` dependency.

```python
def model_to_dict(model: Model) -> dict[str, Any]: ...
def model_from_dict(data: dict[str, Any]) -> Model: ...
```

This is a secondary format for programmatic interchange (APIs, databases), not for ArchiMate tool interop.

#### 9a. Profile Serialization (JSON)

`model_to_dict()` includes a `"profiles"` key in the top-level dict containing a list of profile dicts. Each profile dict contains:

- `"name"`: the profile name string.
- `"specializations"`: a dict keyed by ArchiMate type-name strings (e.g., `"ApplicationComponent"`), with values as lists of specialization name strings.
- `"attribute_extensions"`: a dict keyed by ArchiMate type-name strings, with values as dicts mapping attribute names to Python type name strings (e.g., `"str"`, `"float"`).

`model_from_dict()` reconstructs `Profile` instances from the `"profiles"` key and calls `model.apply_profile()` before adding elements. This ensures `model.validate()` passes immediately after deserialization. `extended_attributes` and `specialization` on individual elements are already included via Pydantic's `model_dump()` and require no special handling.

### 10. Unknown Element Handling on Read

When the XML deserializer encounters an element type not present in the registry, it logs a `warnings.warn()` at `UserWarning` level and skips the element. This enables forward compatibility: files produced by tools implementing newer spec versions can still be partially loaded. The skipped element's raw XML is preserved in `_opaque_xml` (Decision 7) so it survives round-trip.

### 11. Exports Deferred to EPIC-020

Consistent with ADR-026, serialization functions are not added to `etcion.__init__.__all__` in EPIC-019. Users import directly from `etcion.serialization.xml` or `etcion.serialization.json`.

### 12. Dependency Gating Pattern

The `lxml` import is guarded at module level in `etcion.serialization.xml`:

```python
try:
    from lxml import etree
except ImportError as exc:
    raise ImportError(
        "lxml is required for XML serialization. "
        "Install it with: pip install etcion[xml]"
    ) from exc
```

`etcion.serialization.json` has no additional dependencies beyond Pydantic.

## Alternatives Considered

### Methods on Domain Classes

Adding `to_xml()` and `from_xml()` to `Element` and `Relationship`. Rejected because:

1. Introduces an `lxml` dependency into the metamodel package, breaking the optional-dependency boundary.
2. Every new element type must implement serialization methods, scattering XML concerns across dozens of files.
3. Testing metamodel logic requires `lxml` to be installed even when serialization is not needed.

### Model Methods Delegating to Serialization Module

Adding `Model.to_xml()` that internally imports from `etcion.serialization.xml`. Rejected because:

1. The `Model` class gains API surface that only works when an optional dependency is installed, violating least surprise.
2. Type checkers and IDE autocompletion would show `to_xml()` even when `lxml` is absent, leading to confusing runtime errors.
3. Standalone functions make the dependency boundary explicit at the import site.

### XML Round-Trip via Dict Intermediate

Serializing Model to dict (via Pydantic), then dict to XML. Rejected because:

1. Double serialization overhead.
2. Loss of XML-specific concerns (namespaces, attribute ordering, processing instructions) that must be controlled directly.
3. The dict format (Decision 9) serves a different purpose and should not be coupled to XML output.

## Consequences

### Positive

- The metamodel package remains free of serialization dependencies. `lxml` is only required when XML features are used.
- The external registry centralizes the type-to-XML mapping in one place, making it straightforward to add new element types without touching serialization infrastructure.
- Standalone functions make the dependency boundary visible at the import site and are easily composable in pipelines.
- Best-effort visual data preservation prevents data loss when round-tripping through etcion, even for XML structures the library does not interpret.

### Negative

- Users must import from `etcion.serialization.xml` rather than calling `model.to_xml()`. This is less discoverable but consistent with the library's separation of concerns.
- The type registry must be kept in sync with the metamodel class hierarchy. A missing registration is a silent bug until a serialization test catches it.
- Opaque XML preservation (`_opaque_xml`) adds memory overhead proportional to unrecognized content. For models with large view sections, this could be significant.

## Addendum (2026-06-28): NCName-safe identifiers on write (#117)

This addendum amends **Decision 4 (Identifier Format)** and **Decision 8 (XSD Validation)** in response to issue #117. It does not reopen those decisions; it constrains one edge they left open.

### Problem

`Concept.id` accepts any non-empty string (ADR-006: the ArchiMate spec mandates only uniqueness, not a format). On write, `_to_exchange_id()` prepends `id-` and emits the value verbatim into the `identifier` attribute (Decision 4). The Exchange Format XSD types every `identifier`/`source`/`target`/`*Ref` attribute as `xs:ID`/`xs:IDREF`, both derived from XML `NCName` — which forbids `:`, `/`, spaces, and a leading digit, among others.

The result: a user-supplied id such as `api:default/load-template-api` produces XML that fails the bundled XSD. Because validation is opt-in (Decision 8), the library emitted non-conformant XML with no signal. Archi rejected it on import with `cvc-datatype-valid.1.2.1: ... is not a valid value for 'NCName'`.

The in-memory model staying format-agnostic is correct (ADR-006) — a model may only ever be exported to JSON/CSV/graph, where NCName is irrelevant. The constraint is a property of the *Exchange Format serialization target*, so it is enforced at the serialization boundary, not on `Concept.id`.

### Scope of the failure mode

An audit of the serializer found that **every** user-controlled value reaching an `xs:ID`/`xs:IDREF` slot comes from one of four sources. All other user-controlled output (`name`, `documentation`, specialization/property values, model name) lands in `xs:string`, which has no lexical constraint and needs no validation. `xml:lang` is a hard-coded constant. There is therefore no need for a general "validate the whole tree on write" path; the failure surface is closed at these four sources:

| User source | XML slot(s) | XSD type |
|---|---|---|
| `Concept.id` | element/relationship `@identifier`; transitively `node/@elementRef`, `connection/@relationshipRef` | `xs:ID` / `xs:IDREF` |
| `Relationship.source_id` | relationship `@source` | `xs:IDREF` |
| `Relationship.target_id` | relationship `@target` | `xs:IDREF` |
| `extended_attributes` keys | `property/@propertyDefinitionRef` **and** `propertyDefinition/@identifier` | `xs:IDREF` + `xs:ID` |

The `extended_attributes` keys are the non-obvious vector: a single malformed key violates the schema in two places (the `propertyDefinition` that declares it and every `property` that references it).

### Decision

`write_model()` / `serialize_model()` gain an `on_invalid_id` policy parameter governing what happens when any of the four sources produces a value that is not a valid `NCName` (after `id-` prefixing):

- `"raise"` (**default**) — collect **all** offending values in one pass and raise a single typed exception (e.g. `InvalidExchangeIdentifierError`) carrying the full `{value: reason}` mapping. The "everything we emit conforms to the bundled XSD" contract holds unless explicitly waived.
- `"sanitize"` — deterministically rewrite offending values to valid NCNames via the existing bidirectional id-map (Decision 4), collision-safely (a sanitized value that collides with another id must be disambiguated). `source`/`target`/`*Ref` resolve through the same map, so references are fixed consistently for free. The caller's model object is **not** mutated; the rewrite happens only in the emitted tree.
- `"allow"` — emit verbatim (the pre-#117 behavior), for callers whose downstream consumer is lenient.

Rationale for raise-as-default over silent sanitize: the offending ids are frequently meaningful external-system keys, and silently rewriting them breaks traceability and any external references. Failing loud and early is more debuggable than ids that silently changed shape. The check is a cheap regex over a bounded set, so it is on by default; full XSD validation (Decision 8) remains the authoritative, opt-in superset behind it.

This is intentionally not a Pydantic validator on `Concept.id` — that would violate ADR-006 and reject valid models destined for non-XML formats.

## Addendum (2026-12-10): schema-valid placement of etcion extension elements (#122)

This addendum amends **Decision 7 (Round-Trip Fidelity)** and **Decision 8 (XSD Validation)**.

### Problem

Profiles using the dict constraint form (Issue #52) serialize their constraint metadata as `<etcion:profileConstraints>` (namespace `https://etcion.dev/xml/1.0`). It was emitted after `<propertyDefinitions>`, where `ModelType` permits no foreign elements, so every such model failed the bundled XSD (`SCHEMAV_ELEMENT_CONTENT: ... This element is not expected`). It was also **rejected by Archi on import**. Archi validates imports against the plain Open Group XSDs and ignores only one error class (see below), and "not expected" is not in it.

Separately, opaque model children captured on read (`<properties>`, `<metadata>`, foreign-namespace nodes) were re-emitted after `<relationships>`, although `ModelType` requires them before `<elements>`. So round-tripping any file that carried them, e.g. Archi's Dublin Core `<metadata>`, produced invalid XML.

### Options considered

The bundled schema offers two extension points, both `<xs:any namespace="##other" processContents="strict"/>` (`grp.any`):

1. **`ModelType` root, after `<name>`/`<documentation>`**, inherited from `NamedReferenceableType`.
2. **Inside `<metadata>`** (`SchemaInfoGroup`).

A third option, encoding constraints as model-level `<properties>` with JSON values, would validate against the plain Open Group XSDs with no extra schema. It was rejected because the entries would appear as user-visible clutter in tools such as Archi and would collide with the user's own property namespace. Gating the element behind a flag was rejected too, because dict-form constraints would then be silently dropped by default.

### Decision

- `<etcion:profileConstraints>` is emitted in **extension point 1, directly after `<name>`**. It stays a root child, so files written before #122 (element after `<propertyDefinitions>`) are still read with no compatibility code. It also stays out of the Dublin Core metadata that other tools write.
- A strict wildcard requires a declaration for the foreign element. **`schema/etcion.xsd`** declares the etcion namespace. `validate_exchange_format` builds an in-memory wrapper that imports it and includes `archimate3_Diagram.xsd`, so "everything we emit validates against the bundled XSD set" holds again.
- **Archi compatibility.** Archi's `XMLValidator` validates with only the Open Group and Dublin Core XSDs. It deliberately swallows the `"The matching wildcard is strict, but no declaration can be found"` error so that files carrying additional extension content still import. Validated against the plain Open Group set, etcion output produces exactly that one error. A test pins this. Archi does not read the constraints, so they do not survive an Archi re-export. That was already the case.
- **Head ordering.** On write, opaque nodes are partitioned. Foreign-namespace nodes, `<properties>` and `<metadata>` are inserted after `<name>` (after the etcion extension) in `ModelType` order. Everything else, e.g. `<organizations>`, keeps its position after `<relationships>`.

### Consequences

- Dict-constraint models validate and import into Archi.
- Read-then-write of files carrying `<metadata>` / model-level `<properties>` now produces valid XML.
- Third-party validators that use only the Open Group XSDs and treat every error as fatal will reject etcion extension content unless they are given `etcion.xsd`. The spec intends this for strict wildcards ("the schema must be imported").
