# Design: data-only checkpoints and event segments

Status: proposed design. No code changes are part of this document.

## Why

Kernel checkpoints are Python pickles. `osahr/persistence.py:3` says so ("Checkpoints use Python pickle and must only be loaded from trusted sources"), `save_checkpoint` writes `pickle.dumps(snapshot, protocol=5)` (`osahr/persistence.py:40`), and `load_checkpoint` calls `pickle.loads(payload)` (`osahr/persistence.py:68`). Unpickling runs code chosen by whoever wrote the bytes, before any type check: the `isinstance(value, RuntimeSnapshot)` test at `osahr/persistence.py:69` comes after the unpickle.

The hosted durability work in PR #34 (not merged, not deployed) reads checkpoint and event-segment bytes from an object store and unpickles both: checkpoints through `load_checkpoint` (`grokcell/grokcell/hosted_replay.py:398-402` (#34)) and event segments through `pickle.loads` (`grokcell/grokcell/hosted_replay.py:410-420` (#34)). The only check from outside the bytes themselves is a SHA-256 read from a database row (`grokcell/grokcell/hosted_replay.py:386-391` (#34); columns at `grokcell/grokcell/resources/sql/001_hosted_durability.sql:20,26,66,69` (#34)). Anyone who can write both the object and the row can therefore run code on the controller.

This document designs a data-only encoding for the kernel's whole `RuntimeSnapshot` and for event records. Decoding it builds only plain values and allow-listed kernel types through their own constructors, so no code chosen by the writer can run. It also designs the integrity layer that the hosted path needs on top of that, the migration away from pickle, the tests, and the order of work.

Citation convention: a `file:line` reference is to `main` at `7293e27` unless it is marked `(#34)`, which means PR #34 at head `3ac3b5e`.

## Goals and non-goals

Goals:

- Decoding a checkpoint or an event segment never executes code chosen by the writer, never imports a module named in the data, and never constructs a type outside a closed list.
- The encoding is exact: every value that affects a hash, a replay or a future random draw comes back bit-for-bit, including the difference between `int` and `float` and between `list` and `tuple`, both of which the canonical hash distinguishes (`osahr/canonical.py:63-70,103-110`).
- The encoding is canonical: one snapshot has exactly one byte encoding, so a SHA-256 of the bytes is meaningful and a decoder can reject anything that is not in canonical form.
- The hosted path verifies a key-based authenticator before it parses any stored byte.
- No new runtime dependency for the kernel (`pyproject.toml:5-18` lists none today).

Non-goals:

- The in-memory rollback records `StepCheckpoint` and `PlanCheckpoint` (`osahr/runtime_state.py:198-229`) are never persisted and are out of scope.
- Compromise of the controller process itself. Whoever runs the controller holds the key; no storage format defends against that.
- The surface snapshot of the local grokcell store is already JSON (`grokcell/grokcell/snapshot.py:329-330`) and is not changed here.

## 1. Every type reachable from `RuntimeSnapshot`, and its encoding

### 1.1 Choice of container: canonical JSON, not CBOR or msgpack

The format is UTF-8 canonical JSON (sorted keys, no whitespace, `allow_nan=False`, the same settings as `osahr/canonical.py:125-132`), gzip-compressed with a zero modification time so that compression is byte-deterministic.

Reasons:

- **The kernel already has a typed JSON grammar.** `canonicalize` (`osahr/canonical.py:50-113`) turns every authoritative value into an explicitly tagged JSON value, and every kernel hash is SHA-256 over that form (`osahr/canonical.py:135-136`). Storing values in the same grammar means the hashed form and the stored form cannot drift, and round-trip equality becomes a byte comparison of two `canonical_json` outputs.
- **No dependency.** `json`, `gzip`, `hmac` and `hashlib` are in the standard library. CBOR (`cbor2`) and msgpack (`msgpack`) are third-party packages with C extensions; adding a parser to the supply chain of a change whose purpose is to shrink the attack surface is the wrong trade.
- **Big integers.** `root_seed` may be up to 2^128 - 1 (`osahr/snapshot_restore.py:71-77`) and each random-stream word up to 2^64 - 1 (`osahr/snapshot_restore.py:195-209`). msgpack integers stop at 64 bits, CBOR needs its bignum extension tag, and most JSON parsers outside Python lose precision above 2^53. The kernel grammar already writes integers as decimal strings (`["int", "<decimal>"]`, `osahr/canonical.py:65-66`), which is exact everywhere.
- **Exact floats.** The grammar writes floats with `float.hex` (`osahr/canonical.py:1-4,67-70`), which round-trips every finite IEEE 754 double exactly, including `-0.0`, in any language. CBOR and msgpack float64 would also be exact; decimal JSON floats are exact in CPython but not guaranteed elsewhere. Hex strings remove the question.
- **Size.** JSON is larger than a binary format. Checkpoints are already gzip-compressed (`osahr/persistence.py:42`), and the repeated keys and tags of this format compress well. The cost is accepted; it can be revisited with measurements, and a change of container would be a new encoding version (section 2).
- **Inspection.** The format can be read with standard tools, like the audit exports (`osahr/persistence.py:4,124-127`).

### 1.2 Two layers: a value grammar and fixed record schemas

**Value grammar V** is used wherever the kernel holds free-form state (`parameters`, `memory`, attributes, payloads, bindings, `meta`, `cause`). It is exactly the output of `canonicalize` restricted to these tags:

| Tag | Python value | Canonical form the decoder insists on |
|---|---|---|
| `["none"]` | `None` | |
| `["bool", b]` | `bool` | JSON `true` or `false` |
| `["int", "d"]` | `int` | decimal, no sign on zero, no leading zeros, no `+`, no spaces; at most a fixed number of digits |
| `["float", "h"]` | finite `float` | `float.fromhex(h).hex() == h`; non-finite is refused, as `canonicalize` refuses it (`osahr/canonical.py:68-69`) |
| `["str", s]` | `str` | |
| `["entity_id", "n:c"]` | `EntityId` (`osahr/ids.py:8-23`) | `str(EntityId.parse(t)) == t`; both parts lowercase hex, zero-padded to at least 16 digits as `__str__` writes them (`osahr/ids.py:17-18`) |
| `["mapping", "builtins.dict", [[k, v], ...]]` | `dict` | keys all `str` or all `EntityId`, in sorted order, no duplicates (`osahr/canonical.py:83-97`) |
| `["set", "builtins.set" or "builtins.frozenset", [...]]` | `set` or `frozenset` | items sorted by their canonical JSON (`osahr/canonical.py:98-102`), no duplicates |
| `["sequence", "builtins.list" or "builtins.tuple", [...]]` | `list` or `tuple` | (`osahr/canonical.py:103-110`) |

The decoder refuses the other three tags that `canonicalize` can emit, `"enum"`, `"dataclass"` and `"canonical"` (`osahr/canonical.py:61-62,73-82,111-112`), wherever V is expected, and it refuses any type-name string other than the five built-in names above. A generic "construct the type named in the data" step is precisely the shape of a pickle gadget, so it does not exist in this design.

Consequence for callers: today `validate_state_value` passes any leaf that `canonicalize` accepts (`osahr/canonical.py:42`), which includes an `Enum` member or an arbitrary dataclass instance inside `parameters` or `memory`. Such a leaf cannot be encoded as data. `encode` must refuse it at save time with a clear error, so the failure is loud and happens where the state was produced, not at restore. The same holds for `BoundaryHandle.metadata` (`osahr/boundary.py:39`), `Rule.meta` (`osahr/pattern.py:199`) and `AttributeSpec.default` and `choices` (`osahr/schema.py:29,34`). An implementation step (section 6) is to tighten `validate_state_value` to the V set so that such state is refused when it is created.

**Record schemas** are used for kernel types. Each record is a JSON object with a fixed key set: the decoder refuses a missing key, an extra key, a duplicate key and a value of the wrong JSON type. Numbers inside records use the V number tags (`["int", ...]` or `["float", ...]`) so that `int` versus `float` survives where the hash depends on it. Two fields may be positive infinity, and only those two accept the extra token `["inf"]`: `RuntimeConfig.max_simulation_time` (default `math.inf`, `osahr/model.py:28`, allowed by `osahr/model.py:65-71`) and `NextReactionChannel.planned_time` (`osahr/schedulers.py:38,49`). Both already have an "infinity" spelling in their canonical forms (`osahr/model.py:123-124`, `osahr/runtime_state.py:141-145`). Enums are written as their string `.value` in a field whose enum class is fixed by the schema, and decoded with `EnumClass(value)`. Every record is decoded by calling the type's own constructor, so each `__post_init__` validation runs again.

### 1.3 Type-by-type table

Fields are listed in declaration order. "Derived" means the field is not written; the constructor or the restore path recomputes it, and where the old value matters the decoder compares.

**Snapshot root**

| Type and definition | Field: encoding |
|---|---|
| `RuntimeSnapshot` (`osahr/runtime_state.py:100-128`) | `model_hash`: str (64 hex). `config`: RuntimeConfig record. `graph`: Hypergraph record. `boundary`: BoundaryState record. `rules`: ordered list of Rule records; the dict key is the record's `rule_id`, and the restore check `rule_id == rule.rule_id` (`osahr/snapshot_restore.py:121-127`) then holds by construction. `parameters`, `memory`: V mapping. `time`, `last_event_time`: V number. `event_index`: V int. `root_seed`: V int. `rng_states`: ordered list of `[domain: str, [w0, w1, w2, w3]]` with each word a V int (the tuple type is restored on decode, `osahr/runtime_state.py:113`). `recent_event_times`: list of V numbers, decoded to a `tuple` (required by `osahr/snapshot_restore.py:97-98`). `external_queue`, `adaptation_queue`, `meta_queue`, `output_events`: lists of the matching records, in stored order (restore re-heapifies queues, `osahr/snapshot_restore.py:290-295`). `pending_internal`: PendingInternalEvent record or `null`. `run_id`: str. `scheduler_kind`: SchedulerKind value. `next_reaction_snapshot`: NextReactionSnapshot record or `null`. `next_reaction_initialized`, `continuation_allowed`: bool. `thinning_audit`: ThinningAudit record. `format_version`, `identity_version`: JSON integers. `integrity_hash`: str; after decoding, the decoder recomputes `calculate_integrity_hash()` (`osahr/runtime_state.py:130-191`) and refuses a mismatch, before `restore_runtime` repeats the same check (`osahr/snapshot_restore.py:270-279`). |
| `RuntimeConfig` (`osahr/model.py:20-38`) | Every field by name: the eight limit fields as V numbers (`max_simulation_time` may be `["inf"]`), `invalid_hazard_policy` and `matcher_backend` as str, `scheduler` as SchedulerKind value, `incremental_verify` as bool. The constructor's validation (`osahr/model.py:40-101`) runs on decode. Writing V numbers keeps `1` and `1.0` distinct, so `config == snapshot.config` (`osahr/snapshot_restore.py:45`) and the `run_id` derivation over `config.to_canonical()` (`osahr/runtime.py:155-163`) see the same values. `scheduler` is written as the enum value even if the caller passed a plain string (`osahr/model.py:33`); the two compare equal because `SchedulerKind` is a `str` enum (`osahr/schedulers.py:25`). |

**Graph and schema**

| Type and definition | Field: encoding |
|---|---|
| `Hypergraph` (`osahr/graph.py:84-125`) | `schema`: Schema record. `namespace`, `next_counter`: V int (the `IdAllocator` state, `osahr/ids.py:26-29`). `epoch`: V int. `vertices`: list of Vertex records in insertion order. `edges`: list of Hyperedge records in insertion order. Decoding calls the constructor, which re-adds every vertex and edge with full schema validation and runs `validate()` (`osahr/graph.py:106-124`), then sets epoch and counter the way `clone()` does (`osahr/graph.py:137-160`). The indexes `vertices_by_type`, `edges_by_type` and `incidences_by_vertex` (`osahr/graph.py:96-102`) are derived. `epoch` must be written explicitly: it is not part of `Hypergraph.to_canonical()` (`osahr/graph.py:420-459`) and so not covered by the snapshot integrity hash, yet a pending event's match carries a `graph_epoch` (`osahr/matcher.py:35`) and the index hash reads `graph.epoch` (`osahr/runtime.py:212-215`). |
| `Vertex` (`osahr/graph.py:30-34`) | `entity_id`: V entity_id. `type_id`: str. `attributes`: V mapping. |
| `Hyperedge` (`osahr/graph.py:37-43`) | `entity_id`: V entity_id. `type_id`: str. `tail`, `head`: lists of Incidence records. `attributes`: V mapping. |
| `Incidence` (`osahr/graph.py:21-27`) | `edge_id`, `vertex_id`: V entity_id. `side`: Side value (`osahr/graph.py:16-18`). `role`: str. `ordinal`: V int. |
| `Schema` (`osahr/schema.py:109-128`) | `schema_id`, `version`: str. `vertex_types`, `edge_types`: lists of records in insertion order. `hash` is derived by the constructor (`osahr/schema.py:128`); `_ancestors` is derived (`osahr/schema.py:127`). The restore path then compares the schema hash to the model's (`osahr/snapshot_restore.py:117-118`). |
| `VertexType` (`osahr/schema.py:73-79`) | `type_id`: str. `attributes`: ordered list of `[name, AttributeSpec record]`. `parents`: sorted list of str, decoded to `frozenset`. `allow_extensions`: bool. `invariants`: list of Expr. |
| `HyperedgeType` (`osahr/schema.py:99-106`) | `type_id`: str. `tail_ports`, `head_ports`: ordered lists of `[role, PortSpec record]`. `attributes`: as in VertexType. `allow_extensions`: bool. `invariants`: list of Expr. |
| `PortSpec` (`osahr/schema.py:82-96`) | `role`, `accepted_vertex_type`: str. `minimum`: V int. `maximum`: V int or `null`. `ordered`, `allow_subtypes`, `repeated_vertices`: bool. |
| `AttributeSpec` (`osahr/schema.py:25-35`) | `kind`: ValueKind value (`osahr/schema.py:16-22`). `required`, `mutable`, `nullable`, `indexed`: bool. `default`: V. `minimum`, `maximum`: V number or V none (the schema hash includes them with their Python type, `osahr/schema.py:250-251`). `choices`: V set (frozenset) or V none. |

**Boundary**

| Type and definition | Field: encoding |
|---|---|
| `BoundaryState` (`osahr/boundary.py:59-61`) | `handles`: ordered list of BoundaryHandle records; the dict key is `handle_id`. |
| `BoundaryHandle` (`osahr/boundary.py:29-39`) | `handle_id`, `interface_type`: str. `direction`: BoundaryDirection value (`osahr/boundary.py:17-20`). `binding`: V entity_id or `null`. `nullable`, `allow_payload_extensions`: bool. `payload_schema`: ordered list of `[name, AttributeSpec record]`. `input_mode`: InputMode value (`osahr/boundary.py:23-26`). `metadata`: V mapping. |
| `ExternalEvent` (`osahr/boundary.py:97-128`) | `simulation_time`: V number. `source_namespace`, `event_id`, `handle_id`: str. `source_sequence`: V int. `payload`: V mapping. |
| `OutputEvent` (`osahr/boundary.py:131-162`) | `event_id`, `source_handle`, `event_type`, `causing_event_id`: str. `simulation_time`: V number. `event_index`: V int. `payload`: V mapping. |

**Rules and expressions**

| Type and definition | Field: encoding |
|---|---|
| `Rule` (`osahr/pattern.py:186-202`) | `rule_id`, `version`: str. `left`: PatternGraph record. `right`: TemplateGraph record. `hazard`: Expr. `guard`, `hazard_upper_bound`, `hazard_integral`: Expr or `null`. `conditions`, `adaptation`, `boundary_effects`, `outputs`: lists of records. `meta`: V mapping. `enabled`: bool. `hash` is derived (`osahr/pattern.py:202,255`); the constructor re-runs every rule check (`osahr/pattern.py:204-254`), and restore compares hashes (`osahr/snapshot_restore.py:145-147`). |
| `Expr` (`osahr/expr.py:126-148`) | Written as its `source` string only. See "Callables" below. |
| `PatternGraph` (`osahr/pattern.py:50-74`), `TemplateGraph` (`osahr/pattern.py:101-125`) | `vertices`, `edges`: lists of records. |
| `PatternVertex` (`osahr/pattern.py:33-38`) | `key`, `type_id`: str. `attributes`: ordered list of `[name, term]`. `allow_subtypes`: bool. |
| `PatternEdge` (`osahr/pattern.py:41-47`), `TemplateEdge` (`osahr/pattern.py:92-98`) | `key`, `type_id`: str. `tail`, `head`: ordered lists of `[role, [vertex_key, ...]]`, decoded to `dict[str, tuple[str, ...]]`. `attributes`: ordered list of `[name, term]` (pattern) or `[name, template value]` (template). |
| `TemplateVertex` (`osahr/pattern.py:85-89`) | `key`, `type_id`: str. `attributes`: ordered list of `[name, template value]`. |
| `PatternTerm` (`osahr/pattern.py:29`) | One of `{"var": name}` for `Var` (`osahr/pattern.py:14-20`), `{"any": true}` for `AnyValue`, decoded to the module singleton `ANY` (`osahr/pattern.py:23-28`), or `{"lit": V}` for a literal. |
| `TemplateValue` (`osahr/pattern.py:30`) and `StateAssignment.value` (`osahr/pattern.py:153`) | `{"expr": source}` or `{"lit": V}`. |
| `GraphCondition` (`osahr/pattern.py:141-147`) | `pattern`: PatternGraph record. `polarity`: ConditionPolarity value (`osahr/pattern.py:136-138`). `shared_vertices`, `shared_edges`: V mapping of str to str. `guard`: Expr or `null`. |
| `StateAssignment` (`osahr/pattern.py:150-162`) | `target`: str. `value`: template value. |
| `BoundaryEffect` (`osahr/pattern.py:172-176`) | `kind`: BoundaryEffectKind value (`osahr/pattern.py:165-169`). `handle_id`: str. `vertex_key`: str or `null`. |
| `OutputSpec` (`osahr/pattern.py:179-183`) | `handle_id`, `event_type`: str. `payload`: ordered list of `[name, template value]`. |

**Queues, pending event and schedulers**

| Type and definition | Field: encoding |
|---|---|
| `ScheduledAdaptation` (`osahr/runtime_state.py:22-47`) | `simulation_time`: V number. `source_sequence`: V int. `update_id`: str. `assignments`: list of StateAssignment records, decoded to a tuple. |
| `MetaRuleEvent` (`osahr/meta.py:135-176`) | `simulation_time`: V number. `source_sequence`: V int. `event_id`, `rule_id`: str. `action`: MetaRuleAction value (`osahr/meta.py:128-132`). `template_id`: str or `null`. `bindings`: V mapping. |
| `PendingInternalEvent` (`osahr/runtime_state.py:57-98`) | `absolute_time`, `planned_at_time`, `total_activity`: V number. `occurrence`: EnabledOccurrence record. `draws`: list of RandomDraw records. `planned_state_hash`: str. `scheduler_kind`: SchedulerKind value. `survival_integral_exact`: bool. `survival_integral`: V number or `null`. `integrity_hash` is `init=False` and recomputed by `__post_init__` (`osahr/runtime_state.py:68-73`); the record also carries the stored value and the decoder refuses a mismatch. Restore then re-validates the whole event against the runtime (`osahr/snapshot_restore.py:309-314`). |
| `EnabledOccurrence` (`osahr/runtime_state.py:50-54`) | `rule`: Rule record. `match`: Match record. `hazard`: V number. |
| `Match` (`osahr/matcher.py:29-36`) | `rule_id`, `match_id`: str. `vertex_map`, `edge_map`: V mapping of str to entity_id. `bindings`: V mapping. `graph_epoch`: V int. The decoder recomputes `match_id` from the identity fields as `Match.create` does (`osahr/matcher.py:38-60`) and refuses a mismatch. |
| `RandomDraw` (`osahr/rng.py:32-38`) | `domain`, `purpose`: str. `raw_uint64`: V int. `uniform`: V float. `discarded`: bool. The decoder applies `valid_draw` (`osahr/pending_validation.py:26-39`), which already requires `uniform` to equal the value derived from `raw_uint64` (`osahr/rng.py:70`). |
| `NextReactionSnapshot` (`osahr/schedulers.py:53-57`) | `channels`: list of NextReactionChannel records in insertion order; the dict key is each channel's `key`. `audit_draws`: list of RandomDraw records. `heap` is not written: restore discards it and rebuilds it from the channels (`osahr/schedulers.py:252-256`), so it is decoded as `[]`. |
| `NextReactionChannel` (`osahr/schedulers.py:31-39`) | `key`: OccurrenceKey record. `hazard`, `internal_time`, `threshold`, `last_update_time`: V number. `planned_time`: V number or `["inf"]`. `version`: V int. |
| `OccurrenceKey` (`osahr/occurrence.py:25-28`) | `rule_id`, `match_id`: str. |
| `ThinningAudit` (`osahr/schedulers.py:260-274`) | `draws`: list of RandomDraw records. `rejected_candidates`, `windows_crossed`: V int. `integrated_activity`: V number. `integral_exact`: bool. `cursor_time`: V number or `null`. |

**Enums** reachable from the snapshot, each decoded only through its own class: `SchedulerKind` (`osahr/schedulers.py:25-28`), `Side` (`osahr/graph.py:16-18`), `ValueKind` (`osahr/schema.py:16-22`), `BoundaryDirection` (`osahr/boundary.py:17-20`), `InputMode` (`osahr/boundary.py:23-26`), `ConditionPolarity` (`osahr/pattern.py:136-138`), `BoundaryEffectKind` (`osahr/pattern.py:165-169`), `MetaRuleAction` (`osahr/meta.py:128-132`); for event records also `EventKind` (`osahr/events.py:14-18`).

### 1.4 numpy arrays

None are reachable. The kernel imports no numpy (no `numpy` import anywhere under `osahr/`) and declares no runtime dependency (`pyproject.toml:5-18`); every numeric field above is a Python `int` or `float`. If an array-valued field is ever added, it gets a record `{"dtype": <one of a fixed list of little-endian numeric dtypes>, "shape": [V int, ...], "data": <base64 of the raw bytes>}` with the size checked against `shape` before allocation. Object dtypes are never allowed, and `numpy.load` with `allow_pickle=True` is never used.

### 1.5 Callables and closures

Exactly one callable is reachable from a snapshot: the compiled code object stored in `Expr._code` (`osahr/expr.py:129,138`), present in every `Rule` (hazard, guard, bounds), in `GraphCondition.guard`, in schema invariants and in template values. It cannot be data, and it does not need to be: `Expr` already marks `_code` and `_names` as non-canonical (`osahr/expr.py:129-130`), and its pickle form already rebuilds the object from source (`Expr.__reduce__` returns `(Expr, (self.source,))`, `osahr/expr.py:147-148`). The data format makes that explicit: an `Expr` is written as its `source` string, and decoding calls `Expr(source)`, which parses the string and passes it through the restricted AST validator before compiling it (`osahr/expr.py:132-141`, validator at `osahr/expr.py:102-123`).

Nothing else callable is stored. The whitelisted helper functions, including the two lambdas `clip` and `softplus`, are module-level constants that expressions refer to by name (`osahr/expr.py:14-35`); the per-kind lambdas in `AttributeSpec.validate` are local to that method (`osahr/schema.py:43-50`); the callables that `composition`, `analysis` and the run loop accept are call arguments, never stored in state (`osahr/composition.py:72`, `osahr/analysis.py:142-143`, `osahr/runtime.py:809`).

Rebuilding expressions from stored source means a stored checkpoint can introduce expression text that the model never contained, because rules in a snapshot can differ from the model's rules after meta-rewrites (`osahr/commit.py:351-382`). The expression validator then becomes the boundary for that text. It forbids dunder names, private attributes and non-whitelisted calls, but it allows `**` (`osahr/expr.py:59`), so a stored hazard such as `10 ** 10 ** 10` would stall the controller. Two controls address this:

1. In the hosted path, the authenticator of section 3 is checked before decoding, so an attacker without the key cannot supply rule text at all.
2. Rule provenance check (recommended for the first implementation, open question 1): after decoding, every rule in the snapshot must be derivable from the model. Either its hash equals a model rule's hash with only `enabled` changed, or it equals `template.instantiate(rule_id, bindings)` plus the `__osahr_template_id` marker that `process_meta` adds (`osahr/commit.py:365-372`, `osahr/meta.py:103-125`), again with only `enabled` changed. A rule that passes cannot carry expression text the model did not already contain.

### 1.6 Envelope

```
gzip(mtime=0) of:
  b"OSAHR-DATA-CHECKPOINT\x00\x03"          magic; version byte 3
  canonical JSON of:
  {
    "schema": "osahr/runtime-snapshot",
    "encoding": 1,
    "snapshot": { ...RuntimeSnapshot record... }
  }
```

The new magic differs from both pickle magics (`osahr/persistence.py:23-24`), so the current `load_checkpoint` refuses a data checkpoint at `osahr/persistence.py:57-58` without unpickling it, and the new decoder refuses a pickle checkpoint at its first bytes. There is no in-file digest: the old in-file digest (`osahr/persistence.py:41-45,59-67`) only detected accidental corruption, because whoever rewrites the file can recompute it, and gzip's CRC-32 already detects accidental corruption.

Decoder limits, applied in this order: a cap on compressed size, a cap on decompressed size enforced while streaming, so a small gzip that expands without bound is refused before JSON parsing; a nesting-depth cap checked before `json.loads`; then `json.loads` with an `object_pairs_hook` that refuses duplicate keys, a `parse_constant` that refuses `NaN` and `Infinity`, and a `parse_float` that refuses every JSON float literal (all floats are hex strings, so a bare JSON float is malformed by definition). Every failure raises one exception type, so callers cannot miss a case.

## 2. Versioning, schema id and migration

### 2.1 Version fields

There are three version numbers, each with one job:

- The **magic version byte** (`\x03`) identifies the container: data, not pickle. Bytes 1 and 2 stay reserved for the two pickle envelopes.
- **`schema` and `encoding`** identify the JSON layout. `encoding` increases whenever a record schema changes (a field added, removed or retyped). A decoder supports an explicit list of `(schema, encoding)` pairs and refuses anything else. It never ignores unknown fields and never fills in missing ones.
- **`RuntimeSnapshot.format_version`** (`osahr/runtime_state.py:126`) keeps its current meaning, the semantic version of the snapshot contents, checked by `restore_runtime` (`osahr/snapshot_restore.py:32-36`). It stays `2`; the data encoding does not change what a snapshot means.

When a future encoding is introduced, the previous decoder is kept as a pure function from old JSON to the current records for as long as stored objects of that encoding exist. Because both sides are data, no step of such a migration involves executing stored bytes.

### 2.2 Migrating pickled checkpoints

**Hosted.** PR #34 is not deployed, so no hosted checkpoint or event segment exists in any object store. The hosted path ships data-only from its first deployment and has no migration step. It must not import `pickle` at all, and a test enforces that (section 5).

**Local stores.** Pickled checkpoints exist where the kernel has been used locally: files written by `save_checkpoint`, including the local grokcell store, which writes and reads kernel checkpoints through these functions (`grokcell/grokcell/snapshot.py:257,324-328`). They are migrated by a one-time offline tool, for example `python -m osahr.migrate_checkpoint IN OUT`, with these properties:

- **Trusted input only.** The operator runs it on files they produced themselves, in a disposable environment with no credentials. The tool's help text and the error message that sends users to it say plainly that it executes the file.
- **Reuses the existing loader.** It loads with the current `load_checkpoint`, including the V1 path that requires `legacy_model` and `legacy_config` (`osahr/persistence.py:71-118`), so V1 files migrate exactly as they do today (as audit-only, `osahr/persistence.py:95-98`).
- **Verifies before writing.** It encodes, decodes the result again, and requires equal canonical JSON, an equal recomputed `integrity_hash`, equal `graph.epoch`, and an equal `state_hash` from `Runtime.from_snapshot` on both copies. Only then does it write the output, to a new path; it never overwrites its input.

The local grokcell loader, on finding a pickle magic, refuses with a message that names the tool. It never falls back to unpickling.

### 2.3 When pickle loading is removed

- **Release N** (the implementation): `save_checkpoint` writes only the data format. `load_checkpoint` reads only the data format and refuses pickle magics. Pickle loading moves to a separate module that only the migration tool imports. The repository's V1 fixture (`tests/fixtures/genuine_v1_clock.osahr.gz.b64`, used by `tests/test_integrity_regressions.py:470-500`) is converted once with the tool, and the converted file is committed beside it.
- **Release N+1**, one minor release later, or sooner once the local grokcell stores in use have been migrated: the legacy module, the tool's pickle path and the pickle fixture test are deleted. After that, nothing in the package can unpickle.

## 3. Integrity

### 3.1 What exists today

| Check | Where | What it proves |
|---|---|---|
| In-file SHA-256 of the pickle payload | `osahr/persistence.py:41-45,59-67` | Accidental corruption only. It is stored beside the data, and whoever rewrites the file recomputes it. |
| `RuntimeSnapshot.integrity_hash` | `osahr/runtime_state.py:130-195`, checked at `osahr/snapshot_restore.py:270-279` | Internal consistency only. It is computed from the snapshot by itself, so a forger reseals. It is checked after unpickling, when any code in the payload has already run, and it does not cover `graph.epoch` (section 1.3). |
| SHA-256 in the database row (`ObjectRef.sha256`) | `grokcell/grokcell/hosted_types.py:35-52` (#34), checked at `grokcell/grokcell/hosted_replay.py:386-391` (#34) | That the object matches the row. The row is the authority, so whoever can write the row and an object version can make them agree. |
| Manifest bytes rebuilt from row fields and compared | `grokcell/grokcell/hosted_replay.py:193-205` (#34) | That the manifest object matches the row. The same limitation applies. |
| Key namespace prefix | `grokcell/grokcell/hosted_replay.py:381-384` (#34) | That an object belongs to the cell's key prefix. It does not stop substitution within the prefix. |
| Replay against the admitted state hash | `grokcell/grokcell/hosted_replay.py:235-245` (#34) | That replayed events reach `head.admitted_state_sha256`. `state_hash` covers only graph, boundary, rules, parameters, memory, time and event index (`osahr/runtime.py:190-206`). It does not cover random-stream states, queues, the pending event, output events, the next-reaction or thinning state, or the graph epoch. |

The order matters too: in #34, the initial checkpoint is unpickled (`grokcell/grokcell/hosted_replay.py:167-168` (#34)) before the root manifest is checked (`grokcell/grokcell/hosted_replay.py:170` (#34)).

### 3.2 Threats

- **T1. Code execution.** An actor who can write the database row and an object version runs code on the controller through pickle. **Closed by the data-only format alone**, with no key needed: decoding never executes stored bytes.
- **T2. Forged but well-formed state.** The same actor writes a valid data checkpoint with altered fields that the replay cross-check does not cover: random-stream states, chosen to steer future draws; injected external, adaptation or meta queue entries; a forged pending event; altered output events; a changed graph epoch. It decodes, passes `restore_runtime` (which checks only self-consistency), and matches the admitted state hash. **Not closed by data-only. Closed by an authenticator whose key the database writer does not hold.**
- **T3. Substitution.** An actor who can write only the database points a row at another valid object, from another revision of the same cell or another kind of object. **Closed by binding the authenticator to the context** (cell id, revision, object kind, previous manifest hash), so a valid object is valid only in its own place.
- **T4. Rollback.** A database writer resets the head row to an older revision whose objects all carry valid authenticators. **Not closed by an authenticator alone.** It needs a monotonic witness outside the database, for example an append-only log, a check of the object store's version listing, or a counter held by the controller. This document names it as residual risk (open question 3).
- **T5. Resource exhaustion.** Oversized, deeply nested or decompression-bomb input, or a stored expression such as `10 ** 10 ** 10` (section 1.5). **Closed by the size and depth limits of section 1.6 for parsing**, and by the authenticator plus the rule provenance check for expressions.
- **T6. Controller compromise.** Out of scope: the controller holds the key.

### 3.3 Options

| Option | Closes | Cost |
|---|---|---|
| Digest in the row (today) | Accidental corruption | None; already present |
| Data-only format, no key | T1, and T5 for parsing | The encoder and decoder of section 1 |
| HMAC-SHA256 with a controller-only key | T1, T2, T3, T5 | Standard library (`hmac`, `hashlib`). The verifier needs the same secret as the signer, so only the controller can verify. |
| Ed25519 signature with a controller-only private key | T1, T2, T3, T5; anyone with the public key can verify (auditors, read-only tools) | A new dependency (`cryptography`) or a KMS call per verification |

### 3.4 Recommendation

Use the data-only format everywhere, and in the hosted path add HMAC-SHA256 over each manifest:

- **Key.** The key is held only by the controller role, in the deployment's secret store. The API role and the database role cannot read it. The envelope carries a key id so keys can be rotated: old keys stay available for verification only until every object signed with them has been re-signed or retired.
- **What is signed.** The canonical JSON of the manifest. A manifest already carries the SHA-256 of its checkpoint and event segment and the previous manifest's hash (`grokcell/grokcell/hosted_replay.py:83-102` (#34)), so one tag per admission authenticates the whole chain. The signed bytes also include a domain string (for example `"grokcell-manifest-mac-v1"`) and the cell id, revision and kind, which closes T3.
- **Verification order on restore:**
  1. Read the database row.
  2. Read the manifest object with a size cap and verify its tag in constant time (`hmac.compare_digest`).
  3. Require every row field to equal the signed manifest's field. From then on the row is an index, not an authority.
  4. Read the checkpoint and event objects with size caps, and require their SHA-256 to equal the values in the signed manifest.
  5. Decode them with the data-only decoder.
  6. Run `restore_runtime` and the replay checks as today.

  No stored byte reaches a parser before step 2, and the initial checkpoint is verified in the same way before it is decoded, which fixes the order noted in section 3.1.

- **Ed25519 later.** Moving to Ed25519 is a later, compatible change (a new `alg` value in the envelope) if verification by parties without the secret becomes a requirement.

The kernel format itself stays keyless. Keys and object-store context belong to the hosted layer, and local single-user stores do not need them.

## 4. Event segments

### 4.1 Types

An event segment is a list of `EventRecord` (`osahr/events.py:21-40`). Every type it reaches is already covered by section 1, except these:

| Type and definition | Field: encoding |
|---|---|
| `EventRecord` (`osahr/events.py:21-40`) | `event_id`, `pre_state_hash`, `post_state_hash`: str. `event_index`: V int. `kind`: EventKind value. `pre_time`, `post_time`, `delta_time`: V number (`delta_time` is written, and the decoder checks that it equals `post_time - pre_time`, as `osahr/commit.py:96` computes it). `cause`: cause record. `random_draws`: list of RandomDraw records. `graph_delta`: GraphDelta record. `boundary_delta`: BoundaryDelta record. `parameter_before`, `parameter_after`, `memory_before`, `memory_after`: V mapping. `outputs`: list of OutputEvent records. `warnings`: list of str. |
| `GraphDelta` (`osahr/graph.py:50-60`) | Each of the eight maps is an ordered list of `[V entity_id, value]` pairs, because its keys are `EntityId`. Values are Vertex records, Hyperedge records or V mappings, matching the field's declared type. |
| `BoundaryDelta` (`osahr/boundary.py:165-169`) | `before`, `after`: ordered lists of `[handle_id, V entity_id or null]`. `deleted_handles`: ordered list of BoundaryHandle records. |
| cause (`dict[str, Any]`, built at `osahr/commit.py:181-202,265-275,400-411`) | V mapping, with one extension: the key `rule_after` holds a Rule record or `null`. Meta-rule replay needs a real `Rule` there (`osahr/runtime.py:941-952`), and a Rule is not V data. The extension is allowed under that single key and only when `kind` is `meta_rule_update`. The other cause values are already V data: entity ids in `vertex_map`, `edge_map` and `bound_vertex`, `(rule_id, hash)` tuples in `rules_before` and `rules_after` (`osahr/runtime.py:181-188`), and numbers and strings. |

### 4.2 Envelope and checks

The envelope is the same as section 1.6, with magic `b"OSAHR-DATA-EVENTS\x00\x01"`, `"schema": "osahr/event-segment"`, `"encoding": 1`, and a body of `{"records": [...]}`. The hosted layer authenticates segments through the signed manifest as in section 3.4; the manifest already binds a segment to its first and last event index and its pre-state and post-state hashes (`grokcell/grokcell/hosted_replay.py:89-102` (#34)).

What replay proves, and what only the authenticator proves: `Runtime.replay_deltas` checks each record's pre-state and post-state hashes (`osahr/runtime.py:929-933,964-968`), so a forged graph delta, parameter, memory or time value is refused. It does not check `random_draws`, `warnings` or most of `cause`. It appends a record's `outputs` to the runtime's output events (`osahr/runtime.py:963`) without any hash covering them, and it takes `post_graph_epoch` from `cause` (`osahr/runtime.py:960-962`). A forged segment can therefore inject outputs or alter the graph epoch and still replay cleanly. This is threat T2 for events, and it is closed only by the authenticator.

The existing audit export, `canonical_json(list(records))` (`osahr/persistence.py:124-127`), stays as it is. It is a one-way inspection format that uses the `"dataclass"` tag with module-qualified type names, so it is not a decode format. It is useful as an oracle: decoding a segment and exporting it must give exactly the export of the original records.

## 5. Test plan

### 5.1 Round-trip equality on real snapshots

- **Where the snapshots come from.** Collect them from the existing suites rather than from hand-built fixtures: a test helper wraps `Runtime.snapshot()` during a run of `tests/test_kernel.py`, `tests/test_stochastic.py`, `tests/test_advanced.py` and `tests/test_integrity_regressions.py`, and keeps every snapshot produced. The set must include all three schedulers; a snapshot with a pending internal event (after `peek_next_event_time()`, as in `tests/test_kernel.py:237-247`); an initialized next-reaction state with channels at infinite `planned_time`; a thinning audit with draws and a cursor; rules instantiated, disabled and removed by meta-rule events; non-empty external, adaptation and meta queues; output events; integer and float values in the same parameter maps; tuples and lists; sets; and `-0.0`. Each case is checked to occur at least once, so the corpus cannot quietly shrink.
- **For each snapshot `s`, assert:**
  1. `canonical_json(decode(encode(s))) == canonical_json(s)`.
  2. The recomputed `integrity_hash` is equal, and so are `graph.epoch` and the id allocator counter.
  3. `encode(decode(encode(s))) == encode(s)` byte for byte (determinism).
  4. Continuation equivalence: `Runtime.from_snapshot` on `s` and on the decoded copy, run both for a fixed number of steps, and compare `state_hash` after every step and the audit export of the two event logs. This also catches any hidden dependence on dict order.
- **Event segments.** For the event logs of the same runs: the audit export of `decode(encode(records))` equals the audit export of `records`; `Runtime.replay_deltas` over the decoded records reaches the same `state_hash`; and meta-rule records come back with `cause["rule_after"]` as a `Rule` whose hash is unchanged.
- **Migration.** The converted V1 fixture decodes to the same values that the pickle path gives today, which `tests/test_integrity_regressions.py:470-500` asserts field by field.

### 5.2 Refusals

Each case is refused with the decoder's single error type, and a canary proves that no code ran: `pickle.loads`, `pickle.Unpickler` and `builtins.__import__` are monkeypatched to raise or record for the whole test.

- One flipped byte inside the gzip stream; one changed JSON value with the gzip rebuilt.
- An unknown tag where V is expected, for example `["dataclass", "os.system", []]` or `["enum", ...]`.
- An unknown type name in a V container, for example `["mapping", "collections.OrderedDict", []]`.
- An unknown, missing or duplicate key in a record.
- An enum value outside its class; `["inf"]` in a field that does not allow it.
- Non-canonical numbers (`["int", "01"]`, `["int", "+1"]`, a hex float that does not re-encode identically) and a bare JSON float literal, `NaN` or `Infinity`.
- Unsorted mapping keys; duplicate set items.
- A pickle payload carrying a `__reduce__` gadget that would create a sentinel file, placed inside the data magic: refused, sentinel not created.
- A V1 or V2 pickle file given to the new `load_checkpoint`: refused, the message names the migration tool, and the file is not unpickled.
- An over-limit decompressed size from a small gzip input: refused before JSON parsing.
- Nesting deeper than the cap.
- A `match_id`, pending-event `integrity_hash` or snapshot `integrity_hash` that does not match its recomputation.
- A rule that fails the provenance check, such as a hazard text not present in the model, if open question 1 is accepted.

Hosted layer:

- An object changed and its database digest updated to match: refused at the manifest tag.
- A valid manifest from another revision or another cell placed in the row: refused at the binding.
- An unknown key id; a truncated tag.
- A test that runs a complete restore and commit cycle with `pickle` patched to raise, and asserts that the hosted module does not import `pickle`.

### 5.3 Fuzzing

- **Structure-aware mutation.** Start from the encoded corpus of section 5.1. Apply random tree mutations: drop or add keys, swap tags, change JSON types, substitute extreme integers, very long strings, deep nesting and duplicate keys. Feed each mutant to the decoder followed by `restore_runtime`. The only acceptable outcomes are a snapshot that passes `restore_runtime`, or the decoder's error type, or `ReplayError`. Any other exception, a time-limit overrun or a canary hit is a failure.
- **Canonical uniqueness.** For every mutant the decoder accepts, `encode(decode(t)) == t`.
- **Generated V values.** Random values drawn from the V grammar round-trip exactly.
- **Where it runs.** CI uses the standard library's `random` with fixed seeds and a bounded iteration count, so no dependency is added. Longer runs with a coverage-guided fuzzer, run locally and kept out of the package dependencies, are optional.

## 6. Effort and order of work

Estimates are for one engineer who knows the kernel.

| Step | Work | Estimate |
|---|---|---|
| 1 | V-grammar codec as the strict inverse of `canonicalize`, with limits and the single error type. Tighten `validate_state_value` to the V set (section 1.2). | 1.5 days |
| 2 | Record codecs for every type in section 1.3, decoding through constructors. The data envelope. `save_checkpoint` and `load_checkpoint` switched to the data format, with pickle loading moved to a legacy module. | 3 days |
| 3 | Event-segment codec (section 4), reusing step 2. | 1 day |
| 4 | Round-trip corpus, refusal tests and fuzz harness (section 5, kernel parts). | 2 days |
| 5 | Rule provenance check, if open question 1 is accepted. | 0.5 day |
| 6 | Migration tool, the converted V1 fixture, and the local grokcell store refusing pickle with a pointer to the tool. | 1 day |
| 7 | Hosted layer in #34: replace both `pickle` uses with the data codecs, add the manifest HMAC with key id and binding, reorder restore verification (section 3.4), hosted refusal tests. | 2 days |
| 8 | Release N+1: delete the legacy pickle module, the tool's pickle path and the pickle fixture test. | 0.5 day |

The total is about 11 to 12 days.

Order:

1. This design is reviewed and agreed. #34 stays waiting.
2. One kernel PR with steps 1 to 5. It changes `osahr/` and `tests/` only.
3. One PR with step 6.
4. #34 is updated with step 7 on top of the merged kernel PR. It is reviewed again as a whole, because its restore order and storage format both change.
5. Step 8 lands one minor release later.

Steps 2 and 3 can proceed in parallel once the kernel codec's interface is fixed.

## Open questions

1. **Rule provenance.** Should the provenance check of section 1.5 be mandatory in the first implementation, or follow later? It removes the only path by which a stored checkpoint can introduce expression text. Its cost is that a checkpoint can be restored only against the model, or a model with the same rules and templates, that produced it. `restore_runtime` already requires the same model hash (`osahr/snapshot_restore.py:37-38`), so the practical cost appears small.
2. **Key custody.** Which secret store holds the controller's HMAC key, and how rotation is run. This is a deployment decision. The design needs only that the API and database roles cannot read the key.
3. **Rollback witness.** Which monotonic witness, if any, closes T4: an append-only log, an object-store version listing check, or a controller-held counter. Until one is chosen, rollback by a database writer to an older valid revision remains possible and should be listed as accepted risk.
4. **Size limits.** Default caps for compressed size, decompressed size and nesting depth. They should be set from the largest snapshots in the test corpus with a generous margin, and be configurable per caller.
