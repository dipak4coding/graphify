# CAN signal extraction from the DBC file

Status 2026-12-04. Code: `graphify/extractors/dbc.py` (`scan_dbc`, `join_dbc`, `bits_of`), wired in `graphify/extractors/clang_c.py` (`run_clang_pass`). The step from a DBC signal to the C variable is a separate algorithm (`graphify/can_map.py`), summarised in section 8.

## 1. Rule of the design

| Rule | Meaning |
|---|---|
| The DBC is the only source of CAN names, bit layout and scaling | Nothing is read from C comments at this step. |
| Nodes are created from the DBC alone | `can_dbc`, `can_node`, `can_message`, `can_signal`. They exist even if no C code uses the signal. |
| The link to C code is added later | Edges `carried_in` (RX) and `computed_by` / `derived_from` (TX), see section 8. |

## 2. Overview

```
graphify extract --dbc <file>.dbc [--dbc-node TCU]
  |
  |-- 1 scan_dbc(path, ecu)    parse with cantools -> plain dicts (messages, signals, nodes)
  |-- 2 direction()            per message: TX / RX / "-" for the chosen ECU
  |-- 3 join_dbc(...)          add nodes + edges, filter by ECU, run checks
  '-- 4 stats                  messages, signals, TX, RX, unrelated, overlaps, duplicate names
```

Options:

| Option | Default | Meaning |
|---|---|---|
| `--dbc <path>` / `dbc` in the config | none | One `.dbc` file, a **folder** (every `.dbc` in it), a glob pattern, or several of these separated by `;` or `,`. Without it the whole CAN part is skipped. |
| `--dbc-node <ECU>` / `dbc_node` | `TCU` | ECU whose messages are added. `""` or `*` = the whole bus. |

## 3. Step 1: parse the file (`scan_dbc`)

- Library: `cantools` (`pip install cantools`). Without it the step stops with a clear message.
- Encoding: tries `utf-8`, then `cp1252` (German umlauts in comments). `strict=False`, so a matrix with overlapping signals is still loaded.
- For every message the result holds:

| Field | Source in the DBC |
|---|---|
| `name`, `frame_id`, `extended`, `dlc` | `BO_` line (extended flag = 29-bit identifier) |
| `senders` | sending ECUs of the `BO_` line |
| `cycle_time` | attribute `GenMsgCycleTime` |
| `comment`, `attrs` | `CM_` and `BA_` entries (stored as `attr:<name>`) |
| `signals` | every `SG_` line |

- For every signal:

| Field | Meaning |
|---|---|
| `start`, `length`, `byte_order` | `start|length@order` of the `SG_` line (`@1` = Intel / little endian, `@0` = Motorola / big endian) |
| `signed`, `float` | sign flag, `SIG_VALTYPE_` |
| `factor`, `offset`, `min`, `max`, `unit` | `(factor,offset) [min|max] "unit"` |
| `choices` | value table (`VAL_`), stored as `enum` |
| `receivers` | receiver ECUs of the signal |
| `mux`, `is_multiplexer` | multiplexing (`M`, `m<n>`): selector signal and ids |
| `comment`, `attrs` | `CM_`, `BA_` |
| `bits` | physical bit positions, see section 4 |

## 4. Bit layout (`bits_of`)

The start bit always counts **inside one message from 0**. Bit `n` is in byte `n div 8` at bit `n mod 8` (bit 0 = LSB of the byte). The DBC start bit means something different per byte order, so every signal gets an explicit list of the physical bits it occupies (LSB first). That list is the same for both byte orders and is used for overlap checks and for comparison with code.

| Byte order | Start bit is | Rule |
|---|---|---|
| Intel (`@1`, little endian) | the LSB | `start, start+1, ... start+length-1` |
| Motorola (`@0`, big endian) | the MSB, in "sawtooth" numbering | Walk from the MSB: down inside the byte (`bit-1`), at bit 0 jump to bit 7 of the next byte. Then reverse the list so that it starts at the LSB. |

Examples (checked against the code):

| Signal | Result (LSB first) |
|---|---|
| Intel, start 12, length 8 | 12, 13, ... 19 |
| Motorola, start 5, length 3 | 3, 4, 5 |
| Motorola, start 14, length 4 | 11, 12, 13, 14 (all inside byte 1; MSB first it is 14, 13, 12, 11) |
| Motorola, start 7, length 16 | 8 ... 15, then 0 ... 7 (byte 0 bits 7→0, then byte 1 bits 7→0; the MSB part is at byte 0) |

Pitfall: a sort by start bit puts a Motorola signal at the position of its MSB. Sorting by the lowest physical bit (`min(bits)`) gives the byte-wise order that reads naturally.

## 5. Step 2: direction of a message (`direction`)

For the selected ECU (`dbc_node`):

| Direction | Condition |
|---|---|
| `TX` | the ECU is in the senders of the message |
| `RX` | the ECU is a receiver of at least one signal of the message |
| `-` | neither (unrelated message of another ECU) |
| `""` | no ECU selected (whole bus), no direction |

With an ECU filter only `TX` and `RX` messages are added to the graph. Messages with `-` are counted (`unrelated`) but skipped.

## 6. Step 3: nodes and edges (`join_dbc`)

IDs are made with `make_id` from the DBC file stem, message and signal name, so the same DBC gives the same IDs. A node that already exists is not added twice.

| Node `type` | One per | Important metadata |
|---|---|---|
| `can_dbc` | DBC file | ECU filter |
| `can_node` | ECU (sender and the selected ECU) | `is_selected_node` |
| `can_message` | message | `frame_id`, `frame_id_hex` (with "(ext)"), `dlc`, `senders`, `cycle_time_ms`, `signal_count`, `direction`, `attr:*` |
| `can_signal` | signal of a message | `message`, `frame_id`, `start_bit`, `length`, `byte_order`, `bits`, `signed`, `float`, `factor`, `offset`, `min`, `max`, `unit`, `enum`, `receivers`, `multiplex`, `is_multiplexer`, `direction`, `attr:*`; the comment becomes the `rationale` |

| Edge | Direction | Meaning |
|---|---|---|
| `defined_in` | message / node → `can_dbc` | belongs to this DBC |
| `sends` | `can_node` → message | the ECU sends the message |
| `has_signal` | message → signal | the signal is part of the message |
| `receives` | selected ECU → signal | the ECU is a receiver of the signal |

All DBC edges have confidence `EXTRACTED`.

## 7. Checks while adding

| Check | Result |
|---|---|
| Overlap of signals inside a message | `stats["overlaps"]`: `Message: SigA / SigB (bit n)`. Multiplexed signals with different mux ids are not counted as overlaps. |
| Same signal name in several messages | `stats["duplicate_signal_names"]` (first 200). Later steps then report the name as ambiguous. |
| Counts | messages, signals, TX, RX, unrelated |

The counts are printed as `[graphify] DBC: <n> messages, <m> signals`.

## 8. What happens next (link to the C code)

The DBC step only creates the CAN side of the graph. The C side is added by `graphify/extractors/clang_c.py` and `graphify/can_map.py`:

| Direction | Mechanism | Result |
|---|---|---|
| RX, table `BilSig_Data_CfgSig_ci` | comment behind the row = signal name, first member = index, getter `Sic_HolenSignale` or arrays `Sic_Data_CfgSigU8_ci` / `U16` give `{index, &variable}` | `can_signal --carried_in--> variable`, `can_mapping.csv` / `.json` |
| RX, table `SokSig_Data_CfgSig_ci` | the comment (behind or in front) names element `k` (0, 1, 2 ...); `Sic_Data_CfgSokSigU8_ci` row with enum `k` gives `&variable` | same edge |
| TX, any function | `return MACRO(value, <dbc signal name>)`: the macro drops its 2nd argument, so the AST has only `(value)`; the label is read from the source tokens. **Automatic** (`can_tx_auto`, default on): every function is checked; a label counts when it is not in the AST of the return (it vanished in the expansion) **and** it is a DBC signal name. Functions named in `can_tx_functions` (`SocSig_Best*,SocSic_Get*`) are trusted without the first test and also reported when the label is not in the DBC. | `can_signal --computed_by--> function`, `derived_from` source variables, constants, `can_tx_mapping.csv` (status `exact+auto` for the automatic ones) |

Name matching: exact name first, then a normalised name (case and separators ignored, `_norm`). A name that is not in the DBC, an ambiguous name, an index without a row or a row without a variable go to the diagnostics list. `graphify-out/can_scan.json` shows what was found per array.

## 9. Limits

| Limit | Effect |
|---|---|
| The DBC must be readable by `cantools` | A broken file stops the step. |
| Several DBCs are loaded side by side | One file per network, same ECU name in all (`dbc_node`). A broken file is reported and skipped, the others still load. |
| No ECU selected = whole bus | Direction stays empty and RX signals without a code row are not reported. |
| Message and signal names are the key | Renamed signals in a new DBC version break the match with the C comments. |
| Physical layout is not compared with the C table yet | `bits` is prepared for a comparison of start byte / bit / length in `SokSig_Data_CfgSig_ci` against the DBC. |

## 10. Several DBC files (one per network)

| Topic | Behavior |
|---|---|
| Input | `--dbc <folder>` or a list (`a.dbc;b.dbc`). The file name (without `.dbc`) is the **network** name. Two files with the same name get `_2`. |
| Graph | One `can_dbc` node per file. Every message and signal has the metadata `dbc` = network. IDs contain the network, so the same message name on two networks gives two nodes. |
| Same signal name on several networks | The row of the C table must pick one. Rule 1: RX table rows prefer signals that the ECU **receives** (RX); the TX signal of another network is dropped. Rule 2: if the row text contains the message name (for example `MSG_ESP_21` contains `ESP_21`), that message wins. Otherwise the row is linked to all candidates, status `ambiguous`, and listed in `diagnostics.ambiguous_dbc_name` with `network/message`. |
| Output | `can_mapping.csv` and `can_tx_mapping.csv` have a `network` column. The scan prints one line per file and a total, and `stats.dbc.files`, `failed` and `same_name_in_several_networks` hold the details. |
| Docs | The CAN index has a Network column when there is more than one network. Message pages show the network. A message name that exists on two networks is shown as `Name (network)`. |
| Limit | Rule 2 only works when the message name from the DBC appears in the table row (an index macro like `..._MSG_ESP_21`). With different naming the ambiguous list tells you which rows need a rule. |
