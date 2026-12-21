"""Shared, transport-agnostic type model derived from a LinkML schema.

Single source of truth for "how a LinkML schema maps to a typed surface",
consumed by every transport so they cannot drift:

- the typed SDK (Pydantic accessors) — :mod:`mosaic.core.typed_client`
- the GraphQL transport (Strawberry types) — ``mosaic.graphql`` (issue #45)
- the OpenAPI/JSON-Schema transport — REST (issue #46)

This module answers the questions all three previously answered separately:
which classes are exposed, how each slot's range classifies (scalar / enum /
class-reference), the relationship targets, enum values, and which fields are
system vs. computed-temporal. Each transport renders this model into its own
type system; the classification lives here once.

No transport types and no business logic live here — only a normalized view
over a :class:`~mosaic.linkml_bridge.SchemaRegistry`.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field as dc_field
from typing import Any, Optional

from mosaic.linkml_bridge import (
    MOSAIC_EXTERNAL_XREF,
    VALUE_TYPE_CLASSES,
    SchemaRegistry,
    annotation_value,
    class_accessor_name,
)

#: mosaic_core framework classes that transports never expose as domain
#: entities. ``Entity`` is abstract; the rest are system concerns. This is
#: the single definition — transports import it rather than re-listing it.
INFRASTRUCTURE_CLASSES: frozenset[str] = frozenset(
    {
        "Entity",
        "ProvenanceRecord",
        "Process",
        "Validator",
        "ReferenceLoader",
    }
)

#: ``from_schema`` of the framework classes named in INFRASTRUCTURE_CLASSES.
MOSAIC_CORE_SCHEMA_URI = "https://w3id.org/datahelix/mosaic/mosaic_core"


def is_infrastructure_class(registry: SchemaRegistry, name: str) -> bool:
    """True if ``name`` is one of ``mosaic_core``'s framework classes.

    Matches by identity (the class's defining schema), not bare name, so a
    domain schema that defines its own ``Process`` keeps it as an ordinary
    entity class.
    """
    if name not in INFRASTRUCTURE_CLASSES:
        return False
    cls = registry.get_class(name)
    return cls is not None and str(cls.from_schema) == MOSAIC_CORE_SCHEMA_URI


# VALUE_TYPE_CLASSES (imported above) is the framework-baseline value-type
# set, re-exported here for backward compatibility. As of issue #90 the
# authoritative, per-schema set is computed from the schema via
# ``SchemaRegistry.value_type_classes()`` (identifier-less, non-tree-root
# classes — stored inline on the slot that ranges them, no id/lifecycle).
# Slots ranged against a value type classify as ``SlotKind.STRUCTURED`` and
# are not exposed as entity types. Detection logic lives in
# ``mosaic.linkml_bridge``.

#: System fields stored on the entity table (present as induced slots).
SYSTEM_FIELDS: frozenset[str] = frozenset({"id", "is_available"})

#: Read-time fields computed from the provenance log (sec9 §9.7) — not stored
#: slots. Transports expose them read-only; they are not part of an entity's
#: ``fields`` (which derive from induced slots).
TEMPORAL_FIELDS: tuple[str, ...] = (
    "created_at",
    "updated_at",
    "schema_version",
    "created_by",
    "updated_by",
)


class SlotKind(enum.Enum):
    """How a slot's range classifies for type rendering."""

    SCALAR = "scalar"  # string/integer/float/boolean/date/datetime/...
    ENUM = "enum"  # range is a LinkML enum
    REFERENCE = "reference"  # range is another (non-infrastructure) class
    STRUCTURED = "structured"  # range is an inline value type (issue #48)


class FieldRole(enum.Enum):
    """Where a field comes from / how transports should treat it."""

    USER = "user"  # domain slot, writable
    SYSTEM = "system"  # id / is_available — stored, read-only


@dataclass(frozen=True)
class SlotExample:
    """One LinkML ``examples`` entry on a slot, as the schema author wrote it."""

    value: str
    description: Optional[str] = None


@dataclass(frozen=True)
class SlotModel:
    """Normalized view of one induced slot on an entity class."""

    name: str
    kind: SlotKind
    range: str  # raw LinkML range string
    role: FieldRole = FieldRole.USER
    required: bool = False
    multivalued: bool = False
    identifier: bool = False
    has_default: bool = False  # LinkML ``ifabsent`` present
    description: Optional[str] = None
    target_class: Optional[str] = None  # set when kind is REFERENCE/STRUCTURED
    enum_name: Optional[str] = None  # set when kind is ENUM
    enum_values: tuple[str, ...] = ()
    #: ``(value, description)`` for each permissible value the schema
    #: describes, in ``enum_values`` order (#304). Undescribed values are
    #: left out, so this is empty for an enum with no descriptions.
    enum_value_descriptions: tuple[tuple[str, str], ...] = ()
    #: The slot's LinkML ``examples`` that carry a ``value`` (#304). Schema
    #: content the author wrote; never read from stored data.
    examples: tuple[SlotExample, ...] = ()
    #: ``mosaic_external_xref`` annotation present (issue #48): the slot's
    #: ``(system, value)`` pairs are reverse-lookup keys with global
    #: uniqueness among available entities. Only meaningful on
    #: STRUCTURED slots ranged against ``ExternalReference``.
    is_external_xref: bool = False
    #: LinkML ``inverse`` on a multivalued reference (ADR-0011): this slot is
    #: a *virtual* reverse edge over ``<target_class>.<inverse_of>``'s stored
    #: FK column — no storage of its own, ignored on write, hydrated /
    #: filtered / counted through the forward slot. ``None`` for every
    #: ordinary (stored) slot.
    inverse_of: Optional[str] = None


@dataclass(frozen=True)
class EntityTypeModel:
    """Normalized view of one concrete, exposed entity class."""

    class_name: str
    accessor_name: str  # canonical plural accessor (shared naming)
    description: Optional[str] = None
    fields: tuple[SlotModel, ...] = dc_field(default_factory=tuple)

    @property
    def user_fields(self) -> tuple[SlotModel, ...]:
        return tuple(f for f in self.fields if f.role is FieldRole.USER)

    @property
    def system_fields(self) -> tuple[SlotModel, ...]:
        return tuple(f for f in self.fields if f.role is FieldRole.SYSTEM)

    @property
    def relationships(self) -> tuple[SlotModel, ...]:
        return tuple(f for f in self.fields if f.kind is SlotKind.REFERENCE)


def exposed_class_names(registry: SchemaRegistry) -> list[str]:
    """Return the concrete, non-infrastructure entity classes, sorted.

    Replaces the duplicated "skip infrastructure + skip abstract" selection
    that lived in both the typed client and the GraphQL builder.
    """
    sv = registry.schema_view
    value_types = registry.value_type_classes()
    names: list[str] = []
    for name in registry.class_names():
        if is_infrastructure_class(registry, name) or name in value_types:
            continue
        cls = sv.get_class(name)
        if cls is None or cls.abstract:
            continue
        names.append(name)
    return sorted(names)


def _slot_examples(slot: Any) -> tuple[SlotExample, ...]:
    """The slot's LinkML ``examples`` that give a ``value``.

    An example that gives only an ``object`` has no scalar value to show and
    is skipped.
    """
    out: list[SlotExample] = []
    for example in getattr(slot, "examples", None) or ():
        value = getattr(example, "value", None)
        if value is None:
            continue
        out.append(
            SlotExample(
                value=str(value),
                description=getattr(example, "description", None) or None,
            )
        )
    return tuple(out)


def _classify_slot(slot: Any, registry: SchemaRegistry, enums: dict[str, Any]) -> SlotModel:
    rng = slot.range or "string"
    name = slot.name
    role = FieldRole.SYSTEM if name in SYSTEM_FIELDS else FieldRole.USER

    kind = SlotKind.SCALAR
    target_class: Optional[str] = None
    enum_name: Optional[str] = None
    enum_values: tuple[str, ...] = ()
    enum_value_descriptions: tuple[tuple[str, str], ...] = ()

    if rng in enums:
        kind = SlotKind.ENUM
        enum_name = rng
        permissible = enums[rng].permissible_values
        enum_values = tuple(permissible.keys())
        enum_value_descriptions = tuple(
            (str(value), str(pv.description))
            for value, pv in permissible.items()
            if getattr(pv, "description", None)
        )
    elif rng in registry.value_type_classes():
        # Inline structured value (issue #48 / #90): the stored value is the
        # object itself (JSON), not a UUID reference to another entity.
        kind = SlotKind.STRUCTURED
        target_class = rng
    elif registry.has_class(rng) and not is_infrastructure_class(registry, rng):
        kind = SlotKind.REFERENCE
        target_class = rng

    return SlotModel(
        name=name,
        kind=kind,
        range=rng,
        role=role,
        required=bool(slot.required),
        multivalued=bool(slot.multivalued),
        identifier=bool(slot.identifier),
        has_default=getattr(slot, "ifabsent", None) is not None,
        description=slot.description,
        target_class=target_class,
        enum_name=enum_name,
        enum_values=enum_values,
        enum_value_descriptions=enum_value_descriptions,
        examples=_slot_examples(slot),
        is_external_xref=bool(annotation_value(slot, MOSAIC_EXTERNAL_XREF)),
        # Only the virtual side of an ``inverse`` pair is a derived reverse
        # (ADR-0011); which side that is follows ADR-0013's pair rule, not
        # "multivalued + inverse" — a multivalued *forward* slot such as
        # ``Assay.inputs: {inverse: assays}`` is stored. A reverse the
        # registry synthesized from a forward declaration (ADR-0012) is
        # already a multivalued slot by the time it reaches here.
        inverse_of=(
            str(slot.inverse)
            if kind is SlotKind.REFERENCE and registry.is_virtual_inverse(slot)
            else None
        ),
    )


def build_type_model(registry: SchemaRegistry) -> dict[str, EntityTypeModel]:
    """Build the normalized type model for every exposed entity class.

    Returns a mapping ``class_name -> EntityTypeModel``. Reference slots
    pointing at non-exposed classes keep their ``target_class`` so callers can
    decide how to render a dangling reference.
    """
    sv = registry.schema_view
    enums = sv.all_enums()
    model: dict[str, EntityTypeModel] = {}

    for name in exposed_class_names(registry):
        cls = sv.get_class(name)
        fields = tuple(
            _classify_slot(slot, registry, enums)
            for slot in registry.induced_slots(name)
        )
        model[name] = EntityTypeModel(
            class_name=name,
            accessor_name=class_accessor_name(name, cls),
            description=getattr(cls, "description", None),
            fields=fields,
        )
    return model


@dataclass(frozen=True)
class FamilyTypeModel(EntityTypeModel):
    """An abstract class with exposed concrete descendants — a *family*
    (ADR-0014 Decisions 2-5, #228). It has no rows of its own: its
    collection is its ``kinds``' rows, each keeping its own class.

    ``fields`` are the slots every kind stores alike (same name, kind,
    range, cardinality and target), so one GraphQL interface can carry
    them; a slot narrowed differently per kind (``format`` on brain bank's
    solid vs. liquid samples) is a kind-only field.
    """

    #: Exposed concrete descendants (``concrete_closure``), sorted as the
    #: registry returns them.
    kinds: tuple[str, ...] = ()
    #: Nearest ancestor that is itself a family, if any.
    parent: Optional[str] = None
    #: ``mosaic_anchor`` (Decision 5): the family has its own collection
    #: (accessor, page, filter input, search, QuerySpec anchor).
    anchor: bool = True
    #: ``mosaic_manifest`` (Decision 5): the family is listed in the
    #: planner-facing capability manifest.
    manifest: bool = True
    #: Fields only some kinds store (alike across those kinds), filterable
    #: and orderable on the family under ADR-0014's read-as-NULL rule
    #: (2026-11-17 amendment): a kind without the field reads it as NULL.
    #: Not on the GraphQL interface; select them with ``... on <Kind>``.
    kind_fields: tuple[SlotModel, ...] = ()
    #: ``(field name, kinds that have it)`` for each of ``kind_fields``.
    kind_field_owners: tuple[tuple[str, tuple[str, ...]], ...] = ()


def class_flag(cls: Any, key: str, default: bool = True) -> bool:
    """A boolean class annotation (``mosaic_anchor``/``mosaic_manifest``,
    ADR-0014 Decision 5), ``default`` when absent."""
    value = annotation_value(cls, key) if cls is not None else None
    if value is None:
        return default
    return str(value).strip().lower() not in ("false", "0", "no")


def _same_slot(a: SlotModel, b: SlotModel) -> bool:
    return (
        a.kind is b.kind
        and a.range == b.range
        and a.multivalued == b.multivalued
        and a.target_class == b.target_class
        and a.enum_name == b.enum_name
        and a.inverse_of == b.inverse_of
    )


def build_family_model(
    registry: SchemaRegistry,
    type_model: Optional[dict[str, EntityTypeModel]] = None,
) -> dict[str, FamilyTypeModel]:
    """Every family of the schema (ADR-0014 Decision 5's one rule): an
    abstract, non-infrastructure class with at least one exposed concrete
    descendant — whether or not a reference is ranged on it. The single
    source of which families exist, for GraphQL and the manifest alike.
    """
    if type_model is None:
        type_model = build_type_model(registry)
    sv = registry.schema_view
    value_types = registry.value_type_classes()
    names: list[str] = []
    for name in registry.class_names():
        cls = sv.get_class(name)
        if cls is None or not cls.abstract or name in type_model:
            continue
        if is_infrastructure_class(registry, name) or name in value_types:
            continue
        if any(k in type_model for k in registry.concrete_closure(name)):
            names.append(name)
    family_set = set(names)
    families: dict[str, FamilyTypeModel] = {}
    for name in sorted(names):
        cls = sv.get_class(name)
        kinds = tuple(k for k in registry.concrete_closure(name) if k in type_model)
        per_kind = [{s.name: s for s in type_model[k].fields} for k in kinds]
        first = per_kind[0]
        fields = tuple(
            first[n] for n in first
            if all(n in m and _same_slot(first[n], m[n]) for m in per_kind[1:])
        )
        shared = {s.name for s in fields}
        kind_fields: list[SlotModel] = []
        owners: list[tuple[str, tuple[str, ...]]] = []
        seen: set[str] = set()
        for m in per_kind:
            for n, slot in m.items():
                if n in shared or n in seen:
                    continue
                seen.add(n)
                having = [(k, pk[n]) for k, pk in zip(kinds, per_kind) if n in pk]
                if all(_same_slot(slot, s) for _, s in having):
                    kind_fields.append(slot)
                    owners.append((n, tuple(k for k, _ in having)))
        ancestors = sv.class_ancestors(name) or []
        parent = next((a for a in ancestors if a != name and a in family_set), None)
        families[name] = FamilyTypeModel(
            class_name=name,
            accessor_name=class_accessor_name(name, cls),
            description=getattr(cls, "description", None),
            fields=fields,
            kinds=kinds,
            parent=parent,
            anchor=class_flag(cls, "mosaic_anchor"),
            manifest=class_flag(cls, "mosaic_manifest"),
            kind_fields=tuple(kind_fields),
            kind_field_owners=tuple(owners),
        )
    return families


# ---------------------------------------------------------------------------
# Capability manifest (ADR-0009 / issue #181): what the ``where:``-shaped
# query boundary supports per field, on top of the type model above. Feeds
# the MCP capability resource (issue #182) and the QuerySpec validator
# (issue #183) so neither has to re-derive this from raw introspection.
# ---------------------------------------------------------------------------


class FilterOp(enum.Enum):
    """Operators the ``where:`` contract may accept for a field (ADR-0006)."""

    EQ = "eq"
    NEQ = "neq"
    IN = "in"
    GT = "gt"
    GTE = "gte"
    LT = "lt"
    LTE = "lte"
    CONTAINS = "contains"
    IS_NULL = "is_null"


#: Base LinkML scalar ranges whose values order meaningfully — comparison
#: operators and fieldRange min/max are only defined for these (ADR-0006/
#: ADR-0007). Mirrors ``mosaic.graphql.resolvers._ORDERED_RANGES``; the two
#: classify the same thing through two transports and must not drift.
ORDERED_BASE_RANGES: frozenset[str] = frozenset(
    {"integer", "float", "double", "decimal", "date", "datetime", "time"}
)


def _filter_ops_for_slot(
    slot: SlotModel, registry: SchemaRegistry
) -> tuple[FilterOp, ...]:
    """Operators the ``where:`` contract accepts directly on this field.

    This mirrors ``mosaic.graphql.schema_builder``'s ``_filter_ops_input_for``
    — the generated ``<Type>Filter`` inputs actually served over ``where:`` —
    not ``mosaic.graphql.resolvers._allowed_filter_ops``, which serves the
    older flat ``filters:`` list argument and additionally allows
    eq/neq/in/is_null directly on a single-valued reference's stored UUID.

    A ``REFERENCE`` slot returns no direct filter ops here: since ADR-0006
    M5a/M5b landed, references are filtered through the relationship
    predicate (the nested edge under the slot's name, or a some/none
    quantifier when multivalued — see ``predicate`` on ``FieldCapability``),
    never through a FilterOp on the field itself. That is a capability, not
    an omission — callers must not read an empty ``filter_ops`` tuple on a
    reference field as "unfilterable."
    """
    if slot.kind is SlotKind.REFERENCE:
        return ()
    if slot.multivalued:
        return (FilterOp.EQ, FilterOp.IS_NULL)
    if slot.kind is SlotKind.ENUM:
        return (FilterOp.EQ, FilterOp.NEQ, FilterOp.IN, FilterOp.IS_NULL)
    if slot.kind is SlotKind.STRUCTURED:
        return (FilterOp.EQ, FilterOp.IN, FilterOp.IS_NULL)
    base = registry.base_scalar_range(slot.range)
    if base in ORDERED_BASE_RANGES:
        return (
            FilterOp.EQ,
            FilterOp.NEQ,
            FilterOp.IN,
            FilterOp.GT,
            FilterOp.GTE,
            FilterOp.LT,
            FilterOp.LTE,
            FilterOp.IS_NULL,
        )
    if base == "boolean":
        return (FilterOp.EQ, FilterOp.NEQ, FilterOp.IS_NULL)
    return (FilterOp.EQ, FilterOp.NEQ, FilterOp.IN, FilterOp.CONTAINS, FilterOp.IS_NULL)


@dataclass(frozen=True)
class FieldCapability:
    """What one field supports on the ``where:``-shaped query boundary.

    ``orderable`` and ``aggregatable`` currently share one condition (single-
    valued scalar or enum) — kept as separate flags because they answer
    separate questions (``orderBy`` vs. ``facetCounts``) that happen to
    coincide today, not because they are the same capability.
    """

    slot: SlotModel
    filter_ops: tuple[FilterOp, ...]
    #: Relationship-predicate filterable: a nested edge filter under this
    #: slot's name (to-one, ADR-0006 M5a) or a some/none quantifier over it
    #: (to-many, M5b). False for a dangling reference to a non-exposed class.
    predicate: bool
    orderable: bool  # legal `orderBy` field
    aggregatable: bool  # legal `facetCounts` field
    range_queryable: bool  # legal `fieldRange` (min/max) field
    searchable: bool  # carries a `mosaic_search` annotation
    #: On a family (ADR-0014 Decision 4): the kinds that have this field
    #: when only some do — the others read it as NULL. Empty = every kind
    #: (or not a family).
    kinds: tuple[str, ...] = ()


@dataclass(frozen=True)
class EntityCapability:
    """Per-entity capability manifest: ``EntityTypeModel`` plus what the
    ``where:``/aggregation/search surface supports for each field."""

    class_name: str
    accessor_name: str
    description: Optional[str]
    fields: tuple[FieldCapability, ...]
    #: Whether `search{Plural}` returns anything for this entity. The root
    #: field itself is always mounted (issue #181 survey finding) but
    #: silently returns an empty result with no FTS-annotated slot — callers
    #: must read this flag, not field presence, to know if search works.
    search_available: bool
    #: Class hierarchy (ADR-0014 Decision 4, #228). ``abstract`` marks a
    #: family: an abstract class whose collection is its ``kinds``' rows.
    abstract: bool = False
    #: Nearest ``is_a`` ancestor that is itself in the manifest.
    parent: Optional[str] = None
    #: Exposed concrete closure — a family's kinds, or a concrete parent
    #: with its subclasses (itself first). Empty for a leaf.
    kinds: tuple[str, ...] = ()
    #: ``mosaic_anchor`` (Decision 5): may anchor a QuerySpec.
    anchor: bool = True

    @property
    def fields_by_name(self) -> dict[str, FieldCapability]:
        return {f.slot.name: f for f in self.fields}


def _field_capability(
    slot: SlotModel,
    registry: SchemaRegistry,
    searchable_names: set[str],
    targets: set[str],
    kinds: tuple[str, ...] = (),
) -> FieldCapability:
    if slot.kind is SlotKind.REFERENCE:
        filter_ops: tuple[FilterOp, ...] = ()
        predicate = slot.target_class in targets
        orderable = aggregatable = range_queryable = False
    else:
        filter_ops = _filter_ops_for_slot(slot, registry)
        predicate = False
        orderable = aggregatable = slot.kind in (
            SlotKind.SCALAR,
            SlotKind.ENUM,
        ) and not slot.multivalued
        range_queryable = (
            aggregatable
            and slot.kind is SlotKind.SCALAR
            and registry.base_scalar_range(slot.range) in ORDERED_BASE_RANGES
        )
    return FieldCapability(
        slot=slot,
        filter_ops=filter_ops,
        predicate=predicate,
        orderable=orderable,
        aggregatable=aggregatable,
        range_queryable=range_queryable,
        searchable=slot.name in searchable_names,
        kinds=kinds,
    )


def build_capability_manifest(
    registry: SchemaRegistry,
) -> dict[str, EntityCapability]:
    """Build the ``where:``/aggregation/search capability manifest for every
    exposed entity class, on top of :func:`build_type_model`, plus every
    family listed in it (ADR-0014 Decision 4, #228).

    Returns a mapping ``class_name -> EntityCapability``. Each entry carries
    the class hierarchy: ``abstract``, ``parent`` (the nearest ``is_a``
    ancestor in the manifest) and ``kinds`` (the exposed concrete closure,
    empty for a leaf). A reference is predicate-filterable when its target
    is in the manifest, families included.
    """
    sv = registry.schema_view
    type_model = build_type_model(registry)
    families = {
        name: fam
        for name, fam in build_family_model(registry, type_model).items()
        if fam.manifest
    }
    listed = set(type_model) | set(families)

    def nearest_listed_ancestor(name: str) -> Optional[str]:
        for ancestor in sv.class_ancestors(name) or []:
            if ancestor != name and ancestor in listed:
                return ancestor
        return None

    def searchable(name: str) -> set[str]:
        return {slot.name for slot, _mode in registry.searchable_slots(name)}

    manifest: dict[str, EntityCapability] = {}
    for class_name, entity in type_model.items():
        searchable_names = searchable(class_name)
        closure = tuple(
            k for k in registry.concrete_closure(class_name) if k in type_model
        )
        manifest[class_name] = EntityCapability(
            class_name=entity.class_name,
            accessor_name=entity.accessor_name,
            description=entity.description,
            fields=tuple(
                _field_capability(slot, registry, searchable_names, listed)
                for slot in entity.fields
            ),
            search_available=bool(searchable_names),
            abstract=False,
            parent=nearest_listed_ancestor(class_name),
            kinds=closure if len(closure) > 1 else (),
            anchor=class_flag(sv.get_class(class_name), "mosaic_anchor"),
        )
    for class_name, fam in families.items():
        searchable_names = set().union(*(searchable(k) for k in fam.kinds))
        owners = dict(fam.kind_field_owners)
        fields = [
            _field_capability(slot, registry, searchable_names, listed)
            for slot in fam.fields
        ] + [
            _field_capability(
                slot, registry, searchable_names, listed, owners[slot.name]
            )
            for slot in fam.kind_fields
        ]
        manifest[class_name] = EntityCapability(
            class_name=class_name,
            accessor_name=fam.accessor_name,
            description=fam.description,
            fields=tuple(fields),
            search_available=bool(searchable_names),
            abstract=True,
            parent=nearest_listed_ancestor(class_name),
            kinds=fam.kinds,
            anchor=fam.anchor,
        )
    return manifest
