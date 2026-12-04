# Clang + A2L integration: tracker

Branch: `feat/clang-integration` (from `docs/graphify-wiki`). Updated 2026-10-04.
Legend: DONE / PARTIAL / TODO / DECIDED.

## 1. Work packages

| ID | Topic | Status | Where |
|---|---|---|---|
| T1 | Branch + this tracker | DONE | `wiki/graphify-clang-integration-tracker.md` |
| T2 | Read sources, find hook points | DONE | `extract.py` hook before "Relativize source_file" |
| T3 | Test env + fixtures | DONE | `tests/fixtures/clang_toy/` (kku.c/.h, kku_out.c, toy.a2l); libclang via `pip install libclang` |
| T4 | Clang module | DONE (prototype) | `graphify/extractors/clang_c.py` |
| T5 | A2L scan + join | DONE (prototype) | `graphify/extractors/a2l.py` |
| T6 | Hook in `extract()` + config | DONE | hook, `graphify-clang.json`, and CLI flags `--clang --compile-commands --a2l --libclang` on `extract`/`update` (flags override the file; not remembered between runs) |
| T7 | `update` integration | DONE (toy) | second `graphify update` keeps all clang/A2L items |
| T8 | Registry wiring (`serve`, `affected`, `explain`) | DONE | findings 4, 7, 8, 11 |
| T9 | Tests | DONE | `tests/test_clang_integration.py` (12 pass); full suite: same 1233 failures before and after (pre-existing, environment) |
| T10 | Docs, Copilot instructions, push | TODO | |

## 2. The 12 findings (from `graphify-enrichment-compat.md`)

| # | Finding | Status | How |
|---|---|---|---|
| 1 | read+write edge lost | DONE | clang module emits one `reads_writes_var`; `read`/`write` context filters also keep `readwrite` |
| 2 | no `source_location` | DONE | nodes `L<n>`, edges `at=file:line` + `metadata.lines` |
| 3 | no `context` | DONE | `relations.context_for()` stamps every edge |
| 4 | `affected` ignores relations | DONE | `affected.py` defaults extended from registry (verified) |
| 5 | `update` wipes items | DONE | items are stamped `_origin="ast"` by `extract()`; rebuilt per file |
| 6 | A2L text not searchable | DONE | A2L description copied to `rationale` (verified: "oil temperature threshold") |
| 7 | metadata not printed | DONE | NODE line `kind= range= mask=`; `explain` and `get_node` print kind, A2L link, range, params; `explain` sorts writes > reads > calibration > axis > a2l before degree |
| 8 | question words | DONE | hints, intent terms, aliases from registry ("who writes X" infers context=write) |
| 9 | writer -> reader path | TODO | needs derived `feeds` edge or new command |
| 10 | absolute paths | DONE | ids and `source_file` root-relative |
| 11 | noise seeds (file node) | DONE | `_pick_seeds` drops file nodes when a real symbol also matched (walking `defined_in`/`includes` is moot: clang pass does not emit them) |
| 12 | hubs not expanded | DOCUMENTED | use `explain`/`get_neighbors`; add to Copilot instructions |

## 3. Design decisions

| Topic | Decision |
|---|---|
| Role of clang | Optional second pass; tree-sitter stays the base layer |
| Activation | `graphify-clang.json` in scan root, or `GRAPHIFY_CLANG_CONFIG`; absent config or libclang = skipped, extraction unchanged |
| Failure mode | Pass failure prints one line and extraction continues |
| `_origin` | clang and A2L items use `"ast"` so tier logic needs no change |
| Merge rules | Existing tree-sitter node: gap-fill `type`/metadata (existing keys win). New clang-only node: `source_extractor=clang_only`, honors `scope`. Edges added only when both endpoints exist |
| Calibration proof | Only pointers registered via `Bios_RegisterCalibrationData` (configurable) count as calibration access |
| Registry | `graphify/relations.py` is the one place for relation name, context, hint words, affected set |
| Ptr cache | `graphify-out/cache/clang_ptr_rom.json` so incremental runs know registrations from unchanged files |

## 4. Verified on the toy (end to end through `graphify update`)

| Check | Result |
|---|---|
| Clang pass | 2 C files, +13 nodes, +23 edges |
| A2L join | 4 characteristic matches, 1 measurement |
| `query "oil temperature threshold"` | finds A2L characteristic and code field |
| `query "who writes Kku_Anf"` | context=write inferred, `reads_writes_var` edge with `at=kku.c:L18` |
| `affected Kku_Anf` | lists the readers/writers |
| `diagnose multigraph` | 38 raw edges in, none lost |
| Registration args | no spurious `reads_var` on the ROM struct |

## 5. Known limitations

| Limitation | Note |
|---|---|
| Header-only change | `update` does not re-parse C files unless a `.c` changed; use `update --force` |
| Stale A2L entries | removed only by a full extract |
| `kind=` for tree-sitter-only nodes | tree-sitter nodes have no `type`, so only enrichment nodes show it |
| Only `.c` files are translation units | headers are parsed through their `.c` |
| Not yet run on a real-size project | prototype verified on the toy only |

## 6. Open items

- Finding 9: writer -> reader path (`feeds` edge or direction-aware command)
- Run on a real-size project (first real `compile_commands.json`)
- `.github/copilot-instructions.md` text, push, optional PR to `current-v8` only if asked (T10)

## 7. First real run fell back to tree-sitter (reported 2026-10-04)

| Likely cause | How the pass now tells you |
|---|---|
| No `graphify-clang.json` / no `--clang` flag | prints `clang pass OFF (tree-sitter only): no graphify-clang.json in <root>` |
| `libclang` not installed in the Python that runs graphify (venv / pipx / uv tool) | `clang-check` shows the exact interpreter and the `pip install` line |
| libclang DLL not found (Windows) | `clang-check` FAIL line; set `"libclang": "C:/.../libclang.dll"` in the config |
| `compile_commands.json` path wrong | `clang-check` FAIL line |

Run `graphify clang-check <project root>` first. Minimal `graphify-clang.json` in the project root:

```json
{
  "compile_commands": "compile_commands.json",
  "a2l": "path/to/file.a2l",
  "libclang": "optional path to libclang.dll / .so"
}
```

## 8. Extractor choice and debugging (added 2026-10-04)

| Option | How | Effect |
|---|---|---|
| `tree-sitter` | `--extractor tree-sitter` / `"extractor": "treesitter"` / `GRAPHIFY_EXTRACTOR=tree-sitter` | clang pass skipped; original Graphify behaviour |
| `both` (default) | `--extractor both` / `--clang` / config present | tree-sitter first, clang enriches and adds |
| `clang` | `--extractor clang` / `"extractor": "clang"` | tree-sitter symbol nodes (and their edges) of every C file clang parsed are replaced by clang's. File nodes and file-to-file `imports` stay. A C file clang cannot parse keeps its tree-sitter symbols and is listed in a warning. Non-C languages stay tree-sitter. |

| Debug | How | Output |
|---|---|---|
| Verbose trace | `--clang-debug` / `"debug": true` / `GRAPHIFY_CLANG_DEBUG=1` | stderr + `graphify-out/clang_debug.log` |
| Report | same switch | `graphify-out/clang_report.json` |

The trace and report show: config source, extractor, per-file compile-flag source (`compile_commands` / `extra_args` / default), every clang error with file:line:col, pointer registrations found, member accesses ignored because the pointer is not registered, per-file node/edge counts, tree-sitter nodes removed (clang mode), A2L parse counts, unmatched code fields and unmatched A2L characteristics.

Known limit of `clang` mode: type-stub nodes with no source file (e.g. typedef names) stay from tree-sitter; a header only partly visible to clang loses tree-sitter symbols that clang never referenced.

## 9. First real run, 38,761 files (2026-10-04)

| Observation | Meaning / action |
|---|---|
| `clang pass OFF` | no `graphify-clang.json` found; user's compile DB is named `compile_commands_full.json` (set `"compile_commands"` accordingly) |
| 214 files with syntax errors | tree-sitter has no preprocessor; macro-heavy / compiler-specific C (headers especially) trips it. Message only named 5 files, so `graphify-out/syntax_errors.txt` now lists all, with counts per extension |
| Headers are extracted by tree-sitter | yes (`.h` is scanned as C). Clang reads headers through the `.c` files that include them, with the real preprocessor |

## 10. Preprocessing problems (reported 2026-10-04: "clang still has issues")

| Cause | Fix in code |
|---|---|
| Relative `-I` in `compile_commands` resolved against the wrong folder (the entry's `directory` was ignored) | include paths (`-I -isystem -iquote -include ...`) are now resolved against the entry's `directory` |
| Build-tool flags libclang chokes on (`-o`, `-MD`, `-MF`, `-c`) | removed |
| `@file.rsp` response files | expanded |
| Cross-compiler-only flags (`-mcpu=...`) | config `drop_args` (prefix match) |
| Missing defines / target / extra include folders | config `append_args` (relative `-I` is relative to the config file) |
| Which header is missing? | `clang_report.json` -> `missing_includes_top`, plus a PREPROCESSING warning in the debug log |
| One file at a time | `graphify clang-check . --file path\to\x.c` prints exact arguments, every error, missing headers |

## 11. Hop depth (asked 2026-10-05)

| Surface | Depth control | Default / limit |
|---|---|---|
| `graphify query` (CLI) | `--depth N` (new) | default 2, range 1-6 |
| MCP tool `query_graph` (what the AI calls) | `depth` argument | default 3, capped at 6 in `serve.py` (`_tool_query_graph`) |
| `graphify affected` | `--depth N` | default 2 |
| Output size | `--budget N` / `token_budget` | default 2000 tokens; more hops need a bigger budget |
| Hubs | not expanded through unless they are a start node (degree >= max(50, p99)) | `_bfs` / `_dfs` in `serve.py` |

## 12. Syntax errors, md files, ignore (asked 2026-10-05)

| Observation | Meaning / action |
|---|---|
| Tree-sitter syntax errors: .c=74, .h=140 | expected for embedded C (no preprocessor, compiler extensions); `syntax_errors.txt` now also shows the failing source line (`>> ...`) |
| Clang runs after tree-sitter, not instead | tree-sitter pass still runs on every file; in `clang` mode its C symbols are replaced afterwards (speed-up option: skip tree-sitter for C files in clang mode: TODO, ask user) |
| `.md` files are extracted | `update` adds docs that have an AST extractor (markdown) to the code list; exclude via `.graphifyignore` |

## 13. File-level connections (reported 2026-10-05)

| Observation | Cause | Fix |
|---|---|---|
| KKU `.c`/`.h` not connected to other modules; many headers floating | tree-sitter resolves `#include "x.h"` only next to the including file (no `-I`), so cross-folder includes become dead placeholders | clang pass now emits file -> file `imports` edges from `tu.get_includes()` (real `-I` resolution); `metadata.resolved_by=clang` |
| `ext_*` header nodes on kku.c | tree-sitter placeholder for includes it could not resolve | `extractor=clang`: tree-sitter `imports` of every includer clang saw are replaced; orphaned `ext_*` nodes removed. `both`: clang edges added, tree-sitter ones kept |
| Headers outside the scan root | no file node exists | edge skipped; scan the parent folder or accept |

## 14. Module view and connectivity check (asked 2026-10-06)

| Topic | Status |
|---|---|
| New `graphify focus "<path or label>" [--depth N] [--max-degree N] [--out DIR]` | DONE: cuts a module subgraph (default 1 hop, hubs not expanded) to `graphify-out/focus/<name>/graph.json`, prints inside/outside edge counts by relation, ext_* count, file nodes with no `imports` edge |
| User still sees unrelated nodes and kku files unconnected after include fix | OPEN: needs `focus` output + `clang_debug.log` line `clang include edges added` from the user's run |

## 15. Missing `contains` edges (reported 2026-10-06)

| Cause | Fix |
|---|---|
| clang pass looked up file nodes by a derived id (`parent_stem`), but tree-sitter file ids are still absolute-path based at hook time: lookup failed silently. `clang` mode dropped tree-sitter's `contains` edges and added almost none back; `both` mode never added them for variables | file nodes are now found by `source_file` (`_file_id_map`); contains edges added for functions and variables in both modes. Test `test_contains_edges_for_functions_and_variables` |

## 16. Orphan nodes from headers (reported 2026-10-06)

| Cause | Fix |
|---|---|
| Clang walks every top-level declaration of every included (non-system) header; each `extern T x;` became a variable node, even when nothing used it -> large orphan clouds around a module | top-level non-definition variable declarations are skipped; a variable becomes a node only when it is defined in a parsed file or referenced by a function (read/write). Count in debug log: `extern declarations in headers not turned into nodes`. Test `test_unused_extern_declarations_in_headers_do_not_become_nodes` |
| Still open | tree-sitter nodes for the same headers (`both` mode, or headers outside clang's reach); function prototypes are only added when called |

## 17. One file node per included header (reported 2026-10-06)

| Observation | Cause | Fix |
|---|---|---|
| Symbols from included headers had no `contains` edge to their header; old standalone clang graph had a node per header | clang pass could only link to file nodes tree-sitter had made; headers outside the scan root or not in the scan had none | `_ensure_file_nodes`: every non-system file clang saw (every include, every symbol source) gets a file node if missing, in or out of the scan root; `contains` and `imports` edges then attach. Debug log: `clang added N header/file node(s)...`; summary line `+N file nodes` |
| Symbol ids contained the machine path for out-of-root headers | `stem()` used the absolute path | out-of-root files get portable `ext_<dir>_<file>` ids |
| System headers | not wanted | path heuristic (`/usr/include`, mingw, Windows Kits, Program Files, `-isystem` dirs). Add markers if your compiler lives elsewhere |

## 18. Header declarations (reported 2026-10-06; reverses part of section 16)

| Observation | Decision |
|---|---|
| Only headers' symbols that kku uses had `contains`; everything else a header declares was missing | the user wants the old standalone-graph behaviour: a header contains ALL it declares |
| Fix | config `header_declarations` (default `true`): top-level `extern` variables and function prototypes of every non-system header become nodes (decl-only) with `file --contains--> symbol`. A declaration with exactly one definition in the scan is merged into the definition (so it then belongs to the defining `.c`). `false` = previous behaviour (only referenced/defined symbols) |
| Cost | more nodes (every declaration of every included header); use `graphify focus` for module views |

## 19. Duplicate nodes `ext_*` vs normal (reported 2026-10-06)

| Observation | Cause (inferred; needs the user's log to confirm) | Fix |
|---|---|---|
| Same symbol twice: normal node + orphan `ext_src_vwh_vwh_flagrdlock` | header declaration (clang, decl-only) not merged with the definition when the definition node exists under another id (tree-sitter-made, or defined in a file clang did not parse) | `_unify_declarations`: a decl-only clang node whose label matches exactly one existing symbol node is merged into it (edges re-pointed). Survivors carry `metadata.declaration_only=true`. Ambiguous (several definitions) are left alone |
| `ext_` ids at all | header lies outside the scan root, or its path resolves differently | debug log lists up to 5 such files (`project files OUTSIDE the scan root`); scan a higher folder if they belong to the project |

## 20. Same label, two ids (user data, 2026-10-06)

| Data | Reading |
|---|---|
| `ext_src_vwh_vwh_flagrdlock` and `c_001_fahrzeug_..._03_swfunktion_ku_kku_src_di_vwh_src_vwh_vwh_flagrdlock`, same label | first = clang declaration node (out-of-root or decl-only form), second = a node whose id still carries the absolute machine path (tree-sitter / definition form) |
| Fix 1 (commit "merge header declarations") | declaration merged into a uniquely named existing symbol |
| Fix 2 | candidates grouped by root-relative source file (abs/rel forms of one file count once); several definers: the file with the same stem as the header (vwh.h <-> vwh.c) wins |
| Diagnostic | `graphify focus ...` now prints `symbols with the same label more than once` with ids and source files |
| Still unexplained | why one id keeps the absolute machine path after extract()'s id canonicalisation: needs that node's `source_file` from the user's graph.json |

## 21. Read/write classification (found 2026-10-08)

| Pattern | Was | Now |
|---|---|---|
| `g_x++` / `--g_x` | `reads_var` | `reads_writes_var` |
| `g_arr[i] = v`, `g_st.f = v` | `reads_var` | `writes_var` (follows `.member` / `[i]` on arrays and structs; stops at pointers) |
| Assignment inside a macro (`SETV(v)`) | `reads_var` (token offsets unreliable in expansions) | `writes_var` (operator kind read from libclang) |
| `&g_x` / `p = &g_x; *p = v` | `reads_var` | `reads_var` + `metadata.address_taken=true` (cannot be attributed statically) |
| Not detectable | | writes through pointers, code in inactive `#ifdef`, files outside the compile DB |

## 22. Arrow direction in graph.html (found 2026-10-08)

| Item | Result |
|---|---|
| Symptom | `calls`, `contains`, `imports` drawn backwards; `graph.json` was correct |
| Cause | graph.json is loaded as an undirected graph (endpoint order lost); renderers read `_src/_tgt` |
| Fix | `graphify export` and the shared `load_node_link_graph` stamp `_src/_tgt` from `source/target` |
| Check | every edge of `graph.html` compared with `graph.json`, all relations, all paths (`update`, `update --no-cluster`, `export html`): 0 mismatches |

## 23. Module slicing: `graphify focus` (2026-10-08)

A slice is a view of the finished full graph; nothing is re-parsed.

| Part | Rule |
|---|---|
| Inside | nodes whose `source_file` contains the pattern(s) (`--match path`, default); `--exclude` removes |
| Hop | `calls`: one edge. `data`: function -> variable -> function (the variable is pass-through, not a hop) |
| Direction | `in` = upstream (callers, writers of variables read); `out` = downstream (callees, readers of variables written); a node found upstream keeps going upstream |
| Variable interface | variables the module reads (`in`) / writes (`out`) are always shown as `shared` |
| Border | outside functions at the last hop: shown, not expanded; reasons in `focus_report.json` |
| Fan-out | more than `--fanout` (default 30) neighbours of one expansion: one `stub` node |
| Structure | module files + their `contains`; DIRECT includes of module files only (`--no-includes` drops); `contains`/`imports` are never followed outward |
| `reads_writes_var` | counts as reader and writer |
| `address_taken` | flagged on the variable node and listed in the report |
| Colours | role -> community: inside, border, shared, include, attached, stub |
| Legacy | `--flow all` = old N-hop expansion over every relation |
| Config | `--config focus.json` (`include`, `exclude`, `flow`, `direction`, `depth`, `fanout`, `match`, `includes`) |

## 24. Static vs global vs extern variables (2026-10-08)

| Variable | Before | Now |
|---|---|---|
| `static int s;` in a.c | `declaration_only=true` (wrong), contained by a.c | definition: `metadata.storage=static`, `defined_in=a.c`, contained by a.c (`role=definition`) only; same name in b.c is a separate node |
| `int g;` in a.c + `extern int g;` in g.h | one node in g.h, `declaration_only=true` (wrong), a.c not linked | `storage=global`, `defined_in=a.c`; contained by g.h (`role=declaration`) AND a.c (`role=definition`) |
| `extern int x;` never defined in a parsed file | declaration-only | unchanged: `declaration_only=true`, contained by the header only |
| Cause | libclang reports a tentative definition (`int g;`) as `is_definition()==False` | non-extern file-scope variable counts as a definition |
| `graphify focus` | owner = declaring file | a variable also belongs to the module that DEFINES it (`defined_in`) |

## 25. What the AI sees, and `explain --inputs` (2026-10-09)

| Command | Chooses | Prints |
|---|---|---|
| `explain X` | X + direct neighbours (1 hop), max 20, ordered write, read, calibration, axis, a2l, others | node facts, then `-->`/`<--` neighbours with `file:line` |
| `query "..."` | up to 3 scored seeds, BFS to `--depth` (default 2), hubs not expanded, ~2000-token cut (nodes first, then edges) | `NODE` and `EDGE` lines |
| `explain F --inputs [--depth N --fanout N --budget N]` | upstream data slice from F (`slice_graph`, `direction=in`, variable = pass-through) | params, callers, per input variable its writers with `file:line`, calibrations; hop by hop |

| Newly printed fact | Where |
|---|---|
| `storage`, `defined_in`, `decl_only` | `NODE` lines, `get_node`, `explain` |
| contains `role=declaration|definition`, `address_taken` | `EDGE` lines, `explain`, `get_neighbors` |
| `Address: taken` | `explain` / `get_node` for a variable whose address is taken |

| `--inputs` rule | Behaviour |
|---|---|
| Hop 1 | always complete |
| Deeper hop | printed only if the whole hop fits the budget, else "stopped after hop k" |
| Variable without writer | says so (pointer write, inactive `#ifdef`, outside compile DB, external input) |
| Read-modify-write | "also written by F itself" |
| Callees | not shown (outputs, not inputs) |

## 26. Slicing one function: `graphify focus --function` (2026-10-13)

| Item | Behaviour |
|---|---|
| Command | `graphify focus --function "Kku_Main" [--depth N] [--flow ...] [--direction ...] [--fanout N] [--graph P] [--out DIR]` |
| Selector | exact: `name`, `name()`, `path/file.c::name` or node id (no substring; a variable is not accepted) |
| Ambiguous name | lists the candidates (file + id) and exits 1, never guesses |
| Defaults | `--flow calls,data,calibration`, `--direction both`, `--depth 1` (a module keeps `calls,data`) |
| Slice | inside = the function; shared = its variables/calibrations; border = callers, callees, writers, readers; no headers |
| Output | same as module slicing: `graph.json`, `.graphify_labels.json`, `focus_report.json` (`graphify export html --graph ...`) |
| Not supported | `--flow all` (legacy) with `--function` |

## 27. Parameter databank (first prototype: one dataset)

| Item | Detail |
|---|---|
| Module | `graphify/params.py` - `.par` parser, SQLite databank (`params.db` next to `graph.json`), printing |
| Link key | A2L characteristic name = `metadata.a2l_characteristic_name` (axes via A2L `axis_references`, bits via parent + `.bitN`) |
| Import | `graphify params import FILE.par --name SET [--a2l FILE.a2l\|.json] [--project --variant --version] [--db PATH]` |
| Import report | `params_import_<SET>.json`: not_in_a2l, a2l_without_value, kind_vs_a2l, axis_missing, shape_vs_axis (rows = Y axis, cols = X axis), enum_issues (label vs `COMPU_VTAB`), unparsed lines, duplicates |
| Show | `graphify params show NAME [--dataset SET]`, `graphify params list` |
| AI output | `graphify explain F --inputs --dataset SET` prints the value under each calibration; scalar/enum 1 line, curve/map as table with axis values up to 64 cells, larger as summary + fetch hint |
| Compare | Not built yet (later: `params diff`, numeric by physical value, enum by raw + label change) |
| Assumptions | Row-major map order (checked only through the axis counts); raw first, physical second; no string parameters |
| Not static | Writes through pointers, inactive `#ifdef` code, files outside the compile DB |

## 28. `--par` in the extraction flow + A2L / PAR / code coverage report

| Item | Detail |
|---|---|
| Flags | `graphify update . --clang --a2l X.a2l --par X.par [--par-name SET]` (also keys `par`, `par_name` in `graphify-clang.json`) |
| Step | after the A2L join the `.par` is imported into `graphify-out/params.db`; failures only warn, extraction never breaks |
| Report | `graphify-out/param_coverage.csv` (`;`-separated, Excel-ready) + `param_coverage.json` + `params_import_<SET>.json` |
| Columns | name, kind (CHAR/AXIS), A2L yes/no, PAR yes/no, CODE yes/no, status, code nodes, note |
| CODE means | a code node joined to the A2L name (`a2l_characteristic_name` / `a2l_axis_pts_name`), or an unmatched `calibration_field` for names the A2L lacks |
| PAR means | entry in the `.par`; `Parent.bitN` counts for `Parent` |
| Status | ok / no value in PAR / not found in code / A2L only / not in A2L / PAR only / code only |
| Notes | A2L symbol the code should contain; "looks the same (case/index differs) - join missed it"; "A2L has 'X' (spelling differs)" |
| Needs | the coverage report needs `--a2l` as well; without it only the values are stored (warning) |

## 29. Struct calibration variables (A2L `variable_ko.x`, `variable_ko.y`)

| Item | Detail |
|---|---|
| Cause | Code has the struct variable `variable_ko`; the A2L has its members as separate characteristics. Member accesses on a struct that is not a registered calibration pointer are not code nodes, so the exact-name join found nothing |
| Fix | `join_a2l` links a still-unmatched `variable` node to every A2L characteristic whose symbol starts with `<name>.` or `<name>[` (edge `mapped_to_a2l_characteristic`) |
| Node metadata | `a2l_members` (up to 200 names), `a2l_member_count` |
| Stats | `struct_variables`, `struct_members`; these characteristics no longer appear in `unmatched_a2l` |
| Coverage report | CODE = yes, `code_nodes` shows `[struct: member not tracked]` |
| `explain --inputs --dataset` | a struct variable prints the values of up to 12 members |
| Limit | Which member a function reads is not known (member-level tracking would need the member path on the `reads_var` edge) |

## 30. Unresolved array indices (`ptr->parameter_ko[i][j]` vs 4 A2L element characteristics)

| Item | Detail |
|---|---|
| Situation | Code reads `parameter_ko[idx_x][idx_y]` with run-time indices; the A2L has one characteristic per element |
| Extractor | A non-constant index is expanded over the array size for the first index only; the rest stays `?` (e.g. `...parameter_ko[0][?]`, edges AMBIGUOUS) |
| Join | `join_a2l` matches such a calibration field against still-unmatched A2L symbols: both sides are split into tokens (`.`, `[`, `]`), `?` matches any token, the token count must be equal; spelling `x[1][2]` and `x.1.2` give the same tokens |
| Node metadata | `a2l_members` (matched names), `a2l_member_count`, `a2l_member_kind = index` |
| Stats | `index_fields`, `index_members`; matched symbols leave `unmatched_a2l`, the field leaves `unmatched_code` |
| Coverage report | CODE = yes, note `[index not resolved]` |
| Not covered | Code index that folds to a number while the A2L element carries a symbolic name (enum/name index like `[DS]`): the tokens differ, so it stays unmatched. Needs an enum map |

## 31. Integer suffix in constant indices (`Tab[0][0u]` vs A2L `Tab[0][0]`)

| Item | Detail |
|---|---|
| Symptom | Code node `CalibrationROM.Torque_Default_ko[0][0u]` never matched the A2L symbol `CalibrationROM.Torque_Default_ko[0][0]`; the A2L members only hung on the ROM struct variable (`a2l_members`) |
| Cause | `_resolve_access_path` copied the raw literal token for a constant index (`0u`, `1UL`, `0x1`); `_eval_int` already stripped suffixes but was not used there |
| Fix | A constant index is written as the plain decimal number |
| Effect | Exact join works for these fields (`a2l_characteristic_name` set, one edge per element) |
| Note | The struct-variable link (section 29) hid this: the coverage report showed CODE = yes with `[struct: member not tracked]`. After the fix those parameters are linked through the code node itself |

## 32. Struct fallback removed; every A2L node is kept

| Item | Detail |
|---|---|
| Removed | Section 29's fallback (linking a struct variable to all A2L characteristics below it, `a2l_members` on the variable). It made unmatched A2L entries look matched |
| New rule | `join_a2l` always creates a node for EVERY A2L characteristic (`a2l_characteristic`) and axis (`a2l_axis`), matched or not (axis edges included) |
| Flag | `metadata.code_matched` = true when a code node points at it (`mapped_to_a2l_characteristic` / `mapped_to_a2l_axis_pts`), else false |
| Kept | Unresolved-index match (section 30): it links real code nodes (`...[0][?]`) to element characteristics |
| Coverage report | A2L-only rows get the note `code has variable 'X', but no access to this member was found` when the struct variable exists in code |
| Cost | Graph size grows by the number of unmatched A2L entries |
| Later | Merge code and A2L nodes into one parameter node (planned, not now) |

## 33. New mapping: one code node per variable, indices and mask off the name

Supersedes the per-element handling of sections 30 and 31 (expansion over the array size, `[?]` paths, wildcard match, suffix fix). Struct fallback (section 29) stays removed.

| Item | Detail |
|---|---|
| Code node | One `calibration_field` per variable path with all `[..]` removed: `Cal.Tab_ko`. Struct/member names stay (`Cal.var_ko.x` and `.y` are two nodes). No copies per element, no `[?]` |
| Index of a read | On the read edge (`reads_calibration_field`): `metadata.index` = list of distinct texts, e.g. `["[0][1]", "[i]"]` (constants folded: `0u`, `0x1` -> `0`; run-time expressions keep their text). Read edges are EXTRACTED (certain at variable level); a run-time index is only visible as its text (`[i]`) |
| Bit mask | Not a separate node any more (`Flags#2`): `metadata.mask` list on the read edge |
| A2L key | `SYMBOL_LINK` (or link-map symbol), CANape `._0_` -> `[0]`, then split into plain name, index text, `#mask` (`split_symbol`). Whole-table types (CURVE, MAP, CUBOID) already arrive without the trailing index |
| Join | Plain code name == plain A2L name. One code node -> every A2L entry with that plain name (`mapped_to_a2l_characteristic` / `mapped_to_a2l_axis_pts`) |
| On the link | `metadata`: `characteristic` (A2L name as text), `index` (e.g. `[1][0]`), `mask` |
| On the code node | `a2l_members` (A2L names as text, max 200), `a2l_member_count`; if exactly one entry matched also `a2l_characteristic_name`; `a2l_range` over all entries; `a2l_axis_members` for axes |
| Unchanged | All A2L nodes are kept (`code_matched` flag); measurements still use `resolve_a2l_key`; `.par` matching by A2L name; coverage report columns |
| Display | `explain` / `query` edge lines show ` index=[..] mask=..` |
| Re-extract | Node ids of calibration fields changed (no index/`#mask` in the id): delete `graphify-out` and extract the full repo |

## 34. Calibratable symbols have two parts

| Item | Detail |
|---|---|
| Rule (from the project) | A calibratable variable's symbol always has at least two parts (`kwsapp_rom.variable`); a non-calibratable one is the variable label alone |
| Join | A code node links to A2L characteristics / axis points only when its plain name contains a `.`. A plain variable never links to a characteristic (it can still get `calibration_ref` from a measurement) |
| Coverage report | An A2L characteristic or axis whose symbol has a single part gets the note `A2L symbol has a single part ... - check` |

## 35. Rule of section 34 relaxed

| Item | Detail |
|---|---|
| Project fact | No ROM struct in the symbol means "not calibratable, but measurable"; it is a normal case |
| Join | The two-part restriction is removed again: a code node links to A2L characteristics / axis points by plain name, with or without a `.` |
| Coverage report | The note `A2L symbol has a single part ... - check` is removed. The note `code has variable 'X', but no access to this member was found` appears only for struct members (a `.` in the plain symbol) |
| Note kept | A2L entries whose symbol has no struct get the neutral note `no struct (plain variable, measurable)` in `param_coverage.csv` |

## 36. Prefix match: A2L symbol longer than the code path

| Item | Detail |
|---|---|
| Case | A2L `abc_rom.variable.an`, C code reads `abc_rom.variable`: the member `.an` does not exist in the C code, so no exact match is possible |
| Rule | After the exact join, every still-unmatched A2L entry links to the LONGEST code `calibration_field` path that is a prefix at a `.` boundary (`abc_rom.variable` of `abc_rom.variable.an`). The ROM struct variable (`abc_rom`) is never a target; an exact match always wins |
| Link | `metadata.via = prefix`, `metadata.suffix = .an` |
| Code node | `a2l_members` (merged with exact ones), `a2l_prefix_members` |
| Coverage report | CODE = yes, code_nodes text `[prefix match: A2L symbol is longer than the code path]`. The member note now reads `ROM struct 'X' is in the code, but no code access to this member was found` |

## 37. Whole-struct reads expand to member nodes (type-based)

- Trigger: a calibration path whose C type is a struct/union is read as a whole (`f(ptr->Feh)`, `&ptr->Feh`).
- The header type is walked with libclang (`get_fields()`): nested structs, arrays of structs, anonymous struct/union (flattened), bit-fields as leaves.
- Each leaf gets a `calibration_field` node `<path>.<member path>` (no array indices), `from_struct_type` metadata.
- Edges: function -> member `reads_calibration_field`, confidence `INFERRED`, `via: struct_type`; base -> member `exposes_calibration_field`.
- Direct member reads (`ptr->Feh.flag.Bit`) are not expanded.
- Limits: depth 10 (`_MAX_STRUCT_DEPTH`), 500 leaves per type (`_MAX_STRUCT_MEMBERS`); truncation flagged as `members_truncated` on the base node.
- Prefix match (section 36) stays as fallback.


## 38. Coverage report read a capped list (fix)

- Symptom: struct with many elements x bits; only the first ~200 A2L entries (alphabetical) showed as found in code, the rest "not found in code" although the edges existed.
- Cause: `coverage_rows` used `a2l_members` on the code node, which is cut to `MAX_STRUCT_MEMBERS` (200).
- Fix: `coverage_rows(..., edges)` also reads `mapped_to_a2l_*` edges (complete). Node lists stay capped (display only).

## 39. Nested brackets in a run-time index (fix)

- Case: `Ptr->feh_ko[Tab[i].s.FID]`. The old regex `\[[^\]]*\]` stopped at the first `]` and left `.s.FID]` in the node path (`Rom.feh_ko.s.FID]`), so it never matched the A2L symbol `Rom.feh_ko._79_`.
- Fix: `split_index_groups()` matches brackets in pairs; used for the node path, the index text and the `"." in path` checks.
- Index text is now compact (`[Tab[i].s.FID]`, not `[Tab [ i ] . s . FID]`).

## 40. Union members: `P.Gesamt` in code, `P.Bits.Gang_07` in A2L

- Clang: when the read member is a field of a union, `_note_union` records the sibling paths (`union_aliases`, leaves of struct siblings via the header type) and the mask(s) of the reads (`union_masks`, `union_unmasked` if some read had no constant mask).
- Join (before the prefix pass): alias paths are looked up among the A2L characteristics; if every read had a mask, only the entry whose bit mask equals it is linked, else all entries. Link metadata `via: union`, node metadata `a2l_union_members`, stats `union_links`.
- Coverage note: `[union match: same storage through a sibling union member]`.
- Needs a constant mask (`1u << ENUM` folds; a run-time shift gives all bits of the member).

## 41. Function header comments (step 1 of descriptions)

| Item | Detail |
|---|---|
| Source | `cursor.raw_comment` (libclang). Doxygen-style `/** */` and `///` above the function are read by default; plain `//` and `/* */` are NOT (they need `-fparse-all-comments` in `extra_args`) |
| Parser | `graphify/comments.py`: handles `Funktion:` / `Function:`, `Parameter:`, `Rueckgabe:` / `Return:` blocks, `<br>`, dash rules; a comment without sections gives only summary + comment |
| Node metadata (function, definition and header prototype) | `summary` (first sentence, <= 200 chars), `comment` (cleaned, <= 1500), `comment_params` {name: text}, `comment_returns`, `comment_source: code` |
| `explain` / `get_node` | `Summary:`, `Param doc:`, `Return doc:` lines |
| `explain F --inputs` | `Summary:` of F in the head; each writer gets its summary on the next line (capped to 120 chars) so the producer need not be opened |
| Not yet | variables / macros / struct members; wiki pages; generated summaries |

## 42. Raw doxygen comment as its own attribute (`doxygen`)

| Item | Detail |
|---|---|
| Attribute | `metadata.doxygen` = the comment exactly as libclang returns it (delimiters included). No comment: the key is absent. `doxygen_truncated: true` if cut at 8000 chars. |
| What counts | doxygen forms only: `/** */`, `/*! */`, `///`, `//!`, trailing `/**< */`, `///<`. Plain `//` and `/* */` stay missing (default libclang behaviour) |
| Where it is stored | function nodes (definition, header prototype, callee), global variable nodes, `calibration_field` nodes (the comment of the struct member the access ends in; for an expanded struct, the comment of each leaf member) |
| Redeclarations | comment on an `extern` declaration in a header is found for the variable defined in the .c file (libclang looks at all redeclarations) |
| No nodes yet for | macros, typedefs, struct/enum types, enum constants, struct members that are never read: nothing to attach to |
| Unchanged | `summary`, `comment`, `comment_params`, `comment_returns` (parsed form, functions only, section 41) stay as they are |
| Not printed yet | `explain` / `--inputs` do not show `doxygen`; read it from `graph.json` |

## 43. Parsed comment fields switched off (2026-10-25)

| Item | Detail |
|---|---|
| Inactive by default | `summary`, `comment`, `comment_params`, `comment_returns`, `comment_source` (section 41) are no longer written |
| Switch back on | `"parse_comments": true` in `graphify-clang.json` (`ClangConfig.parse_comments`) |
| Still active | `metadata.doxygen` (raw text, section 42) |
| Code kept | `graphify/comments.py`, `_comment_meta`, the `Summary:` lines in `explain` / `--inputs` (they print nothing when the fields are absent) |

## 44. One source of truth: A2L facts only on A2L nodes (2026-10-27)

| Item | Detail |
|---|---|
| Decision | Option A: keep code nodes and A2L nodes separate, no merging; no fact is stored twice |
| Code node (`calibration_field`) | code facts only: `calibration_path`, `accessed_via`, `doxygen`, `from_struct_type`, `union_aliases`/`union_masks`, `calibration_ref` (measurements have no node), plus the counts `a2l_member_count` / `a2l_axis_member_count` |
| Removed from the code node | `a2l_members`, `a2l_axis_members`, `a2l_prefix_members`, `a2l_union_members`, `a2l_characteristic_name`, `a2l_axis_pts_name`, `a2l_range`, and the A2L description copied into `rationale` |
| A2L node | all A2L facts (type, `min`/`max`, symbol, axes, description, `code_matched`) |
| Link edge | `index`, `mask`, `via`, `suffix`, and the A2L name as text (`characteristic` / `axis`) |
| New module | `graphify/a2l_links.py`: `code_links`, `graph_links`, `link_names`, `single_key`, `link_range`; every consumer reads the facts through the links |
| Consumers changed | `explain` (A2L characteristic / axis / Range lines), `get_node`, NODE `range=` in `query`, `explain --inputs` (range, values lookup), coverage report, `join_a2l` statistics |
| Side effects | the 200-name cap on the node is gone (it caused the 200-mapped bug); the A2L description is found by searching the A2L node, no longer on the code node |
| Re-extraction | needed; a graph from before still has the old fields, and `explain` then shows no A2L lines for those nodes |

## 45. `graphify swdoc`: software documentation as an Obsidian vault (first draft, 2026-10-28)

| Item | Detail |
|---|---|
| Command | `graphify swdoc "<path substring>" [--exclude P] [--module NAME] [--graph PATH] [--out DIR] [--dataset SET] [--db PATH] [--mermaid] [--prune]`; also `graphify export swdoc ...`. The old `export obsidian` / `export wiki` are unchanged. |
| Code | `graphify/swdoc.py` (pure functions over the node-link dict; `run_swdoc` = command line). Uses `a2l_links` (A2L facts through links), `inputs._loc`, `focus._norm`, `params.describe` (values), `comments.parse_function_comment` (summary for neighbours), `export._obsidian_safe_stem`, `paths.write_text_atomic`. |
| Scope | One module = functions that have a definition in files whose path contains the text; plus every variable they read/write, every calibration they read, the axes of those, and border notes for connected functions outside the module (header prototypes included). ROM pointers and ROM structs are plumbing and get no note. |
| Folders | `functions/`, `variables/`, `calibrations/`, `axes/`, `border/`, `modules/`, `_HOME.md` |
| Function note | frontmatter; doxygen text as written; parameters; waterfall: inputs (variables with writers + producer summaries, hop-2 callout, calibrations with A2L name, index/mask, type, range, dataset value, link kind, callers), this function (counts), outputs (variables with readers, callees); optional Mermaid diagram; documentation placeholders; source facts; My notes |
| Calibration note | member doxygen, struct parent/members, A2L entry table (index, mask, type, min/max, link, axes), values block from the dataset, readers (index, mask, confidence) |
| Names | note name = label without `()`; a clash gets the file or the type as suffix; no `[[a|b]]` aliases (they break tables) |
| Safety | manifest `.graphify_swdoc_manifest.json` (file -> module); a file graphify did not create is never overwritten; the text under `<!-- graphify:user-block` is kept on re-export; `--prune` removes only this module's notes that were not generated again |
| Not yet | A2L-less variable measurement table, module diagrams, canvas, doxygen for macros/types, generated summaries, link to the original `export obsidian` conventions (tags are kept: `graphify/<type>`, `module/<name>`) |

## 46. Encoding of comments (`fÃ¼r` fix)

| Item | Detail |
|---|---|
| Cause 1 | libclang binding decodes strict UTF-8; a Latin-1/cp1252 source raised `UnicodeDecodeError` and the comment was silently lost |
| Fix 1 | `_make_decoding_lenient` in `clang_c.py`: UTF-8, fallback cp1252 |
| Cause 2 | Text already double-encoded (UTF-8 read as cp1252) gives `fÃ¼r` |
| Fix 2 | `comments.fix_mojibake`: repairs only runs that decode back to valid UTF-8; applied in `_doxygen_of` and at `swdoc` export (old graphs fixed without re-extraction) |
| Note | Repaired text can differ slightly from "as written" in the source file |
| Tests | clang: Latin-1 source, double-encoded source; swdoc export; unit test of `fix_mojibake` |

## 47. swdoc function page: uniform signal tables + map/curve inputs

| Item | Detail |
|---|---|
| Tables | Variables read, Variables written, Calibrations read all use: Name, Description, Range, Value / enum table, Unit |
| Removed | Storage, Written by, Producer summary, Read by, Reader summary, Index/mask, Type, Link columns and the hop-2 callout (still on variable / calibration pages) |
| Description | first sentence of the code comment, else the A2L description |
| Value / enum | dataset value (scalar) or "see note" for tables; enum from the A2L verbal table (`0=Aus; 1=Ein`) |
| Calibration name | code name + A2L characteristic (`+N` if several entries) |
| New section | "Inputs of the maps and curves": map/curve, axis (X/Y/Z), axis calibration, input variable with description/range/unit; falls back to the A2L input quantity |
| A2L extractor | characteristic / axis nodes now carry `unit`, `verbal_table`; axis nodes carry `input_quantity` (needs re-run of the A2L join) |

## 48. swdoc module note: call flow, component signals, calibrations

| Item | Detail |
|---|---|
| Component | the exported module (e.g. `ku/kku`) |
| Diagrams | the optional function diagram (`--mermaid`) uses the same note-name blocks + `internal-link` class |
| Call flow | Mermaid `flowchart LR`: one block per function (text = exact note name, class `internal-link` so Obsidian opens the note; not verified in Obsidian itself) (grouped by source file), arrow = calls; callers / callees outside the module collapsed to one box per outside component (folder). Max 80 arrows, 15 outside boxes per side |
| Component input / output | variable read inside and written outside / written inside and read outside (or written nowhere = external input). Tables: Name, Description, Range, Value / enum, Unit, outside partner |
| Calibrations | table with the same attributes (Name + A2L name, Description, Range, Value / enum, Unit) and the reading functions |
| Removed from the module page | Local signals, Inputs from other modules (variables), Variables read outside this module, Functions outside the module that are connected, the Interface heading |
| Dropped earlier | signal diagram with ports and the signal matrix (unreadable / not wanted) |

## 49. swdoc `--single-file`: the whole software in one note

| Item | Detail |
|---|---|
| Command | `graphify swdoc . --module Software --single-file [--dataset SetA]` (`.` or `*` as path = everything) |
| Output | `Software.md` (+ `_HOME.md`); sections Overview (module note content), Functions, Variables, Calibrations, Axes, Functions outside the scope, My notes |
| Links | `[[Name]]` becomes `[[#Name]]` (heading in the same file); every heading is unique |
| Dropped in this mode | per-note footers (documentation placeholders, source facts, user blocks): one user block at the end; Mermaid `internal-link` class (a block cannot open a heading) |
| Warning | printed above 5 MB: Obsidian gets slow on one huge file, per-module export is lighter |
| Caveat | the call flow and the signal / calibration tables of the Overview cover the whole scope at once |

## 50. swdoc `--html`: the whole software as ONE self-contained html file

| Item | Detail |
|---|---|
| Command | `graphify swdoc . --module Software --html [--dataset SetA]` -> `Software.html` |
| Why | one big Obsidian note was too slow; the html embeds the data once as JSON and builds a page only when it is opened |
| No dependency | plain HTML / CSS / JavaScript, no external library: works offline, can be mailed or put on a share. Keep it local (it contains the code structure), do not publish it |
| Navigation | sidebar: components, search (name, description, A2L name) with filter Functions / Variables / Calibrations; links between all items |
| Pages | home (components), component (call flow SVG, component inputs / outputs, calibrations, function table), function (call flow, params, inputs, map / curve inputs, outputs), variable (writers / readers), calibration (A2L entries, values, readers, struct parent), axis, outside function |
| Tables | same columns everywhere: Name, Description, Range, Value / enum table, Unit |
| Call flow | own layered SVG layout (clickable blocks); more than 140 blocks are not drawn, the function table lists the calls |
| Component | folder of the source file |
| Warning | printed above 40 MB |
| Tests | data structure test + a headless browser test that opens every page (skipped without playwright) |

## 51. Out parameters: `func(idx, &sig)` makes `sig` an output of the caller

| Item | Detail |
|---|---|
| Problem | `&var` as a call argument was always a `reads_var` (+ `address_taken`), so a variable the callee fills showed as an INPUT of the caller |
| Fix | interprocedural out-parameter analysis in `clang_c.py`: for every pointer parameter the callee body is analysed (`*p = v`, `p->m = v`, `p[i] = v`, `p->n++`, compound assignment = write; any other use = read; `f(p)` / `f(&p->m)` forwards to the next callee, recursion safe) |
| Call sites | `f(&g)`, `f(&g.m)`, `f(&g[i])` and an array variable `f(arr)` are bound to the callee parameter once all files are walked: `writes_var` (and `reads_var` if also read) instead of an unconditional read. The edge carries `via_call` and `out_param` |
| Unknown callee | no definition in the parsed files (extern, other library): the old default stays (`reads_var` + `address_taken`) |
| libc | `memcpy`, `memmove`, `memset`, `strcpy`, `strncpy`, `strcat`, `strncat`, `sprintf`, `snprintf`: argument 0 is written, the others are read |
| Parameter roles | the function node `parameters[].role` becomes `out`, `in/out` or `in` from the analysis (was only `output_candidate` / `input` from the type) |
| Not covered | a global POINTER variable passed on (`f(gp)`): the pointee cannot be attributed to a variable; struct copies; function pointers (fallback) |
| Needs | the callee must be in the parsed file set: with a partial extraction a callee outside it falls back to the old default |

## 52. Calling order: call sequence, start points, execution trace

| Item | Detail |
|---|---|
| Extraction | every call site is recorded in `clang_c.py` with its control-flow context (`if`, `else`, `loop`, `switch`, `?:`, `&&`, `||`; nested contexts joined with ` > `). Written to the function node as `metadata.call_sequence = [{id, line, ctx}]`, ordered by the END position of the call expression, so `d(h(1))` runs `h` before `d`. Max 400 entries per function |
| Needs | re-run the clang extraction (older graphs have no `call_sequence`; the pages then fall back to the alphabetical list) |
| Obsidian function page | "Calls (in execution order)": numbered list with line and a tag for conditional / repeated calls |
| Obsidian module page | new section "Start points": functions of the component that no function in the code calls, with the number of functions they reach |
| HTML | function page: ordered call list and a lazy "Execution trace" tree (open a call to see what it calls; recursion marked); home page: Start points table sorted by reach |
| Limits | this is the code order, not a real run: all branches are shown. The order between tasks / cycle times is not in the code (needs the scheduler table). Calls through function pointers are not in the sequence |
| Not built yet | data order (which function must run before another, from write -> read links); task table import |

## 53. CAN matrix (DBC) extractor

| Item | Detail |
|---|---|
| Module | `graphify/extractors/dbc.py`: `scan_dbc` (parse with `cantools`, utf-8 then cp1252) and `join_dbc` (graph nodes). Same shape as the A2L extractor |
| Switch | `--dbc <file>` and `--dbc-node <ECU>` (default `TCU`; `*` or empty = whole bus) on `graphify extract`, or `dbc` / `dbc_node` in the clang config; runs in the clang pass after A2L; a failing DBC never breaks the extraction (warning only) |
| Nodes | `can_message` (frame id, hex, extended, dlc, senders, cycle time, signal count) and `can_signal` (message, start bit, length, byte order, factor, offset, min, max, unit, enum, receivers, multiplex). DBC comments go to `rationale` |
| ECU filter | design merged from the user's `dbc_extractor.py`: direction per message TX (ECU sends) / RX (ECU receives a signal) / `-` (unrelated, skipped when filtering); nodes `can_dbc`, `can_node` (ECU + senders); edges `defined_in`, `sends` (ECU -> message), `has_signal` (message -> signal), `receives` (ECU -> signal); BA_ attributes stored as `attr:<name>`; `node_kind` (CanDbc / CanNode / CanMessage / CanSignal) kept next to `type` for the old merge script. Unknown ECU name: warning, whole bus is used |
| Differences | `dbc_compare.py` (msg_info / sig_info) is NOT used (file not available here): the fields are read directly with cantools; ids are `can_<dbc>_msg_<name>` / `can_<dbc>_sig_<msg>_<sig>`; added: `bits` (verified layout), overlap check, enum under `metadata.enum`. Not taken over: openpyxl compare/report |
| Bit layout | every signal has `bits` = physical bit positions (byte*8+bit, LSB first) for Intel and Motorola. Test checks the Motorola layout against cantools' own decoder, so the DBC side is verified |
| Checks | overlapping signals inside one message are reported (muxed siblings are not overlaps); signal names used in several messages are listed in the stats |
| Not built yet | the code side: getter calls (`BilSig_Get_Signal_*(IDX, &var)`), config table rows, macro chain, join signal index -> DBC signal, CSV/JSON/diagnostics, display in notes/HTML. The bit convention of the config table is still unverified and needs real rows |
| Tests | `tests/test_dbc.py` (6): layout, fields, enum, comment, graph join, idempotence, overlap |

## 54. CAN chapter in the documentation (Obsidian, single file, HTML)

| Item | Detail |
|---|---|
| Data | `swdoc.can_data(M)`: messages (frame id, DLC, cycle, direction, senders, attributes) with their signals (start bit, length, byte order, range, factor, offset, unit, enum, receivers, mux). One function feeds all three outputs; `None` when the graph has no `can_message` node (nothing changes then) |
| Obsidian | `can/CAN.md` (index: TX / RX / other, with frame id, DLC, cycle, sender, signal count) and one page per message `can/messages/<name>.md` with the signal table (Name, Description, Start bit · Length · Order, Range, Factor · Offset, Unit, Value / enum table, Receivers; the ECU is bold). Linked from `_HOME`. Written in every export, kept under the module name `CAN` (module `--prune` does not touch it) |
| Single file | section "## CAN messages" (index + one heading per message), listed in the contents |
| HTML | home page link, sidebar entry "CAN messages", page `#can` (index) and `#m/<n>` (message), search finds messages by message / signal name and DBC comment |
| Not in the documentation yet | link between a CAN signal and the C variable / function (needs the mapping, paused); no page per signal (the message page has the full table) |
| Tests | `tests/test_dbc.py` +3 (notes, single file, html, no-DBC case); HTML checked in a browser (no JS errors) |

## 55. CAN signal -> C variable (simple rule: config table + getter calls)

| Item | Detail |
|---|---|
| Rule (decided for now) | DBC signal name = the `// comment` after a row of the table `BilSig_Data_CfgSig_ci[]`; the FIRST member of the row is the signal index (a `#define`, folded by clang); the function `Sic_HolenSignale()` calls a getter per signal `getter(<index>, &<variable>)`; that variable carries the CAN value. Chain: DBC signal -> row comment -> index -> getter call -> variable |
| Names | `can_table` (default `BilSig_Data_CfgSig_ci`) and `can_reader` (default `Sic_HolenSignale`): in the clang config or `--can-table` / `--can-reader`. Active only with `--dbc` |
| Extraction | `ClangExtractor._can_scan` / `_can_getters` in `clang_c.py`: rows (index, comment, file, line) and getter calls (index, variable, getter, line). The index is evaluated by libclang itself (`clang_Cursor_Evaluate`): macros, `(A + 1)`, enums, casts. The variable is the root of the 2nd argument: `&v`, `&(v)`, `&arr[i]`, `&s.m`, an array name. The comment: after the closing brace (`}, // name`), a second `//` is cut off, `/* */` works |
| Join | `graphify/can_map.py` `join_can`: comment -> DBC signal (exact, else ignoring case / separators = `normalized`; same name in several messages = `ambiguous`), index -> getter call(s) -> variable node. Edge `can_signal --carried_in--> variable` with index, getter, lines and match status on the edge (nodes are not merged, like the A2L link) |
| Outputs | `graphify-out/can_mapping.csv` (`;`-separated, 14 columns: dbc_signal, message, frame_id, direction, config_index, config_comment, config_file, config_line, getter, getter_file, getter_line, variable, variable_file, status) and `can_mapping.json` (stats, diagnostics, mapping). Diagnostics: rows not in the DBC, rows without getter, getters without row, rows without index / name, duplicate index, ambiguous names, getters not resolved, RX signals of the ECU without a row |
| Documentation | CAN message page: new column "C variable" (link when the variable is in the scope); variable page (Obsidian + HTML): section "CAN signal" with message, signal, unit, enum, signal index, getter |
| Not covered | the CAN name comes from the comment (confirmed only against the DBC name); no bit position / byte order comparison with the table (the row's other members are ignored); getter loops over arrays (`Sic_Data_CfgSigU8_ci`); getters called outside the reader function; the index of a row that clang cannot fold is listed as `rows_without_index` |
| Tests | `tests/test_can_map.py` (5): links, files + diagnostics, configurable names, name rules, documentation |

## 56. CAN signals as links, signal pages, component filter

| Item | Detail |
|---|---|
| Signal pages | HTML: page `#s/<message>/<signal>` (layout, scaling, range, unit, full enum table, receivers, C variable with signal index and getter, written by / read by). Obsidian: `can/signals/<signal>.md` with the same content; a signal name that exists in several messages or clashes with another note gets a suffix `(message)` |
| Links | The signal name is a link in the message table, on the variable page (Obsidian + HTML), in the search list and in the sidebar list |
| Component filter | HTML sidebar: dropdown "All components (n)". With a component chosen the list shows its functions, the variables and calibrations they read / write / use, and the CAN messages and signals whose variable belongs to it. Works together with the search box and the chips (All / Functions / Variables / Calibrations / CAN signals) |
| Single file | signal pages are headings too (`### <signal>`), links resolve inside the file |
| Known quirk | "Read by" of a signal also lists the reader function (`Sic_HolenSignale`) when the getter is only declared (not defined) in the parsed files: the out-parameter analysis then falls back to "read". With the real getter definition the function shows as writer |
| Tests | `tests/test_can_map.py` +2 |

## 57. Component signal tables: inside columns

| Item | Detail |
|---|---|
| Change | "Component inputs": last column is now **Read inside by** (functions of this component that read the input); "Component outputs": **Written inside by** (functions of this component that write the output). Was: Written outside by / Read outside by. Obsidian module note, single file and HTML component page |
| Why | The tables describe the component; the user wants the internal side and a clean, short table. The other side (who writes an input / reads an output) stays on the variable page |
| Lost on purpose | the note "external input (no writer in the code)" in the input table; the variable page still says "no writer found" |
| Data | `component_signals` already had `inside` and `outside`; only the columns changed |

## 58. Future enrichment ideas

| Item | Detail |
|---|---|
| New file | `wiki/graphify-future-enrichment.md`: ideas A (types, struct members, macros, variants, enums), B (conditions, data flow, call args, function pointers, tasks), C (CFG, interprocedural flow, findings) with effort and a recommended order |
| Explored | B1 condition on reads / writes, B2 `derived_from`, B3 call arguments: what the extractor already has (`_ctx`, `pending_binds`, `param_fx`) and the gap for each, see section E |
| Status | ideas only, no code changed |

## 59. Data flow, access conditions, call arguments, function pointers (B1-B4)

| Item | Detail |
|---|---|
| New module | `graphify/extractors/clang_flow.py` (`FlowRecorder`); option `data_flow` (default on, `"data_flow": false` in `graphify-clang.json` switches it off) |
| B1 access condition | `reads_var` / `writes_var` / `reads_calibration_field` edges carry `metadata.ctx`: list of `always`, `if`, `else`, `loop`, `switch`, `?:`, `&&` (nested: `if > loop`); merged edges (`reads_writes_var`) keep both lists |
| B2 `derived_from` | new relation, direction **result variable --> source variable**. Locals are followed inside a function (flow-insensitive alias map), so SigX -> t1..t10 -> SigY becomes one edge. Metadata: `functions`, `lines`, `via` (callee that carried the value), `control_only` (true when only a condition links them, `if (a) x = 1`). `confidence` = INFERRED when the path crosses a callee without source |
| B3 call arguments | value flow through call arguments, return values, out parameters (`f(&x)`) and writes to globals inside callees (function summaries, fixpoint over the call graph, recursion safe). The `calls` edge gets `metadata.args` = `[{line, args: {arg index: [variable ids]}}]`. No separate `passes_arg` edge: graph loading keeps one edge per node pair, and a variable-to-function edge would collide with `reads_var` |
| Unknown callees | a callee without a definition: result depends on all arguments (INFERRED); `memcpy`-like known out parameters handled; other `&x` arguments give no edge |
| B4 function pointers | `indirect_call` edges (INFERRED, `via` = holder like `tab.run`, `s.init`, `g_cb`, `parameter 0`). Sources: initialisers of tables and variables (positional and designated `.run = B`), assignments (`s.init = B`), local pointers, functions passed as arguments (`Reg(A)`: parameter of `Reg` holds A). Field aware: `tab[i].run()` only reaches what `.run` holds. Also added to `call_sequence` with context `ptr` |
| Docs (Obsidian, single file, html) | access tables get a **When** column; variable page: **Derived from**, **Used to compute**, **Signal trace** (levels 1-4, built in the browser for the html); function page: **Variables passed to the callees**, calls through pointers in the call order; CAN signal page: **Derived signals** (trace from the variable the getter fills) |
| Tests | `tests/test_clang_flow.py` (11): ten locals over three functions, out parameter, callee writes a global, control dependency, no false/backward edges, unknown callee + recursion, call arguments, access context, function pointers, notes, html data and pages (playwright) |
| Limits | no pointer aliasing (`q = &t`), flow-insensitive (a local assigned twice keeps both sources), a struct or array counts as one variable, nothing through macros that hide the assignment from the AST, edge count grows with every assignment between globals (cap: 8 functions / 8 lines per edge). **Not measured on the real kku module yet** (speed and edge count) |
| Not done | `graphify trace` command, `derived_from` in `affected` / `query` defaults (relation registered, `affected=False`), struct member level (A2) |


## 60. Execution order: flow-sensitive locals, tasks, timing per step, feedback (improvements 1-4)

| Part | What | Where |
|---|---|---|
| 1 Statement order | Locals: strong update on unconditional whole assignment (`t=Raw; t=Plaus; Y=t` -> Y from Plaus only), weak (union) otherwise; loops iterated to fixpoint (max 6) | `clang_flow.py` |
| Self-feeding | `feeds_itself` on variables like `Acc = Acc + In` (node metadata) | `clang_c.py` |
| 2 Timing | Step codes same cycle / next cycle / own previous value / other task / outside input; cumulative delay along trace ("1 cycle later", with ms if period known) | `swdoc_sched.py`, `swdoc.py` |
| 3 Tasks | Task = function nobody calls (and that calls something); `--tasks "Task10=10 ms,..."` or json file names/restricts them; no schedule table needed | `swdoc_sched.py`, `run_swdoc` |
| 4 Data order | "Reader runs before writer" list, "Data between tasks" list; pages `#t`, `#t/<k>` in HTML; Tasks section in module note | `swdoc.py`, `swdoc_html.py` |
| Loops | Feedback loops A->B->A listed on variable pages | `swdoc.py` |

Tests: 9 new in `tests/test_clang_flow.py` (20 total, incl. playwright pages). Bug found by them: `order_issues` unpacked `(var, func)` keys swapped.
Limits: not measured on real kku module; function running several times counts at first call; merged read/write edge lines ambiguous; function pointers ordered like direct calls.

## 61. Task timeline view (HTML `#t/<k>`)

- Swimlane: one lane per function (code order), time to the right, bar = function incl. callees; depth filter (default up to 2).
- Variable picker: writes (triangle), first reads (dot); dashed red arrow = reader runs before writer (previous cycle), green = same cycle.
- Data: `tk[k][6]` lanes `[fn, depth, start, end]`, `[7]` variable events, `[8]` total time; `Task.end/depth/reads` in `swdoc_sched.py`.
- Indented execution list kept as fallback. Limits: first call only, max 300 lanes / 600 variables per task.

## 62. CAN signals mapped via `SokSig_Data_CfgSig_ci` + `Sic_Data_CfgSokSigU8_ci`

| Item | Detail |
|---|---|
| Rule | Elements of `SokSig_Data_CfgSig_ci` are numbered 0, 1, 2 ... by position; the comment **in front of** an element is the CAN signal name, values are ignored. `Sic_Data_CfgSokSigU8_ci` has rows `{ <enum = element number>, &<variable> }` (enum folded by clang, cast around `&var` is fine). Chain: DBC signal -> comment -> position -> enum row -> variable |
| Comment rule | text between the previous element and this one; the rest of the previous element's line (its trailing comment) is skipped; last comment wins; `//` and `/* */` |
| Config | `can_sok_table`, `can_sok_map` (config file) or `--can-sok-table`, `--can-sok-map`; defaults are the two names above |
| Join | same `join_can`; rows and rows tagged `src = "sok"` so the two index spaces (BilSig first member vs. SokSig position) never mix. Same edge `carried_in`, same CSV / JSON (`getter` column = the map array name), same diagnostics (comment not in DBC, enum without element, element without enum row, duplicate) |
| Tests | `tests/test_can_map.py` +2 (9 total) |
| Unverified | real rows; elements whose comment sits behind them instead of in front would be shifted by one; `#if`-disabled elements are skipped by clang (position counts only active elements) |

## 63. CAN TX: `return MACRO(value, <dbc signal name>)` in `SocSig_Best*`

| Item | Detail |
|---|---|
| Problem | The macro `#define MACRO(x,y) (x)` drops `y`, so the AST only has `(value)` and the label is lost |
| Solution | `ClangExtractor._can_tx_scan`: source tokens of the `return` statement (`cursor.get_tokens()` still has the unexpanded text, verified): `return MACRO ( a , label )` -> split at the top-level comma; label = one identifier or a string; exactly 2 arguments |
| Sources | variables of the function's return summary from the data-flow pass (`flow.summaries[fn]["ret"]`): follows locals and helper functions. Limit: all `return` statements of the function are merged (one return per function is exact) |
| Join | `can_map.join_can_tx`: label = DBC signal name (exact, else normalized); edges `can_signal --computed_by--> function` and `can_signal --derived_from--> variable` (metadata `via` = macro, `can_tx`); `can_tx_mapping.csv` (`;`, columns dbc_signal, message, frame_id, direction, function, macro, file, line, sources, status; label not in DBC = status `not_in_dbc`) |
| Config | `can_tx_functions` (glob list, default `SocSig_Best*`) / `--can-tx-functions`; active only with `--dbc` |
| Docs | Signal page (Obsidian + HTML): section "Computed by" with function, macro, line and source variables |
| Tests | `tests/test_can_map.py` +3 (11 -> 12 with docs): links, sources through local and helper, not-in-DBC row, pattern config, notes + data |
| Unverified | real rows; a macro with more than 2 arguments or a label that is an expression is skipped |

## 64. CAN: constants on TX, more RX arrays, scan report

| Item | Detail |
|---|---|
| TX constant | `return MACRO(5, Sig)` / enum / define: when the value argument has no variable and no call, clang folds it (`_tx_constant`; float literals from tokens). Stored as `constants` on the `computed_by` edge, column `constant` in `can_tx_mapping.csv`, column "Constant value" on the signal page (Obsidian + HTML); status `exact+constant` when there is no source variable. Several returns of a function are merged (lines, constants, sources) |
| RX arrays | `can_maps` (glob list, default `Sic_Data_CfgSigU8_ci,Sic_Data_CfgSigU16_ci`): rows `{index define, &var}` for the BilSig table comments (same index space as the getters; matching by comment as before). Also accepted in all map arrays: `[IDX] = &var` (designated; clang gives an UNEXPOSED_EXPR with 2 children, which was silently skipped before), flat pairs `IDX, &var, ...`, casts around the address; arrays defined in a header (scanned once); names may be globs |
| Sok mismatch | Real data was not available, so no certain cause. Found and fixed: designated initializers `[ENUM] = &var` were skipped without a message; arrays in headers were not scanned. New `graphify-out/can_scan.json` + stderr lines: per array the file, row count, sample, skipped rows with the reason; configured names that were not found at all |
| Config | `can_maps` / `--can-maps`; globs also for `can_sok_table`, `can_sok_map` |
| Tests | `tests/test_can_map.py` 12 -> 16 |

## 65. SokSig table: name comment behind the element

- Real table shape (user sample `Signal_Config_Table`): `{ PTR_MSG_DATA(..), 7, 5, 3, UNSIGNED }, // Signal_A`, with header comments and `// ### Message_A ###` in front of the first element. The front-comment rule (§62) would have named element 0 "### Message_A ###" and left the others empty.
- `can_sok_comment`: `auto` (default) / `before` / `after` (`--can-sok-comment`). Auto = "after" when at least half of the elements have a comment behind them on the same line (`//` or `/* */`), else "before". In "after" style, comments in front are ignored (headers). Chosen style is in `can_scan.json` (`comment_style`).
- Tests +2 (17 in `test_can_map.py`). Unverified on the real table.

## 66. SokSig table: real layout, `#if` variants, parse errors

- User's real table (`T_SOKSIG_DATA_CFGSIG SokSig_Data_CfgSig_ci[SOK_ANZ_RX_SIGNALE]`): one element per line, name behind it, header comments and `// ### MSG ###` in front, `#if (VARIANT != ...)` around elements. Works in the AST path; positions follow the compiled variant (an `#if`-disabled element has no position; the enum must follow the same variant).
- If clang cannot parse the file (include path, unknown type or macro) the VAR_DECL has no initializer and the table was silently missing. Now `_can_sok_text_fallback` reads the table from the source text (top-level elements by brace depth, comments and strings skipped); `#if`/`#else` are NOT evaluated there (all elements counted). `can_scan.json` marks `from_text`, the `warning` and the first clang errors; stderr prints them. The map array has no text fallback (the enum values need clang).
- Tests +2 (19 in `test_can_map.py`).

## 67. SokSig enum offset (one-line shift on real data)

- Symptom (user): first table line ignored, second line mapped to the first C variable. Cause: the enum of `Sic_Data_CfgSokSigU8_ci` starts at 1 (0 = no signal), so element number = enum - 1.
- `can_sok_offset` (`auto` default, or a number; `--can-sok-offset`): `auto` takes offset 1 when the map has no enum 0 and its smallest enum is 1, else 0. Applied before the join (`_apply_sok_offset`); row `position` kept; value, mode and reason in `can_scan.json` (`sok_enum_offset`) and on stderr.
- Tests +2 (21 in `test_can_map.py`). Open: an enum that starts at 1 but whose table really has an extra leading dummy element is not distinguishable; set the number by hand then.

## 68. SokSig one-line shift: real cause was CRLF (corrects §67)

- User's map shows enum values `0, 1, ...` (start at 0), so the enum offset of §67 was not the cause (auto -> 0 here; the option stays for maps that start at 1).
- Cause: the table names are found by clang byte offsets (`extent.end.offset`), but the file was read with `Path.read_text`, which turns CRLF into LF. Every line before the element moved the offset by one character, so the comment search landed on the next line: element k got the comment of element k+1 ("mapped one line down"). Worse further down the file.
- Fix: `read_bytes().decode("latin-1")` (no newline translation, one character per byte) in `_can_array` and the text fallback. Test with a CRLF file (reproduced before the fix: `ESP_Speed -> SokVal_Torque`).
- Tests: 22 in `test_can_map.py`.

## 69. Documentation: DBC signal extraction

- `wiki/graphify-dbc-extraction.md` (also in the project as `claude/graphify-dbc-extraction.md`): parse with cantools, bit layout (`bits_of`, Intel / Motorola), TX/RX/- direction, nodes and edges, checks, link to the C mapping, limits.

## 70. Several DBC files (one per network)

- User: different networks, same ECU. `dbc` accepts a file, a folder, a glob or a `;`/`,` list (`_dbc_files`); one broken file is skipped; stems made unique; `join_dbc(..., stem=)`; `dbc` metadata on every message and signal.
- Matching: `can_map._pick` (RX rows prefer direction RX, TX the TX; then message name contained in the table row `hint`); rest stays ambiguous with `network/message` in the diagnostics. New `network` column in both CSVs; Network column / row in the CAN docs and HTML; same-named messages shown as `Name (network)`.
- Tests +6 in `test_can_map.py` (28 total). Not verified on real DBCs.

## 71. CAN TX: `SocSic_Get*` functions

- Same shape as `SocSig_Best*` (`return MACRO(value, <dbc signal name>)`). `can_tx_functions` default is now `SocSig_Best*,SocSic_Get*`, matching is case-insensitive. Test +1 (29 in `test_can_map.py`).

## 72. CAN TX: automatic detection (no function names needed)

- User question: why name `SocSig_Best*` / `SocSic_Get*` at all? Answer: the names were only a filter. `can_tx_auto` (default on) checks every function with the shape `return MACRO(value, IDENT);` (cheap regex on the function text first). Rules against false positives: the label must have **vanished** in the macro expansion (not in the AST of the return statement - `MAX(a, b)` keeps `b`), and at join time it must be a **DBC signal name**; other candidates are dropped silently. `can_tx_functions` stays as the trusted list (no vanish test, `not_in_dbc` rows reported). Status `+auto` in `can_tx_mapping.csv`.
- `can_tx_auto: false` in the config switches it off. Tests: 30 in `test_can_map.py` (two older tests adjusted: they assumed the name filter).
- Limits: label must be a bare identifier as the last argument of a macro in a `return`; assignment form (`out = MACRO(v, Sig)`) and macros with more than 2 arguments are not covered; not measured on the real module (time per function body is a regex + one AST walk of matching functions).
