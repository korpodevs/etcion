# ADR-052: Diagram Model for Views

**Status:** PROPOSED
**Date:** 2026-12-11
**Scope:** How etcion core represents a view's diagram (nodes, nesting, connections, geometry, style, layout hints), how that round-trips through the Open Group Exchange Format, and how views are stored on disk so that large models stay git-friendly. This is the core prerequisite for the `etcion-viz` companion library. Revisits the view handling of [ADR-029](ADR-029-epic017-viewpoint-mechanism.md), [ADR-031](ADR-031-epic019-serialization.md) and [ADR-033](ADR-033-epic028-archi-interop.md).

## Context

etcion wants to support modern, notebook-driven visualization through a companion package, `etcion-viz`. The intended workflow: an analyst opens a model, explores it, builds a view (filter, collapse, arrange), and writes that view back into the main model, where it round-trips with Archi.

Today a view cannot carry a diagram:

- `View` (`metamodel/viewpoints.py`) holds only `governing_viewpoint`, `underlying_model` and a flat `concepts` list. It has no id, no name of its own, no nesting, no geometry and no style.
- `deserialize_model` (`serialization/xml.py`, Phase 6) reads `<node elementRef>` and `<connection relationshipRef>` only to collect concepts. Bounds, nested nodes, bendpoints, styles, labels, containers and `viewRef` drill-downs are discarded. It also builds a synthetic viewpoint from the view name, so the view's real `viewpoint` attribute is lost.
- `_serialize_view` lays nodes on a fixed 5-column grid and mints `uuid4` ids for views, nodes and connections. The same model serializes differently on every run and an Archi diagram does not survive a round trip.
- `model_to_dict(include_views=True)` records only a viewpoint name and concept ids.

The Exchange Format already has what we need. `Diagram` views carry `properties` and a `viewpoint` attribute. Nodes nest (`Container`, `Element`, `Label`), carry bounds (`x`, `y`, `w`, `h`), `style` and `viewRef` drill-downs. Connections carry bendpoints and attachments. `ViewConceptType` allows `anyAttribute namespace="##other"`, so etcion-namespaced attributes on nodes and connections are schema-valid as long as `etcion.xsd` declares them.

### Scale

The target is a medium enterprise: about 2,000 elements, 6,000 relationships and 150 views of about 40 elements each. Measured from `examples/pet_shop-from_archi.xml`, a node or connection costs about 250–300 bytes. Concepts come to about 3 MB; full diagram geometry adds about 4–5 MB. Parse time is not the problem. The problems are git diffs and merge conflicts when every drag rewrites coordinates in one shared file, and stored geometry going stale as the model changes.

## Decision

| # | Decision | Rationale |
|---|----------|-----------|
| 1 | **Views get identity.** `View` gains `id`, `name` and `documentation`, independent of the viewpoint name. The default `id` is a slug of the name. Adding a view whose slug is already taken raises a clear error naming the existing view, so the user can rename it or pass an explicit `id`. | A view needs an address for drill-downs, file names, diffs and stable derived ids. Today the view name is the viewpoint name, so two views under one viewpoint are indistinguishable. Slugs keep file names and diffs readable; failing loudly on collision avoids silent overwrites. |
| 2 | **Add an optional, frozen `Diagram` to `View`.** Node types mirror the Exchange Format: `ElementNode(element_id, children)`, `ContainerNode` (visual group, no concept), `LabelNode` (note). Connection types: `RelationshipConnection(relationship_id, source, target)` and `Line`. Plus `Bounds`, `Bendpoint` and `Style` (fill, line, font, per `StyleType`). | Spec-faithful structure means lossless Archi round-trip. Frozen, in line with [ADR-051](ADR-051-copy-on-write-result-models.md): edits return new diagrams (`with_node`, `with_moved`, …) and share untouched parts. |
| 3 | **Deterministic ids.** Node and connection ids derive from view id + concept id (+ an occurrence index when an element appears twice). No `uuid4` in serialization. | Same model in, same bytes out. A prerequisite for golden-file tests, clean diffs and stable layout hints. |
| 4 | **Three tiers of diagram data, stored with different weight.** *Membership* (which concepts, how nested) and *hints* (pins, relative placement, ordering, hidden, per-node style overrides) are the source of truth. *Geometry* (bounds, bendpoints) is a cache, tagged `geometry_source = computed \| manual \| imported`. | With a deterministic layout engine, computed geometry can be regenerated and need not be stored. Hand-made and imported geometry is preserved. This keeps view files small and diffs meaningful ("pinned Order Service left of Billing", not 40 changed coordinates). |
| 5 | **A small, typed hint vocabulary in core; renderer-specific data in a namespaced bag.** Core defines `Pin(node, x, y)`, `Place(node, relative_to, side)`, `Order(nodes, axis)`, `Hide(node)`, `StyleOverride(node, style)`. Anything else, such as an `etcion-viz` perspective recipe, goes in `Diagram.extensions: Mapping[str, Any]`, keyed by package name. | Core stays renderer-neutral and validates what it understands. The companion can iterate on perspectives without core releases. |
| 6 | **Exchange Format mapping.** Derived connections are not exported (Decision 9). Geometry maps to native nodes, bounds, bendpoints and styles. Membership and nesting map to nested `node` elements. Hints map to `etcion:`-namespaced attributes on nodes (allowed by `anyAttribute ##other`, declared in `etcion.xsd`) and view-level `properties`. `extensions` go into the existing etcion extension block. When geometry is a cache, export computes it through a pluggable `LayoutProvider` (default: the current grid, so core has no new dependency). Import keeps everything and marks Archi geometry `imported`. | Archi ignores what it does not understand and keeps working with the native parts. etcion recovers the rest. Fixes the geometry loss in Phase 6 and the lost `viewpoint` attribute. |
| 7 | **Per-view files on disk.** A new "project folder" layout: `model.json` (or `.xml`) plus `views/<view-id>.json`, each holding membership, hints, derived edges, extensions and, when not computed, geometry. JSON is written with sorted keys and one item per line. YAML is deferred. A single Exchange Format file remains one call away (`write_model`). | Analysts editing different views never touch the same file. Hand edits and code review stay practical. No new dependency. |
| 8 | **Lazy view loading.** Opening a project folder loads view headers (id, name, viewpoint); a view's diagram is parsed on first access. | Opening a 150-view model in a notebook should not parse 150 diagrams. |
| 9 | **Derived relationships are view data, not model data.** A view may hold `DerivedConnection(source, target, rel_type, chain)`, where `chain` is the ordered list of model relationship ids it was derived from. Derived connections live only in the per-view file. They are never added to the model and are omitted from Exchange Format export. On load they are re-checked against the model; a broken chain is reported like an orphaned hint. | Derived relationships are not first-class model concepts in ArchiMate, so the model and the Exchange Format must not carry them. Storing the chain keeps each derived edge explainable and verifiable. |
| 10 | **Diagram validation rules.** Every `ElementNode` references an element in the model; every `RelationshipConnection` references a relationship whose endpoints match the connected nodes (or their nesting ancestors); nesting only for structural relationships, per [ADR-015](ADR-015-nesting-rendering-hint.md); hints reference existing nodes. Orphaned hints are reported as warnings, never silently dropped. | Keeps diagrams truthful as the model evolves and gives the notebook workflow clear feedback after a model change. |

## Alternatives Considered

| Alternative | Rejected Because |
|-------------|-----------------|
| **Keep diagrams only in `etcion-viz`** | Diagrams are part of Exchange Format interop and of "architecture as code". Core would keep losing Archi geometry on every import, and diagrams could not be described or validated without the companion installed. |
| **Always store full geometry, like Archi** | Every layout change rewrites coordinates, which makes diffs noisy and merges painful at enterprise scale. Geometry also goes stale silently as the model changes. |
| **One model file containing all views** | Simple, but concentrates every analyst's edits in one file. The Exchange Format single file stays available as an export. |
| **Sidecar layout file per model, outside the model** | Was the first idea. Splits one logical artifact across two sources of truth with no validation linking them. Per-view files inside the project folder give the same diff benefits with core-level validation. |
| **YAML for view files** | Nicer to hand-edit but adds a runtime dependency. Could come later as an optional extra. |

## Consequences

### Positive

- Archi diagrams round-trip without losing layout or style.
- Serialization becomes deterministic, enabling golden tests for views.
- `etcion-viz` has a stable, validated target for layout, pinning and notebook write-back.
- Diffs of view changes read as decisions, and view edits rarely conflict.
- `viewRef` drill-downs give a native home for navigating from overview to detail views.

### Negative / costs

- `View` changes shape. Code that builds views positionally or relies on view name equals viewpoint name needs updating. `View.add` stays but needs to be reconciled with the frozen diagram.
- XML import and export are rewritten for views, with new round-trip tests against Archi-produced files.
- A second on-disk format (the project folder) to document and maintain.
- A view exported to the Exchange Format loses its derived connections, so a simplified view looks sparser in Archi than in etcion-viz.

### Resolved in review (2026-12-11)

Implementation is tracked in #134 (step 1) and #135 (step 2).

- **Derived relationships:** live only in per-view files, never in the model or the Exchange Format (Decision 9).
- **Hint vocabulary:** the full first set: `Pin`, `Place`, `Order`, `Hide`, `StyleOverride` (Decision 5).
- **Default view id:** slug of the name; a collision raises an error naming the existing view (Decision 1).
- **Project folder format:** JSON first, YAML deferred (Decision 7).
- **Sequencing:** two steps. Step 1: view identity, deterministic ids and lossless geometry import and export (Decisions 1, 2, 3, 6). Step 2: hints, derived connections, per-view project folder and lazy loading (Decisions 4, 5, 7, 8, 9, 10).
- **Perspective recipes:** live only in `etcion-viz`, stored in `Diagram.extensions`; core stays renderer-neutral (Decision 5).
