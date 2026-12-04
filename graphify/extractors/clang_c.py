"""Optional clang (libclang) semantic pass for C, integrated into ``extract()``.

Tree-sitter stays the base layer for C: it is fast, needs no compile flags and
tolerates files that do not compile. This pass adds what only a real compiler
front-end knows:

* which function **reads** / **writes** which global variable
  (``reads_var`` / ``writes_var`` / ``reads_writes_var``),
* **calibration** access through registered pointers
  (``reads_calibration_field``, ``exposes_calibration_field``) incl. bit-flag
  fields and loop-index expansion (AMBIGUOUS),
* interpolation **axis / input** links (``Ipo_2D`` / ``Ipo_3D`` / ``Ipo_4D``),
* calls to declaration-only (external) functions, parameter lists with
  input / output-candidate roles, return types.

It is a port of the user's ``extract_ast_graph.py`` + ``merge_into_graphify.py``
with the schema fixes found while integrating (see
``wiki/graphify-enrichment-compat.md``): every node and edge carries
``source_location``, edges carry ``context``, ids are minted exactly like the
tree-sitter extractor's, and a function that both reads and writes one variable
yields a single ``reads_writes_var`` edge (the graph keeps one edge per node pair).

Activation: a ``graphify-clang.json`` config next to the scan root (or
``GRAPHIFY_CLANG_CONFIG``), or ``graphify extract --clang ...``. Without libclang
or a config the pass is skipped and extraction is unchanged.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path

from graphify.extractors.base import _file_stem
from graphify.extractors.clang_flow import FlowRecorder
from graphify.ids import make_id
from graphify.relations import context_for

LOG = logging.getLogger("graphify.clang")
CONFIG_NAME = "graphify-clang.json"
ENV_DEBUG = "GRAPHIFY_CLANG_DEBUG"
ENV_EXTRACTOR = "GRAPHIFY_EXTRACTOR"
EXTRACTORS = ("treesitter", "clang", "both")
_EXTRACTOR_ALIASES = {
    "tree-sitter": "treesitter", "treesitter": "treesitter", "ts": "treesitter",
    "clang": "clang", "clang_only": "clang", "clang-only": "clang",
    "both": "both", "hybrid": "both",
}


def normalize_extractor(value) -> str:
    key = str(value).strip().lower()
    if key not in _EXTRACTOR_ALIASES:
        raise ValueError(f"unknown extractor {value!r}; use tree-sitter, clang or both")
    return _EXTRACTOR_ALIASES[key]
ENV_CONFIG = "GRAPHIFY_CLANG_CONFIG"
ENV_LIBCLANG = "GRAPHIFY_LIBCLANG"

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class ClangConfig:
    enabled: bool = True
    compile_commands: str | None = None  # path to compile_commands.json
    libclang: str | None = None  # path to libclang shared library (optional)
    a2l: str | None = None  # path to the .a2l calibration file (optional)
    dbc_node: str = "TCU"  # ECU of the DBC: only its TX/RX messages are added ("" or "*" = whole bus)
    can_table: str = "BilSig_Data_CfgSig_ci"  # array of signal config structs (first member = signal index, trailing // comment = CAN signal name)
    can_reader: str = "Sic_HolenSignale"      # function whose body calls the getters getter(index, &variable)
    can_tx_functions: str = "SocSig_Best*,SocSic_Get*"    # glob(s), comma separated, case-insensitive: functions that end in `return MACRO(value, <dbc signal name>)`
    can_maps: str = "Sic_Data_CfgSigU8_ci,Sic_Data_CfgSigU16_ci"   # glob(s): arrays of rows {<signal index>, &<variable>} for the can_table signals
    can_sok_table: str = "SokSig_Data_CfgSig_ci"   # array whose elements are numbered 0,1,2.. ; the comment in FRONT of an element = CAN signal name (values ignored)
    can_sok_offset: str = "auto"                   # enum value = position + offset: "auto" (1 when the map has no enum 0 and starts at 1), or a number
    can_sok_comment: str = "auto"                  # where the name comment of a can_sok_table element is: "before", "after" (same line, behind the element) or "auto"
    can_sok_map: str = "Sic_Data_CfgSokSigU8_ci"   # array of rows {<enum = element number>, &<variable>}
    dbc: str | None = None  # path to the CAN matrix (.dbc); adds can_message / can_signal nodes
    par: str | None = None  # path to a .par parameter-value file (optional; needs a2l for the coverage report)
    par_name: str | None = None  # dataset name for the .par (default: file name)
    scope: list = field(default_factory=list)  # substrings; limits ADDED clang-only nodes
    extra_args: list = field(default_factory=list)  # fallback clang args (-I.., -include ..)
    register_functions: list = field(
        default_factory=lambda: ["Bios_RegisterCalibrationData", "RegisterCalibrationData"]
    )
    base_dir: str = "."  # directory the relative paths above resolve against
    drop_args: list = field(default_factory=list)  # compile-command args to remove (prefix match), e.g. ["-mcpu", "--option"]
    append_args: list = field(default_factory=list)  # always appended, e.g. ["-DTRICORE=1", "--target=arm-none-eabi"]
    extractor: str = "both"  # treesitter | clang | both  (clang = replace tree-sitter's C output)
    header_declarations: bool = True  # also add `extern` variables / function prototypes declared in headers (file --contains--> symbol)
    can_tx_auto: bool = True      # also look at ALL other functions: `return MACRO(value, <dbc signal name>)` where the label vanished in the macro expansion
    data_flow: bool = True  # derived_from edges (variable -> variable it is computed from), call argument variables, indirect_call edges (function pointers)
    parse_comments: bool = False  # INACTIVE by default: also split function comments into summary/comment/comment_params/comment_returns (the raw `doxygen` text is always stored)
    debug: bool = False  # verbose log to stderr + graphify-out/clang_debug.log + clang_report.json
    source: str = "defaults"  # where the config came from (for the debug log)

    def resolve(self, value: str | None) -> Path | None:
        if not value:
            return None
        p = Path(value)
        return p if p.is_absolute() else (Path(self.base_dir) / p)


_runtime_override: dict | None = None


def set_runtime_config(**kwargs) -> None:
    """Set by the CLI (``graphify extract --clang ...``); wins over the config file."""
    global _runtime_override
    _runtime_override = {k: v for k, v in kwargs.items() if v is not None}


def _config_from_dict(data: dict, base_dir: Path) -> ClangConfig:
    cfg = ClangConfig(base_dir=str(base_dir))
    for key in ("enabled", "compile_commands", "libclang", "a2l", "dbc", "dbc_node", "can_table", "can_reader", "can_sok_table", "can_sok_map", "can_sok_comment", "can_sok_offset", "can_tx_functions", "can_tx_auto", "can_maps", "par", "par_name", "debug", "header_declarations", "parse_comments", "data_flow"):
        if key in data:
            setattr(cfg, key, data[key])
    if "extractor" in data:
        cfg.extractor = normalize_extractor(data["extractor"])
    for key in ("scope", "extra_args", "register_functions", "drop_args", "append_args"):
        if key in data and data[key]:
            setattr(cfg, key, list(data[key]))
    return cfg


def _override() -> dict:
    """CLI flags (set_runtime_config) merged with environment variables."""
    ov = dict(_runtime_override or {})
    env_ex = os.environ.get(ENV_EXTRACTOR)
    if env_ex and "extractor" not in ov:
        ov["extractor"] = normalize_extractor(env_ex)
        if ov["extractor"] != "treesitter":
            ov.setdefault("enabled", True)
    if os.environ.get(ENV_DEBUG, "").lower() in ("1", "true", "yes"):
        ov.setdefault("debug", True)
    return ov


def _apply_override(cfg: ClangConfig, ov: dict) -> ClangConfig:
    """CLI/env wins over the config file; absolute paths from the CLI need no base_dir."""
    for key in ("compile_commands", "libclang", "a2l", "dbc", "dbc_node", "can_table", "can_reader", "can_sok_table", "can_sok_map", "can_sok_comment", "can_sok_offset", "can_tx_functions", "can_tx_auto", "can_maps", "par", "par_name", "extractor", "debug"):
        if key in ov:
            setattr(cfg, key, ov[key])
    if "enabled" in ov:
        cfg.enabled = bool(ov["enabled"])
    return cfg


def load_config(root: Path | None) -> ClangConfig | None:
    """Config discovery: CLI/env > $GRAPHIFY_CLANG_CONFIG > <root>/graphify-clang.json > ./graphify-clang.json."""
    ov = _override()
    candidates = []
    env = os.environ.get(ENV_CONFIG)
    if env:
        candidates.append(Path(env))
    if root:
        candidates.append(Path(root) / CONFIG_NAME)
    candidates.append(Path.cwd() / CONFIG_NAME)
    for cand in candidates:
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                print(f"[graphify] clang config {cand} unreadable: {exc}", file=sys.stderr)
                return None
            cfg = _config_from_dict(data, cand.resolve().parent)
            cfg.source = str(cand)
            cfg = _apply_override(cfg, ov)
            return cfg if cfg.enabled else None
    if ov:
        cfg = _apply_override(ClangConfig(base_dir=str(Path.cwd()), source="command line / environment only"), ov)
        return cfg if (cfg.enabled or cfg.extractor == "treesitter") else None
    return None


def _setup_logging(cfg: ClangConfig, root: Path) -> Path | None:
    """Debug mode: full trace to stderr AND graphify-out/clang_debug.log. Returns the log path."""
    for h in list(LOG.handlers):
        LOG.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass
    LOG.propagate = False
    if not cfg.debug:
        LOG.setLevel(logging.WARNING)
        return None
    LOG.setLevel(logging.DEBUG)
    fmt = logging.Formatter("[graphify clang] %(levelname)s %(message)s")
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    LOG.addHandler(sh)
    log_path = None
    try:
        from graphify.paths import out_path
        out = out_path()
        out = out if out.is_absolute() else root / out
        out.mkdir(parents=True, exist_ok=True)
        log_path = out / "clang_debug.log"
        fh = logging.FileHandler(log_path, mode="w", encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        LOG.addHandler(fh)
    except Exception as exc:  # logging must never break extraction
        LOG.warning("could not open debug log file: %s", exc)
    return log_path


_warned: set = set()


def _warn_once(key: str, msg: str) -> None:
    if key not in _warned:
        _warned.add(key)
        print(f"[graphify] {msg}", file=sys.stderr)


def _make_decoding_lenient(cindex) -> None:
    """libclang hands out text as raw bytes and the Python binding decodes it as strict UTF-8, so one byte of a
    Latin-1/cp1252 source (`ü` = 0xFC) raises UnicodeDecodeError and the symbol or comment is lost. Decode as
    UTF-8 and fall back to cp1252 instead. Applied once; harmless if the binding differs."""
    import ctypes
    cls = getattr(cindex, "c_interop_string", None)
    if cls is None or getattr(cls, "_graphify_lenient", False):
        return

    def value(self):
        raw = super(ctypes.c_char_p, self).value
        if raw is None:
            return None
        try:
            return raw.decode("utf8")
        except UnicodeDecodeError:
            return raw.decode("cp1252", errors="replace")

    try:
        cls.value = property(value)
        cls._graphify_lenient = True
    except Exception:  # pragma: no cover - different binding layout
        pass


def _load_cindex(cfg: ClangConfig):
    try:
        import clang.cindex as cindex
    except ImportError:
        _warn_once("nolibclang", "clang pass skipped: python package 'libclang' is not installed "
                                  "(pip install libclang). Using tree-sitter only.")
        return None
    lib = os.environ.get(ENV_LIBCLANG) or (str(cfg.resolve(cfg.libclang)) if cfg.libclang else None)
    if lib:
        try:
            cindex.Config.set_library_file(lib)
        except Exception:  # already initialised - the first setting wins
            pass
    _make_decoding_lenient(cindex)
    try:
        cindex.Index.create()
    except Exception as exc:
        _warn_once("libclang_load", f"clang pass skipped: libclang could not be loaded ({exc}). "
                                    "Set libclang in graphify-clang.json. Using tree-sitter only.")
        return None
    return cindex


def _load_compile_commands(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        entries = json.load(f)
    by_file = {}
    for entry in entries:
        directory = Path(entry.get("directory") or ".")
        file_path = Path(entry["file"])
        if not file_path.is_absolute():
            file_path = directory / file_path
        key = os.path.normcase(os.path.normpath(os.path.abspath(file_path)))
        if "arguments" in entry:
            args = list(entry["arguments"])
        else:
            args = shlex.split(entry["command"], posix=(os.name != "nt"))
        by_file[key] = (args, str(directory))
    return by_file


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

_PATH_FLAGS = ("-I", "-isystem", "-iquote", "-idirafter", "-include", "-imacros", "-F", "-isysroot", "--sysroot=")
_DROP_WITH_VALUE = {"-o", "-MF", "-MT", "-MQ", "-Xclang"}
_DROP_FLAGS = {"-c", "-MD", "-MMD", "-MP", "-MG", "-M", "-MM", "-S", "-E"}


def _expand_response_files(args: list, directory: str) -> list:
    out = []
    for a in args:
        if a.startswith("@") and len(a) > 1:
            rsp = Path(a[1:])
            rsp = rsp if rsp.is_absolute() else Path(directory) / rsp
            try:
                out.extend(shlex.split(rsp.read_text(encoding="utf-8", errors="replace"), posix=(os.name != "nt")))
                continue
            except OSError:
                LOG.warning("response file not readable: %s", rsp)
        out.append(a)
    return out


def normalize_args(args: list, directory: str, cfg: "ClangConfig", source_file: Path) -> list:
    """Turn a build command into libclang parse args.

    * relative include paths are resolved against the compile command's ``directory``
      (the #1 cause of 'file not found' for entries from a build tool),
    * options a parse does not need or that libclang rejects (-o, -MD, -c, ...) are removed,
    * ``drop_args`` / ``append_args`` from the config are applied.
    """
    args = _expand_response_files(list(args), directory)
    base = Path(directory)
    src_norm = os.path.normcase(os.path.normpath(os.path.abspath(source_file)))
    out: list = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in _DROP_WITH_VALUE:
            i += 2
            continue
        if a in _DROP_FLAGS or (a.startswith("-o") and len(a) > 2 and not a.startswith("-openmp")) \
                or a.startswith("-Fo") or a.startswith("-MF"):
            i += 1
            continue
        if any(a.startswith(d) for d in cfg.drop_args):
            i += 1
            continue
        matched = next((f for f in _PATH_FLAGS if a.startswith(f)), None)
        if matched:
            val = a[len(matched):]
            if val == "" and i + 1 < len(args) and not matched.endswith("="):  # "-I", "path"
                val = args[i + 1]
                p = Path(val)
                out.extend([matched, str(p if p.is_absolute() else (base / p))])
                i += 2
                continue
            p = Path(val) if val else None
            out.append(matched + (str(p if p.is_absolute() else (base / p)) if p else ""))
            i += 1
            continue
        if not a.startswith("-"):  # compiler executable or the source file itself
            if os.path.normcase(os.path.normpath(os.path.abspath(base / a))) == src_norm or i == 0:
                i += 1
                continue
        out.append(a)
        i += 1
    out += ["-ferror-limit=0", "-Wno-everything"]
    cfg_base = Path(cfg.base_dir)
    for a in cfg.append_args:  # relative include paths here are relative to the config file
        f = next((f for f in _PATH_FLAGS if a.startswith(f) and len(a) > len(f)), None)
        if f and not Path(a[len(f):]).is_absolute():
            a = f + str(cfg_base / a[len(f):])
        out.append(a)
    return out


_IDX_PLACEHOLDER = "{IDX}"

_IPO_LOOKUP_ROLES = {
    "Ipo_2D": ["x_axis", "curve_data", "input_x", "length_x"],
    "Ipo_3D": ["x_axis", "y_axis", "map_data", "input_x", "input_y", "length_x", "length_y"],
    "Ipo_4D": ["x_axis", "y_axis", "z_axis", "cuboid_data", "input_x", "input_y", "input_z",
               "length_x", "length_y", "length_z"],
}
_IPO_AXIS_ROLES = {"x_axis", "y_axis", "z_axis"}
_IPO_DATA_ROLES = {"curve_data", "map_data", "cuboid_data"}
_ASSIGNMENT_OPS = {"=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>="}
# libclang (>= 17) operator kinds read straight from the AST. Token offsets are not
# reliable inside macro expansions, which made `SET(x)` style writes look like reads.
_C_BINOP_ASSIGN = {22: "=", 23: "*=", 24: "/=", 25: "%=", 26: "+=", 27: "-=",
                   28: "<<=", 29: ">>=", 30: "&=", 31: "^=", 32: "|="}
_C_UNOP_INCDEC = {1, 2, 3, 4}  # x++, x--, ++x, --x
_C_UNOP_ADDROF = 5
_C_BINOP_SHORT = {20: "&&", 21: "||"}
_C_UNOP_DEREF = 6
# libc functions with a known out parameter (index of the written pointer argument); every other argument is read
_KNOWN_OUT_PARAMS = {"memcpy": {0}, "memmove": {0}, "memset": {0}, "strcpy": {0}, "strncpy": {0}, "strcat": {0},
                     "strncat": {0}, "sprintf": {0}, "snprintf": {0}}
_INT_BINOPS = {"+": lambda a, b: a + b, "-": lambda a, b: a - b, "*": lambda a, b: a * b,
               "<<": lambda a, b: a << b}
_MAX_LINES_PER_EDGE = 8
_LIST_META = ("index", "mask")   # edge metadata kept as a list of distinct values (calibration index text, bit mask)
_CTX_RELS = ("reads_var", "writes_var", "reads_calibration_field")   # edges that remember the control context of each access
_MAX_CTX_VALUES = 6

def split_index_groups(path: str):
    """`.a[x[1].s.F][2].b` -> ('.a.b', ['[x[1].s.F]', '[2]']). Brackets are matched in pairs, so an index
    expression that contains its own subscript or member access stays inside its group."""
    plain, groups, depth, start = [], [], 0, 0
    for i, ch in enumerate(path):
        if ch == "[":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "]" and depth > 0:
            depth -= 1
            if depth == 0:
                groups.append(path[start:i + 1])
        elif depth == 0:
            plain.append(ch)
    if depth > 0:                                 # unbalanced: keep the rest as one group
        groups.append(path[start:])
    return "".join(plain), groups


def _join_tokens(toks) -> str:
    """Source tokens -> compact text: spaces only between two identifier-like tokens (`a [ i ] . s` -> `a[i].s`)."""
    out = ""
    for t in toks:
        if out and (out[-1].isalnum() or out[-1] == "_") and (t[0].isalnum() or t[0] == "_"):
            out += " "
        out += t
    return out

_MAX_CALL_SEQ = 400        # call sites kept per function in its call_sequence
_MAX_DOXYGEN = 8000        # characters of a doxygen comment kept per symbol (longer ones are cut and flagged)
_MAX_STRUCT_DEPTH = 10      # nesting levels followed when a calibration struct is read as a whole
_MAX_STRUCT_MEMBERS = 500    # member leaves kept per struct type (the rest is reported as truncated)
_MAX_INDEX_VALUES = 20


class ClangExtractor:
    def __init__(self, cindex, root: Path, cfg: ClangConfig):
        self.ci = cindex
        self.K = cindex.CursorKind
        self.T = cindex.TypeKind
        K = self.K
        self._control_kinds = {K.IF_STMT, K.FOR_STMT, K.WHILE_STMT, K.DO_STMT, K.SWITCH_STMT, K.CONDITIONAL_OPERATOR}
        self.root = root
        self.cfg = cfg
        self.register_funcs = set(cfg.register_functions)
        self.cc_index = None
        cc = cfg.resolve(cfg.compile_commands)
        if cc is not None:
            if cc.is_file():
                self.cc_index = _load_compile_commands(cc)
            else:
                _warn_once("nocc", f"compile_commands.json not found at {cc}; using extra_args / defaults")
        self.nodes: dict = {}
        self.edges: dict = {}  # (src, tgt, rel) -> edge dict
        self.decl_only: set = set()
        # out-parameter analysis: how a function uses its pointer parameters, and the call sites that pass a variable
        self.param_fx: dict = {}          # func_id -> {param index: {"w", "r", "u", "fwd": {(callee_id, arg index, callee name)}}}
        self.pending_binds: list = []     # call sites passing &var / an array variable to a callee
        self.call_seq: dict = {}          # func_id -> [(end line, end col, ctx, line, callee id)]: every call site of the body
        self._ctx: list = []              # control-flow context while walking: "if", "else", "loop", "switch", "?:", "&&"
        self._defs_by_label: dict = {}
        self._cur_fn_id = None
        self._cur_params: dict = {}       # (name, line, col) of a pointer PARM_DECL -> parameter index
        self.ptr_to_rom: dict = {}
        self.can_rows: list = []          # config table rows: {index, name, file, line}
        self.can_scan: list = []          # what the CAN scan found per array: {array, role, file, line, rows, sample, skipped}
        self._can_done: set = set()
        self.can_tx: list = []            # TX functions: {function, label, macro, line, file, sources}
        self.can_calls: list = []         # getter calls in the reader function: {index, var, getter, file, line}
        self.flow = FlowRecorder(self) if cfg.data_flow else None
        self._leaf_cache: dict = {}
        self._leaf_docs: dict = {}      # struct type spelling -> {relative member path: raw doxygen comment}
        self.ptr_maps: dict = {}  # rel file -> {ptr: rom} (for the incremental cache)
        self.parse_errors = 0
        self.files_parsed = 0
        self.file_info: dict = {}  # rel file -> diagnostics / args source / counts (debug report)
        self.rejected_ptrs: dict = {}  # pointer name -> accesses ignored because not registered
        self.failed_files: list = []
        self.missing_includes: dict = {}  # header -> number of 'file not found' errors
        self.parsed_files: list = []
        self.system_dirs: set = set()
        self._typed_ops: set = set()
        self.final_decl_only: set = set()
        self.skipped_extern_decls = 0  # extern declarations seen in headers and not turned into nodes
        self.includes: dict = {}  # (including rel file, included rel file) -> line
        self._args_src = "?"
        self._pass_pt = {self.K.UNEXPOSED_EXPR, self.K.PAREN_EXPR, self.K.CSTYLE_CAST_EXPR,
                         self.K.UNARY_OPERATOR, self.K.CXX_UNARY_EXPR}
        self._array_kinds = {self.T.CONSTANTARRAY, self.T.INCOMPLETEARRAY, self.T.VARIABLEARRAY,
                             self.T.DEPENDENTSIZEDARRAY}

    # ---- ids / paths -------------------------------------------------------

    def _rel(self, path: str):
        p = Path(path)
        try:
            return p.resolve().relative_to(self.root)
        except (ValueError, OSError):
            return None

    def stem(self, path: str) -> str:
        rel = self._rel(path)
        if rel is None:  # outside the scan root: portable id (no machine path), like tree-sitter's ext_* ids
            p = Path(path)
            return _file_stem(Path("ext") / p.parent.name / p.name)
        return _file_stem(rel)

    _SYSTEM_MARKERS = ("/usr/include", "/usr/lib/", "/lib/clang/", "/lib/gcc/", "mingw", "windows kits",
                       "program files", "/msvc/", "/vc/tools/", "/include/c++/")

    def looks_system(self, path) -> bool:
        """Heuristic: compiler / OS headers are not part of the project graph (path based; also -isystem dirs)."""
        p = str(path).replace("\\", "/").lower()
        if any(m in p for m in self._SYSTEM_MARKERS):
            return True
        return any(p.startswith(d) for d in self.system_dirs)

    def sf(self, path: str) -> str:
        rel = self._rel(path)
        # always forward slashes: Windows spellings (C:\\a\\b.h) must match the keys used for file nodes
        return rel.as_posix() if rel is not None else Path(str(path)).as_posix()

    # ---- graph building ------------------------------------------------------

    def add_node(self, node_id, kind, source_file, name=None, line=None, metadata=None,
                 definition=False, decl_only=False):
        meta = dict(metadata or {})
        existing = self.nodes.get(node_id)
        if existing is None:
            node = {
                "id": node_id,
                "label": name or node_id,
                "file_type": "code",
                "type": kind,
                "source_file": self.sf(source_file) if source_file else "",
                "metadata": meta,
            }
            if line:
                node["source_location"] = f"L{line}"
            self.nodes[node_id] = node
            if decl_only:
                self.decl_only.add(node_id)
            return node_id
        existing["metadata"].update({k: v for k, v in meta.items() if k not in existing["metadata"] or definition})
        if definition and source_file:
            existing["source_file"] = self.sf(source_file)
            if line:
                existing["source_location"] = f"L{line}"
            self.decl_only.discard(node_id)
        elif line and "source_location" not in existing:
            existing["source_location"] = f"L{line}"
        return node_id

    def add_edge(self, src, tgt, relation, source_file, line=None, confidence="EXTRACTED", metadata=None):
        if src == tgt:
            return
        key = (src, tgt, relation)
        edge = self.edges.get(key)
        ctxv = None
        if relation in _CTX_RELS:                        # B1: "always" or the enclosing if / else / loop / switch / ?: / &&
            meta_ctx = (metadata or {}).get("ctx")
            ctxv = (meta_ctx if meta_ctx is not None else " > ".join(self._ctx[-3:])) or "always"
        if edge is None:
            edge = {
                "source": src, "target": tgt, "relation": relation, "confidence": confidence,
                "source_file": self.sf(source_file) if source_file else "",
                "weight": 1.0, "metadata": {k: v for k, v in (metadata or {}).items() if k != "ctx"},
            }
            if ctxv is not None:
                edge["metadata"]["ctx"] = [ctxv]
            for k in _LIST_META:
                if k in edge["metadata"]:
                    edge["metadata"][k] = [edge["metadata"][k]]
            ctx = context_for(relation)
            if ctx:
                edge["context"] = ctx
            if line:
                edge["source_location"] = f"L{line}"
                edge["metadata"]["lines"] = [line]
            self.edges[key] = edge
        else:
            if ctxv is not None:
                cl = edge["metadata"].setdefault("ctx", [])
                if ctxv not in cl and len(cl) < _MAX_CTX_VALUES:
                    cl.append(ctxv)
            for k in _LIST_META:
                if metadata and k in metadata:
                    vals = edge["metadata"].setdefault(k, [])
                    if metadata[k] not in vals and len(vals) < _MAX_INDEX_VALUES:
                        vals.append(metadata[k])
            if line:
                lines = edge["metadata"].setdefault("lines", [])
                if line not in lines and len(lines) < _MAX_LINES_PER_EDGE:
                    lines.append(line)
            if confidence == "AMBIGUOUS" or edge["confidence"] == "AMBIGUOUS":
                edge["confidence"] = "AMBIGUOUS"

    # ---- clang helpers -----------------------------------------------------------

    def _unwrap(self, c):
        while c.kind in self._pass_pt:
            kids = list(c.get_children())
            if not kids:
                return c
            c = kids[0]
        return c

    def _c_op_kind(self, cursor, fn_name):
        """Operator kind from libclang's C API, or None when this libclang lacks it."""
        try:
            fn = getattr(self.ci.conf.lib, fn_name)
            if fn_name not in self._typed_ops:
                import ctypes
                fn.argtypes = [self.ci.Cursor]
                fn.restype = ctypes.c_int
                self._typed_ops.add(fn_name)
            return int(fn(cursor))
        except Exception:
            return None

    def _peel(self, c):
        """Skip implicit casts and parentheses (not `&` / `*`)."""
        K = self.K
        while c.kind in (K.UNEXPOSED_EXPR, K.PAREN_EXPR, K.CSTYLE_CAST_EXPR):
            kids = list(c.get_children())
            if not kids:
                return c
            c = kids[0]
        return c

    # ---- out-parameter analysis ------------------------------------------------------

    @staticmethod
    def _pkey(p):
        loc = p.location
        return (p.spelling, loc.line, loc.column)

    def _is_ptr_type(self, t) -> bool:
        try:
            return t.get_canonical().kind in (self.T.POINTER, self.T.CONSTANTARRAY, self.T.INCOMPLETEARRAY)
        except Exception:
            return False

    def _param_index(self, expr):
        """Index of the tracked pointer parameter `expr` names (after casts), or None."""
        e = self._peel(expr)
        if e.kind == self.K.DECL_REF_EXPR and e.referenced is not None and e.referenced.kind == self.K.PARM_DECL:
            return self._cur_params.get(self._pkey(e.referenced))
        return None

    def _deref_chain(self, c):
        """`*p`, `p->m`, `p[i]`, `p->a[i].b` rooted at a tracked pointer parameter: (index, index exprs to walk) or None.
        A bare `p` is not a dereference (`p = x` only changes the local pointer)."""
        K, extras, deref = self.K, [], False
        for _ in range(32):
            c = self._peel(c)
            if c.kind == K.DECL_REF_EXPR:
                idx = self._param_index(c) if deref else None
                return (idx, extras) if idx is not None else None
            if c.kind == K.UNARY_OPERATOR:
                if self._c_op_kind(c, "clang_getCursorUnaryOperatorKind") != _C_UNOP_DEREF:
                    return None
                kids = list(c.get_children())
                if len(kids) != 1:
                    return None
                deref, c = True, kids[0]
                continue
            if c.kind not in (K.ARRAY_SUBSCRIPT_EXPR, K.MEMBER_REF_EXPR):
                return None
            kids = list(c.get_children())
            if not kids:
                return None
            base = self._peel(kids[0])
            if self._is_ptr_type(base.type):               # p[i] and p->m go through the pointer
                deref = True
            extras.extend(kids[1:])
            c = base
        return None

    def _fx(self, idx) -> dict:
        return self.param_fx[self._cur_fn_id][idx]

    def _handle_call_args(self, cursor, fn_id, sfile, callee_id, callee_name) -> bool:
        """Arguments that hand a variable or a pointer parameter to the callee.

        `f(&g)` / `f(g_array)`: remember the call site; once every function is known, `g` is WRITTEN if f writes
        through that parameter (and read if f reads through it), instead of always being a read.
        `f(p)` / `f(&p->m)` with p a pointer parameter of the current function: p's effect includes f's."""
        if fn_id is None:
            return False
        kids = list(cursor.get_children())
        if len(kids) < 2:
            return False
        plan = {}
        for i, a in enumerate(kids[1:]):
            b = self._peel(a)
            pidx = self._param_index(b) if self._cur_params else None
            extras = []
            if pidx is None and b.kind == self.K.UNARY_OPERATOR \
                    and self._c_op_kind(b, "clang_getCursorUnaryOperatorKind") == _C_UNOP_ADDROF:
                inner = list(b.get_children())
                if len(inner) == 1:
                    ch = self._deref_chain(inner[0]) if self._cur_params else None
                    if ch is not None:
                        pidx, extras = ch
                    else:
                        root, extras = self._lvalue_root(inner[0])
                        if root is not None:
                            plan[i] = ("bind", root.referenced, extras, True)
                            continue
            elif pidx is None and b.kind == self.K.DECL_REF_EXPR and self._is_global_var(b.referenced) \
                    and self._is_ptr_type(b.referenced.type) and \
                    b.referenced.type.get_canonical().kind != self.T.POINTER:
                plan[i] = ("bind", b.referenced, [], False)           # an array variable decays to a pointer
                continue
            if pidx is not None:
                plan[i] = ("fwd", pidx, extras)
        if not plan:
            return False
        self.walk(kids[0], fn_id, sfile)
        line = cursor.location.line
        for i, a in enumerate(kids[1:]):
            item = plan.get(i)
            if item is None:
                self.walk(a, fn_id, sfile)
            elif item[0] == "fwd":
                fx = self._fx(item[1])
                if callee_id is None:
                    fx["u"] = True
                else:
                    fx["fwd"].add((callee_id, i, callee_name))
                for x in item[2]:
                    self.walk(x, fn_id, sfile)
            else:
                var_id = self._global_var(item[1], sfile)
                self.pending_binds.append({"fn": fn_id, "callee": callee_id, "name": callee_name, "arg": i,
                                           "var": var_id, "line": line, "file": sfile, "addr": item[3],
                                           "ctx": " > ".join(self._ctx[-3:])})
                for x in item[2]:
                    self.walk(x, fn_id, sfile)
        return True

    def _param_effect(self, fid, i, name, seen):
        """(writes, reads, unknown) of pointer parameter `i` of function `fid` (callee `name`)."""
        fid = self._canon(fid)
        if name in _KNOWN_OUT_PARAMS and not (fid in self.param_fx):
            return (i in _KNOWN_OUT_PARAMS[name], i not in _KNOWN_OUT_PARAMS[name], False)
        if (fid, i) in seen:
            return (False, False, False)
        seen.add((fid, i))
        fx = self.param_fx.get(fid, {}).get(i)
        if fx is None:
            return (False, False, True)                    # no definition seen, or not a pointer parameter
        w, r, u = fx["w"], fx["r"], fx["u"]
        for cid, j, cname in fx["fwd"]:
            cw, cr, cu = self._param_effect(cid, j, cname, seen)
            w, r, u = w or cw, r or cr, u or cu
        return (w, r, u)

    def _canon(self, fid):
        """A callee seen only as a prototype (another file defines it) gets the id of its definition, like finalize()."""
        if fid in self.param_fx or fid not in self.decl_only or fid not in self.nodes:
            return fid
        defs = self._defs_by_label.get(self.nodes[fid]["label"], [])
        return defs[0] if len(defs) == 1 else fid

    def _resolve_binds(self) -> None:
        """Turn the recorded call sites into writes_var / reads_var edges and set the parameter roles."""
        binds, self.pending_binds = self.pending_binds, []
        self._defs_by_label = {}
        for nid, n in self.nodes.items():
            if n["type"] == "function" and nid not in self.decl_only:
                self._defs_by_label.setdefault(n["label"], []).append(nid)
        for b in binds:
            w, r, u = (False, False, True) if b["callee"] is None else self._param_effect(b["callee"], b["arg"], b["name"], set())
            if not (w or r or u):
                r = True                                       # the callee ignores the parameter: keep the old default
            if w:
                self.add_edge(b["fn"], b["var"], "writes_var", b["file"], b["line"],
                              metadata={"via_call": b["name"] or "", "out_param": True, "ctx": b.get("ctx", "")})
            if r or u:
                self.add_edge(b["fn"], b["var"], "reads_var", b["file"], b["line"], metadata={"ctx": b.get("ctx", "")})
                if u and b["addr"]:
                    self.edges[(b["fn"], b["var"], "reads_var")]["metadata"]["address_taken"] = True
        for fid, fx in self.param_fx.items():
            node = self.nodes.get(fid)
            params = (node or {}).get("metadata", {}).get("parameters")
            if not isinstance(params, list):
                continue
            for i, p in enumerate(params):
                if i in fx and isinstance(p, dict):
                    w, r, u = self._param_effect(fid, i, "", set())
                    if w and not u:
                        p["role"] = "in/out" if r else "out"
                    elif r and not w and not u:
                        p["role"] = "in"

    def _lvalue_root(self, c):
        """(DECL_REF of the global variable an lvalue stores into, index exprs to walk).

        Follows `.member` and `[i]` on arrays/structs (`g_arr[2] = 1`, `g_st.f = 1`
        write the variable). Stops at pointers (`p->f`, `p[i]`, `*p`): those write the
        pointee, which static analysis cannot attribute to a variable.
        """
        K, extras = self.K, []
        for _ in range(32):
            c = self._peel(c)
            if c.kind == K.DECL_REF_EXPR:
                return (c, extras) if self._is_global_var(c.referenced) else (None, [])
            if c.kind not in (K.ARRAY_SUBSCRIPT_EXPR, K.MEMBER_REF_EXPR):
                return None, []
            kids = list(c.get_children())
            if not kids:
                return None, []
            base = self._peel(kids[0])
            if base.type.get_canonical().kind == self.T.POINTER:
                return None, []
            extras.extend(kids[1:])
            c = base
        return None, []

    def _operator_str(self, cursor):
        if cursor.kind in (self.K.BINARY_OPERATOR, self.K.COMPOUND_ASSIGNMENT_OPERATOR):
            k = self._c_op_kind(cursor, "clang_getCursorBinaryOperatorKind")
            if k in _C_BINOP_ASSIGN:
                return _C_BINOP_ASSIGN[k]
        children = list(cursor.get_children())
        if len(children) != 2:
            return None
        lhs, rhs = children
        toks = [t for t in cursor.get_tokens()
                if t.extent.start.offset >= lhs.extent.end.offset and t.extent.end.offset <= rhs.extent.start.offset]
        return "".join(t.spelling for t in toks)

    # ---- CAN signal configuration (table + getter calls) -------------------------------

    @staticmethod
    def _trailing_comment(lines: list, start_line: int, end_line: int, end_col: int) -> str:
        """Text of the comment after the closing brace of a table row (`}, // name`), else any comment on its lines."""
        def cut(txt: str) -> str:
            m = re.search(r"//(.*)$", txt)
            if m:
                txt = m.group(1)
            else:
                m = re.search(r"/\*(.*?)\*/", txt)
                if not m:
                    return ""
                txt = m.group(1)
            return txt.split("//")[0].strip(" \t*/")
        if 1 <= end_line <= len(lines):
            c = cut(lines[end_line - 1][max(end_col - 1, 0):])
            if c:
                return c
        for ln in range(end_line, start_line - 1, -1):
            if 1 <= ln <= len(lines):
                c = cut(lines[ln - 1])
                if c:
                    return c
        return ""

    def _can_role(self, name: str):
        """Which CAN array is this? (names may be globs, comma separated)"""
        import fnmatch
        cfg = self.cfg

        def hit(pats):
            return any(fnmatch.fnmatchcase(name, p.strip()) for p in str(pats or "").split(",") if p.strip())
        if hit(cfg.can_sok_table):
            return "sok_table"
        if hit(cfg.can_sok_map):
            return "sok_map"
        if hit(cfg.can_maps):
            return "sig_map"
        return None

    def _can_scan(self, tu, sfile: str) -> None:
        """The configured table (rows: first member = signal index, trailing comment = CAN signal name), the arrays that
        hold the variable addresses ({index, &variable}) and the getter calls `getter(<index>, &<variable>)` inside the
        configured reader function. The arrays are found in headers too (once)."""
        K, cfg = self.K, self.cfg
        table, reader = cfg.can_table, cfg.can_reader
        lines = None
        for top in tu.cursor.get_children():
            loc = top.location
            if not loc.file:
                continue
            here = str(loc.file) == str(sfile)
            if top.kind == K.VAR_DECL and top.is_definition() and top.spelling:
                role = self._can_role(top.spelling)
                if role and (here or (top.spelling, str(loc.file)) not in self._can_done):
                    self._can_done.add((top.spelling, str(loc.file)))
                    self._can_array(top, str(loc.file), role)
                    continue
            if not here:
                continue
            if top.kind == K.VAR_DECL and top.spelling == table and top.is_definition():
                if lines is None:
                    lines = Path(sfile).read_text(encoding="latin-1", errors="replace").split("\n")
                init = next((c for c in top.get_children() if c.kind in (K.INIT_LIST_EXPR, K.UNEXPOSED_EXPR)), None)
                init = self._peel(init) if init is not None else None
                if init is None or init.kind != K.INIT_LIST_EXPR:
                    continue
                for row in init.get_children():
                    row = self._peel(row)
                    if row.kind != K.INIT_LIST_EXPR:
                        continue
                    kids = list(row.get_children())
                    idx = self._const_int(kids[0]) if kids else None
                    name = self._trailing_comment(lines, row.extent.start.line, row.extent.end.line, row.extent.end.column)
                    first = " ".join(t.spelling for t in kids[0].get_tokens()) if kids else ""
                    hint = re.sub(r"[^a-z0-9]+", "", " ".join(t.spelling for t in row.get_tokens()).casefold())
                    self.can_rows.append({"index": idx, "first": first, "name": name, "file": self.sf(sfile), "hint": hint,
                                          "line": row.extent.start.line})
            elif top.kind == K.FUNCTION_DECL and top.spelling == reader and top.is_definition():
                self._can_getters(top, sfile)
        plain = [p.strip() for p in str(cfg.can_sok_table or "").split(",") if p.strip() and not re.search(r"[*?\[]", p)]
        if plain:
            self._can_sok_text_fallback(tu, sfile, plain)

    def _can_tx_scan(self, fn, func_id, sfile: str) -> None:
        """`return MACRO(value, can_label);` The macro drops its 2nd argument, so the AST only has `(value)`; the label is read
        from the source tokens of the return statement. Functions matching can_tx_functions are trusted. With can_tx_auto every
        other function is checked too, but only a label that vanished in the expansion counts (it is not in the AST of the
        return), and later only a label that is a DBC signal name is kept - so no function names are needed."""
        import fnmatch
        pats = [p.strip() for p in str(self.cfg.can_tx_functions).split(",") if p.strip()]
        trusted = any(fnmatch.fnmatchcase(fn.spelling.casefold(), p.casefold()) for p in pats)
        if not trusted:
            if not self.cfg.can_tx_auto:
                return
            src = self._src_text(sfile)
            body = src[fn.extent.start.offset:fn.extent.end.offset]
            if not _TX_SHAPE.search(body):
                return
        K = self.K
        stack = list(fn.get_children())
        while stack:
            c = stack.pop()
            if c.kind != K.RETURN_STMT:
                stack.extend(c.get_children())
                continue
            toks = []
            for t in c.get_tokens():
                if t.spelling == ";":
                    break
                toks.append(t.spelling)
            if len(toks) < 6 or toks[0] != "return" or toks[2] != "(" or toks[-1] != ")":
                continue
            args, depth, cur = [], 0, []
            for t in toks[3:-1]:
                if t in "([{":
                    depth += 1
                elif t in ")]}":
                    depth -= 1
                if t == "," and depth == 0:
                    args.append(cur)
                    cur = []
                else:
                    cur.append(t)
            args.append(cur)
            if len(args) != 2 or len(args[1]) != 1:
                continue
            label = args[1][0].strip('"')
            if not (label and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", label)):
                continue
            if not trusted:
                if args[1][0].startswith('"') or label in self._names_in(c):
                    continue                                   # label still in the AST: a normal variable / function, not a vanished label
            self.can_tx.append({"function": func_id, "label": label, "macro": toks[1], "line": c.location.line,
                                "file": self.sf(sfile), "sources": [], "constant": self._tx_constant(c, args[0]), "auto": not trusted})

    def _src_text(self, sfile: str) -> str:
        cache = self.__dict__.setdefault("_src_cache", {})
        if sfile not in cache:
            try:
                cache[sfile] = Path(sfile).read_bytes().decode("latin-1")
            except OSError:
                cache[sfile] = ""
        return cache[sfile]

    def _names_in(self, cur) -> set:
        """Names of everything the AST of this cursor refers to (variables, functions, enum constants, members)."""
        out, stack = set(), [cur]
        while stack:
            c = stack.pop()
            if c.kind in (self.K.DECL_REF_EXPR, self.K.MEMBER_REF_EXPR, self.K.CALL_EXPR) and c.spelling:
                out.add(c.spelling)
            stack.extend(c.get_children())
        return out

    def _tx_constant(self, ret, value_toks):
        """The value argument when it is a constant scalar (no variable, no call in it): `5`, `0x10`, `SOME_ENUM`, `-1`, `1.5f`.
        Returns the value as text (enum / define names are folded by clang), or None."""
        K = self.K
        vals = [k for k in ret.get_children()]
        if not vals:
            return None
        expr = vals[0]
        stack = [expr]
        while stack:
            c = stack.pop()
            if c.kind == K.CALL_EXPR:
                return None
            if c.kind == K.DECL_REF_EXPR and c.referenced is not None and c.referenced.kind in (K.VAR_DECL, K.PARM_DECL):
                return None
            stack.extend(c.get_children())
        v = self._const_int(expr)
        if v is not None:
            return str(v)
        txt = "".join(value_toks)
        return txt if re.match(r"^[-+()0-9.eExXa-fA-FuUlL]+$", txt) and re.search(r"[0-9]", txt) else None

    def _init_list(self, decl):
        K = self.K
        init = next((c for c in decl.get_children() if c.kind in (K.INIT_LIST_EXPR, K.UNEXPOSED_EXPR)), None)
        init = self._peel(init) if init is not None else None
        return init if init is not None and init.kind == K.INIT_LIST_EXPR else None

    @staticmethod
    def _front_comment(gap: str) -> str:
        """Comment in front of an element: the text between the previous element and this one. The rest of the previous
        element's line (its own trailing comment) is skipped; the last comment before the element wins."""
        if "\n" in gap:
            gap = gap.split("\n", 1)[1]
        found = re.findall(r"//([^\n]*)|/\*(.*?)\*/", gap, re.S)
        if not found:
            return ""
        a, b = found[-1]
        return (a or b).split("//")[0].strip(" \t\r\n*/")

    def _sok_rows(self, info: dict, text: str, els: list, prev: int, sfile: str) -> None:
        """Name every element of the SokSig table: element k (0, 1, 2 ...) gets the comment behind it (or in front of it)."""
        front, after = [], []
        for a, z, _ln in els:
            front.append(self._front_comment(text[prev:a]) if a >= prev else "")
            after.append(self._after_comment(text, z))
            prev = z
        style = str(self.cfg.can_sok_comment or "auto").lower()
        if style not in ("before", "after"):
            style = "after" if els and sum(1 for x in after if x) * 2 >= len(els) else "before"
        info["comment_style"] = style
        for k, (_a, _z, ln) in enumerate(els):
            name = after[k] if style == "after" else front[k]
            hint = re.sub(r"[^a-z0-9]+", "", text[_a:_z].casefold())
            self.can_rows.append({"index": k, "first": "", "name": name, "file": self.sf(sfile), "line": ln, "src": "sok", "hint": hint})
            if not name:
                info["skipped"].append({"line": ln, "why": f"element {k}: no comment {style} it"})
            elif len(info["sample"]) < 4:
                info["sample"].append(f"{k}: {name}")
        info["rows"] = len(els)

    @staticmethod
    def _text_elements(text: str, name: str):
        """Fallback when clang cannot parse the file: top-level elements of `name[...] = { ... };` from the source text.
        Returns (open offset, [(start, end, line)], saw_preprocessor_lines) or None. #if / #else are NOT evaluated."""
        m = re.search(r"\b" + re.escape(name) + r"\s*(\[[^\]]*\])*\s*=", text)
        if not m:
            return None
        i = text.find("{", m.end())
        if i < 0:
            return None
        els, depth, n, start, pp = [], 0, len(text), None, False
        open_off, line_start = i, True
        j = i
        while j < n:
            c = text[j]
            if c == "\n":
                line_start = True
                j += 1
                continue
            if line_start and c in " \t":
                j += 1
                continue
            if line_start and c == "#":                  # preprocessor line (with continuation lines)
                pp = True
                while j < n and text[j] != "\n":
                    if text[j] == "\\" and j + 1 < n and text[j + 1] == "\n":
                        j += 1
                    j += 1
                continue
            line_start = False
            if text.startswith("//", j):
                j = text.find("\n", j)
                j = n if j < 0 else j
                continue
            if text.startswith("/*", j):
                k = text.find("*/", j + 2)
                j = n if k < 0 else k + 2
                continue
            if c in "\"'":
                q = c
                j += 1
                while j < n and text[j] != q:
                    j += 2 if text[j] == "\\" else 1
                j += 1
                continue
            if c in "{([":
                depth += 1
                if depth == 2 and start is None:
                    start = j
                j += 1
                continue
            if c in "})]":
                depth -= 1
                if depth == 1 and start is not None and c == "}":
                    els.append((start, j + 1, text.count("\n", 0, start) + 1))
                    start = None
                if depth == 0:
                    break
                j += 1
                continue
            if depth == 1 and c not in " \t\r," and start is None:      # plain element (no braces)
                k = j
                d = 0
                while k < n and not (d == 0 and text[k] in ",}"):
                    d += text[k] in "([" ; d -= text[k] in ")]"
                    k += 1
                els.append((j, k, text.count("\n", 0, j) + 1))
                j = k
                continue
            j += 1
        return open_off + 1, els, pp

    def _can_sok_text_fallback(self, tu, sfile: str, names: list) -> None:
        """The table is in this file but clang did not give an initializer list for it (parse errors: missing include path,
        unknown type or macro). Read it from the text and say why."""
        try:
            text = Path(sfile).read_bytes().decode("latin-1")
        except OSError:
            return
        errs = [f"{d.location.file}:{d.location.line}: {d.spelling}" for d in tu.diagnostics if d.severity >= 3][:4]
        for nm in names:
            if (nm, str(sfile)) in self._can_done or not re.search(r"\b" + re.escape(nm) + r"\s*\[", text):
                continue
            got = self._text_elements(text, nm)
            if not got:
                continue
            open_off, els, pp = got
            self._can_done.add((nm, str(sfile)))
            info = {"array": nm, "role": "sok_table", "file": self.sf(sfile), "line": text.count("\n", 0, open_off) + 1, "rows": 0,
                    "sample": [], "skipped": [], "from_text": True, "clang_errors": errs,
                    "warning": "clang gave no initializer list for this table, it was read from the source text"
                               + ("; #if / #else lines inside the table are NOT evaluated (all elements counted)" if pp else "")}
            self.can_scan.append(info)
            self._sok_rows(info, text, els, open_off, sfile)

    @staticmethod
    def _after_comment(text: str, end: int) -> str:
        """Comment behind an element on the same line: `}, // Signal_A` or `}, /* Signal_A */`."""
        nl = text.find("\n", end)
        rest = text[end:nl if nl >= 0 else len(text)]
        m = re.search(r"//(.*)$|/\*(.*?)\*/", rest)
        if not m:
            return ""
        return (m.group(1) if m.group(1) is not None else m.group(2)).split("//")[0].strip(" \t\r*/")

    def _can_array(self, decl, sfile: str, role: str) -> None:
        """``sok_table`` (SokSig_Data_CfgSig_ci): element k (0, 1, 2, ...) is named by the comment in front of it, values are
        ignored. ``sok_map`` (Sic_Data_CfgSokSigU8_ci) and ``sig_map`` (Sic_Data_CfgSigU8_ci / U16): rows
        ``{ <index>, &<variable> }``, ``[<index>] = &<variable>`` or flat pairs. The sok arrays are tagged ``src = "sok"`` so
        their index space never mixes with the BilSig one."""
        info = {"array": decl.spelling, "role": role, "file": self.sf(sfile), "line": decl.location.line, "rows": 0, "sample": [], "skipped": []}
        self.can_scan.append(info)
        init = self._init_list(decl)
        if init is None:
            info["skipped"].append({"line": decl.location.line, "why": "no initializer list (not a definition with { ... })"})
            return
        kids = list(init.get_children())
        if role == "sok_table":
            text = Path(sfile).read_bytes().decode("latin-1")
            els = [(el.extent.start.offset, el.extent.end.offset, el.extent.start.line) for el in kids]
            self._sok_rows(info, text, els, init.extent.start.offset + 1, sfile)
            return
        src = "sok" if role == "sok_map" else ""
        pairs = []                       # (index cursor, address cursor, line)
        flat = bool(kids) and not any(self._peel(k).kind == self.K.INIT_LIST_EXPR or self._designated(k) for k in kids)
        if flat:
            pairs = [(kids[i], kids[i + 1], kids[i].extent.start.line) for i in range(0, len(kids) - 1, 2)]
        else:
            for row in kids:
                row = row if self._designated(row) else self._peel(row)
                parts = list(row.get_children())
                if (row.kind == self.K.INIT_LIST_EXPR or self._designated(row)) and len(parts) >= 2:
                    pairs.append((parts[0], parts[1], row.extent.start.line))
                else:
                    info["skipped"].append({"line": row.extent.start.line, "why": f"row has {len(parts)} part(s), expected {{index, &variable}} or [index] = &variable"})
        for ic, ac, line in pairs:
            idx = self._const_int(ic)
            a = self._peel(ac)
            if self._c_op_kind(a, "clang_getCursorUnaryOperatorKind") == _C_UNOP_ADDROF:
                ch = list(a.get_children())
                a = self._peel(ch[0]) if ch else a
            ref, _extras = self._lvalue_root(a)
            base = {"index": idx, "getter": decl.spelling, "file": self.sf(sfile), "line": line, "src": src}
            info["rows"] += 1
            if idx is None or ref is None:
                why = "index is not a constant" if idx is None else "second part is not the address of a variable"
                info["skipped"].append({"line": line, "why": why})
                self.can_calls.append({**base, "var": None, "note": why})
            else:
                self.can_calls.append({**base, "var": self._global_var(ref, sfile), "var_name": ref.referenced.spelling})
                if len(info["sample"]) < 4:
                    info["sample"].append(f"{idx}: &{ref.referenced.spelling}")

    def _designated(self, c) -> bool:
        toks = []
        for t in c.get_tokens():
            toks.append(t.spelling)
            if len(toks) >= 1:
                break
        return c.kind == self.K.UNEXPOSED_EXPR and bool(toks) and toks[0] == "["

    def _can_getters(self, fn, sfile: str) -> None:
        K = self.K
        stack = list(fn.get_children())
        while stack:
            c = stack.pop()
            stack.extend(c.get_children())
            if c.kind != K.CALL_EXPR:
                continue
            args = list(c.get_arguments())
            if len(args) < 2:
                continue
            idx = self._const_int(args[0])
            a = self._peel(args[1])
            if self._c_op_kind(a, "clang_getCursorUnaryOperatorKind") == _C_UNOP_ADDROF:
                kids = list(a.get_children())
                a = self._peel(kids[0]) if kids else a
            ref, _extras = self._lvalue_root(a)
            if idx is None or ref is None:
                if ref is not None or idx is not None:
                    self.can_calls.append({"index": idx, "var": None, "getter": c.spelling, "file": self.sf(sfile),
                                           "line": c.location.line, "note": "index not constant" if idx is None else "no variable"})
                continue
            self.can_calls.append({"index": idx, "var": self._global_var(ref, sfile),
                                   "var_name": ref.referenced.spelling, "getter": c.spelling, "file": self.sf(sfile),
                                   "line": c.location.line})

    def _const_int(self, cursor):
        """Integer value of a constant expression as clang itself folds it (macros, enums, casts, + - ...)."""
        try:
            import ctypes
            lib = self.ci.conf.lib
            if not getattr(self, "_eval_ready", False):
                lib.clang_Cursor_Evaluate.argtypes = [self.ci.Cursor]
                lib.clang_Cursor_Evaluate.restype = ctypes.c_void_p
                lib.clang_EvalResult_getKind.argtypes = [ctypes.c_void_p]
                lib.clang_EvalResult_getKind.restype = ctypes.c_int
                lib.clang_EvalResult_getAsLongLong.argtypes = [ctypes.c_void_p]
                lib.clang_EvalResult_getAsLongLong.restype = ctypes.c_longlong
                lib.clang_EvalResult_dispose.argtypes = [ctypes.c_void_p]
                lib.clang_EvalResult_dispose.restype = None
                self._eval_ready = True
            res = lib.clang_Cursor_Evaluate(cursor)
            if res:
                try:
                    if lib.clang_EvalResult_getKind(res) == 1:        # CXEval_Int
                        return int(lib.clang_EvalResult_getAsLongLong(res))
                finally:
                    lib.clang_EvalResult_dispose(res)
        except Exception:
            pass
        return self._eval_int(cursor)

    def _eval_int(self, cursor):
        if cursor.kind in self._pass_pt:
            kids = list(cursor.get_children())
            return self._eval_int(kids[0]) if kids else None
        if cursor.kind == self.K.INTEGER_LITERAL:
            toks = [t.spelling for t in cursor.get_tokens()]
            if not toks:
                return None
            try:
                return int(toks[0].rstrip("uUlL"), 0)
            except ValueError:
                return None
        if cursor.kind == self.K.DECL_REF_EXPR:
            ref = cursor.referenced
            if ref is not None and ref.kind == self.K.ENUM_CONSTANT_DECL:
                return ref.enum_value
            return None
        if cursor.kind == self.K.BINARY_OPERATOR:
            op = self._operator_str(cursor)
            kids = list(cursor.get_children())
            if len(kids) != 2 or op not in _INT_BINOPS:
                return None
            lhs, rhs = self._eval_int(kids[0]), self._eval_int(kids[1])
            if lhs is None or rhs is None:
                return None
            return _INT_BINOPS[op](lhs, rhs)
        return None

    def _param_role(self, ptype):
        canonical = ptype.get_canonical()
        if canonical.kind == self.T.POINTER:
            is_const = canonical.get_pointee().is_const_qualified()
        elif canonical.kind in self._array_kinds:
            is_const = canonical.is_const_qualified()
        else:
            return "input"
        return "input" if is_const else "output_candidate"

    def _parameters(self, cursor):
        out = []
        for child in cursor.get_children():
            if child.kind == self.K.PARM_DECL:
                out.append({
                    "name": child.spelling or "",
                    "type": child.type.spelling if child.type else "",
                    "role": self._param_role(child.type) if child.type else "input",
                })
        return out

    def _find_base_decl_ref(self, cursor):
        if cursor.kind == self.K.DECL_REF_EXPR:
            return cursor
        for child in cursor.get_children():
            found = self._find_base_decl_ref(child)
            if found is not None:
                return found
        return None

    def _find_array_size(self, cursor):
        size = cursor.type.get_array_size()
        if size >= 0:
            return size
        if cursor.kind in self._pass_pt:
            kids = list(cursor.get_children())
            if kids:
                return self._find_array_size(kids[0])
        return -1

    def _resolve_access_path(self, cursor):
        """-> (base DECL_REF_EXPR | None, path suffix, expand | None); see extract_ast_graph.py."""
        K = self.K
        if cursor.kind == K.DECL_REF_EXPR:
            return cursor, "", None
        if cursor.kind == K.MEMBER_REF_EXPR:
            kids = list(cursor.get_children())
            if not kids:
                return None, "", None
            base, base_path, expand = self._resolve_access_path(kids[0])
            return base, f"{base_path}.{cursor.spelling}", expand
        if cursor.kind == K.ARRAY_SUBSCRIPT_EXPR:
            kids = list(cursor.get_children())
            if len(kids) < 2:
                return None, "", None
            base, base_path, expand = self._resolve_access_path(kids[0])
            idx = kids[1]
            folded = self._eval_int(idx)           # literal (0u, 0x1), enum constant, constant expression
            if folded is not None:
                return base, f"{base_path}[{folded}]", expand
            toks = [t.spelling for t in idx.get_tokens()]
            return base, f"{base_path}[?{_join_tokens(toks) or '?'}]", expand      # run-time index: keep the expression text
        if cursor.kind in self._pass_pt:
            kids = list(cursor.get_children())
            if kids:
                return self._resolve_access_path(kids[0])
            return None, "", None
        return None, "", None

    # ---- symbol nodes -----------------------------------------------------------

    def _global_var(self, ref, fallback_file):
        """Node id for a file-scope variable referenced via DECL_REF_EXPR `ref`."""
        defn = None
        try:
            defn = ref.get_definition()
        except Exception:
            pass
        decl = defn if defn is not None else (ref.canonical if ref.canonical is not None else ref)
        loc = decl.location
        vfile = str(loc.file) if loc.file else fallback_file
        node_id = make_id(self.stem(vfile), decl.spelling)
        self.add_node(node_id, "variable", vfile, name=decl.spelling, line=loc.line,
                      definition=defn is not None, decl_only=defn is None, metadata=self._doxygen_of(decl))
        return node_id

    def _is_global_var(self, ref):
        return (ref is not None and ref.kind == self.K.VAR_DECL and ref.semantic_parent is not None
                and ref.semantic_parent.kind == self.K.TRANSLATION_UNIT)

    def _is_var_definition(self, cursor) -> bool:
        """libclang reports a tentative definition (`int x;` without extern or initialiser)
        as is_definition() == False, which made every ECU global look declaration-only."""
        try:
            if cursor.is_definition():
                return True
            return cursor.storage_class != self.ci.StorageClass.EXTERN
        except Exception:
            return cursor.is_definition()

    def _mark_var_definition(self, var_id, cursor, sfile):
        node = self.nodes.get(var_id)
        if node is None:
            return
        loc = cursor.location
        dfile = str(loc.file) if loc.file else (sfile or "")
        try:
            static = cursor.storage_class == self.ci.StorageClass.STATIC
        except Exception:
            static = False
        node["metadata"].update({"storage": "static" if static else "global",
                                 "defined_in": self.sf(dfile), "defined_line": loc.line})
        self.decl_only.discard(var_id)

    # ---- handlers ----------------------------------------------------------------

    def _note_union(self, expr, plain_path, cal_id, mask):
        """The read member is a field of a union (`Gesamt` next to `Bits`): the A2L may describe the same
        storage through a sibling member. Record the sibling paths and the mask(s) used, for the A2L join."""
        e = self._unwrap(expr)
        if e.kind != self.K.MEMBER_REF_EXPR:
            return
        decl = e.referenced
        parent = decl.semantic_parent if decl is not None else None
        if parent is None or parent.kind != self.K.UNION_DECL or "." not in plain_path:
            return
        stem = plain_path.rsplit(".", 1)[0]
        aliases = set()
        try:
            for f in parent.type.get_fields():
                if f.spelling == decl.spelling:
                    continue
                anonymous = (not f.spelling) or "(anonymous" in f.spelling or "(unnamed" in f.spelling
                base = stem if anonymous else f"{stem}.{f.spelling}"
                leaves, _t = self._struct_leaves(f.type)
                if leaves:
                    aliases.update(f"{base}{leaf}" for leaf in leaves)
                elif not anonymous:
                    aliases.add(base)
        except Exception:  # pragma: no cover - libclang quirk
            return
        if not aliases:
            return
        meta = self.nodes[cal_id]["metadata"]
        meta["union_aliases"] = sorted(set(meta.get("union_aliases") or []) | aliases)[:_MAX_STRUCT_MEMBERS]
        if mask is None:
            meta["union_unmasked"] = True
        else:
            meta["union_masks"] = sorted(set(meta.get("union_masks") or []) | {mask})

    @staticmethod
    def _doxygen_of(cursor) -> dict:
        """Doxygen comment of a declaration exactly as written (libclang keeps `/** */`, `/*! */`, `///`,
        `//!` and the trailing forms `/**< */`, `///<`). No comment: no key."""
        try:
            raw = cursor.raw_comment
        except Exception:  # pragma: no cover - libclang quirk
            return {}
        if not raw:
            return {}
        from graphify.comments import fix_mojibake
        raw = fix_mojibake(raw)                  # text that was double-encoded in the source file
        if len(raw) > _MAX_DOXYGEN:
            return {"doxygen": raw[:_MAX_DOXYGEN], "doxygen_truncated": True}
        return {"doxygen": raw}

    def _member_doxygen(self, expr) -> dict:
        """Doxygen comment of the struct member that an access expression ends in (`ptr->tab[i].x` -> `x`)."""
        e = expr
        for _ in range(8):
            if e is None:
                return {}
            if e.kind == self.K.MEMBER_REF_EXPR:
                d = e.referenced
                return self._doxygen_of(d) if d is not None else {}
            kids = list(e.get_children())
            if not kids:
                return {}
            e = kids[0]
        return {}

    def _comment_meta(self, cursor) -> dict:
        """Header comment of a function (doxygen-style `/** */` or `///`, read by libclang) -> parsed metadata.
        Inactive unless `"parse_comments": true` is set in graphify-clang.json."""
        if not self.cfg.parse_comments:
            return {}
        try:
            raw = cursor.raw_comment
        except Exception:  # pragma: no cover - libclang quirk
            return {}
        if not raw:
            return {}
        from graphify.comments import parse_function_comment
        c = parse_function_comment(raw, cursor.spelling)
        meta = {}
        if c.get("summary"):
            meta["summary"] = c["summary"]
        if c.get("comment"):
            meta["comment"] = c["comment"]
        if c.get("params"):
            meta["comment_params"] = c["params"]
        if c.get("returns"):
            meta["comment_returns"] = c["returns"]
        if meta:
            meta["comment_source"] = "code"
        return meta

    def _strip_arrays(self, t):
        t = t.get_canonical()
        while t.kind in self._array_kinds:
            t = t.get_array_element_type().get_canonical()
        return t

    def _struct_leaves(self, t):
        """-> (relative member paths of all leaf fields, truncated?) for a struct/union type, else ([], False).
        Nested structs, arrays of structs and anonymous members are followed; array indices are not part of
        the path (same plain-name rule as everywhere else)."""
        t = self._strip_arrays(t)
        if t.kind != self.T.RECORD:
            return [], False
        key = t.spelling
        hit = self._leaf_cache.get(key)
        if hit is not None:
            return hit
        out: list = []
        docs: dict = {}
        truncated = [False]

        def rec(tp, prefix, depth, fld=None):
            tp = self._strip_arrays(tp)
            if tp.kind != self.T.RECORD:
                if prefix:
                    out.append(prefix)
                    d = self._doxygen_of(fld) if fld is not None else {}
                    if d:
                        docs[prefix] = d
                return
            if depth >= _MAX_STRUCT_DEPTH:
                truncated[0] = True
                return
            for f in tp.get_fields():
                if len(out) >= _MAX_STRUCT_MEMBERS:
                    truncated[0] = True
                    return
                name = f.spelling
                anonymous = (not name) or "(anonymous" in name or "(unnamed" in name
                rec(f.type, prefix if anonymous else f"{prefix}.{name}", depth + 1, f)

        rec(t, "", 0)
        self._leaf_docs[key] = docs
        self._leaf_cache[key] = (out, truncated[0])
        return self._leaf_cache[key]

    @staticmethod
    def _plain_and_index(path: str):
        """`.Tab[0][?i]` -> ('.Tab', '[0][i]', True). Indices and the run-time marker leave the node path;
        the index text goes on the edge (True = at least one index is a run-time expression)."""
        plain, groups = split_index_groups(path)
        return plain, "".join(g.replace("[?", "[", 1) for g in groups), any(g.startswith("[?") for g in groups)

    def _handle_calibration_access(self, cursor, fn_id, sfile):
        if fn_id is None:
            return False
        base, path, expand = self._resolve_access_path(cursor)
        if base is None or not path or "." not in split_index_groups(path)[0]:
            return False
        ref = base.referenced
        if ref is None or ref.kind != self.K.VAR_DECL:
            return False
        canonical = ref.canonical if ref.canonical is not None else ref
        base_name = canonical.spelling
        if base_name not in self.ptr_to_rom:
            self.rejected_ptrs[base_name] = self.rejected_ptrs.get(base_name, 0) + 1
            return False  # ordinary struct: only a REGISTERED calibration pointer proves calibration
        line = cursor.location.line
        base_id = self._global_var(ref, sfile)
        self.add_edge(fn_id, base_id, "reads_var", sfile, line)
        logical_base = self.ptr_to_rom[base_name]

        plain, idx_text, _runtime = self._plain_and_index(path)
        cal_path = f"{logical_base}{plain}"
        cal_id = make_id("calfield", cal_path)
        meta = {"calibration_path": cal_path, "accessed_via": base_name, "source_extractor": "clang",
                **self._member_doxygen(cursor)}
        self.add_node(cal_id, "calibration_field", sfile, name=cal_path, line=line, metadata=meta)
        emeta = {"index": idx_text} if idx_text else None
        # The read is certain at variable level; which element is read is the index text on the edge
        # (a number, or the run-time expression such as [i]); the element list comes from the A2L links.
        self.add_edge(fn_id, cal_id, "reads_calibration_field", sfile, line, "EXTRACTED", emeta)
        self.add_edge(base_id, cal_id, "exposes_calibration_field", sfile, line)
        self._note_union(cursor, cal_path, cal_id, None)
        # A whole struct is read (`f(ptr->Feh)`, `&ptr->Feh`): the header type lists its members, so every
        # leaf member gets its own node with the exact path. Which members the callee uses is not known: INFERRED.
        try:
            members, truncated = self._struct_leaves(cursor.type)
        except Exception:  # pragma: no cover - libclang quirk
            members, truncated = [], False
        if members:
            docs = self._leaf_docs.get(self._strip_arrays(cursor.type).spelling, {})
            for rel in members:
                m_path = f"{cal_path}{rel}"
                m_id = make_id("calfield", m_path)
                self.add_node(m_id, "calibration_field", sfile, name=m_path, line=line, metadata={
                    "calibration_path": m_path, "accessed_via": base_name, "source_extractor": "clang",
                    "from_struct_type": cal_path, **docs.get(rel, {})})
                self.add_edge(fn_id, m_id, "reads_calibration_field", sfile, line, "INFERRED", {"via": "struct_type"})
                self.add_edge(base_id, m_id, "exposes_calibration_field", sfile, line, "INFERRED")
            if truncated:
                self.nodes[cal_id]["metadata"]["members_truncated"] = True
                LOG.debug("struct %s: member list truncated (depth %d / %d members)", cal_path,
                          _MAX_STRUCT_DEPTH, _MAX_STRUCT_MEMBERS)
        return True

    def _handle_bitmask_access(self, cursor, fn_id, sfile):
        if fn_id is None or self._operator_str(cursor) != "&":
            return False
        kids = list(cursor.get_children())
        if len(kids) != 2:
            return False
        for member_side, mask_side in (kids, list(reversed(kids))):
            base, path, expand = self._resolve_access_path(member_side)
            if base is None or "." not in split_index_groups(path)[0]:
                continue
            mask = self._eval_int(mask_side)
            if mask is None:
                continue
            ref = base.referenced
            if ref is None or ref.kind != self.K.VAR_DECL:
                continue
            canonical = ref.canonical if ref.canonical is not None else ref
            if canonical.spelling not in self.ptr_to_rom:
                continue
            line = cursor.location.line
            base_id = self._global_var(ref, sfile)
            self.add_edge(fn_id, base_id, "reads_var", sfile, line)
            plain, idx_text, _runtime = self._plain_and_index(path)
            cal_path = f"{self.ptr_to_rom[canonical.spelling]}{plain}"
            cal_id = make_id("calfield", cal_path)
            self.add_node(cal_id, "calibration_field", sfile, name=cal_path, line=line, metadata={
                "calibration_path": cal_path, "accessed_via": canonical.spelling, "source_extractor": "clang",
                **self._member_doxygen(member_side)})
            emeta = {"mask": mask}
            if idx_text:
                emeta["index"] = idx_text
            self.add_edge(fn_id, cal_id, "reads_calibration_field", sfile, line, "EXTRACTED", emeta)
            self.add_edge(base_id, cal_id, "exposes_calibration_field", sfile, line)
            self._note_union(member_side, cal_path, cal_id, mask)
            return True
        return False

    def _resolve_cal_field(self, arg):
        expr = self._unwrap(arg)
        base, path, expand = self._resolve_access_path(expr)
        if base is None or "." not in split_index_groups(path)[0]:
            return None
        ref = base.referenced
        if ref is None or ref.kind != self.K.VAR_DECL:
            return None
        canonical = ref.canonical if ref.canonical is not None else ref
        if canonical.spelling not in self.ptr_to_rom:
            return None
        cal_path = f"{self.ptr_to_rom[canonical.spelling]}{self._plain_and_index(path)[0]}"
        return make_id("calfield", cal_path), cal_path

    def _resolve_var_or_cal(self, arg, sfile):
        cal = self._resolve_cal_field(arg)
        if cal is not None:
            return cal[0], cal[1], "calibration_field"
        expr = self._unwrap(arg)
        if expr.kind != self.K.DECL_REF_EXPR:
            return None
        ref = expr.referenced
        if not self._is_global_var(ref):
            return None
        return self._global_var(ref, sfile), ref.spelling, "variable"

    def _handle_ipo(self, cursor, fn_id, sfile):
        if fn_id is None:
            return
        callee = cursor.referenced
        if callee is None or not callee.spelling:
            return
        roles = next((rl for prefix, rl in _IPO_LOOKUP_ROLES.items() if callee.spelling.startswith(prefix)), None)
        if roles is None:
            return
        args = list(cursor.get_children())[1:]
        if len(args) < len(roles):
            return
        line = cursor.location.line
        resolved = {}
        for arg, role in zip(args, roles):
            if role in _IPO_AXIS_ROLES or role in _IPO_DATA_ROLES:
                res = self._resolve_cal_field(arg)
                if res is not None:
                    resolved[role] = res
        data_role = next((r for r in roles if r in _IPO_DATA_ROLES), None)
        if data_role is None or data_role not in resolved:
            return
        map_id, map_path = resolved[data_role]
        self.add_node(map_id, "calibration_field", sfile, name=map_path, line=line,
                      metadata={"calibration_path": map_path, "source_extractor": "clang"})
        for axis_role in ("x_axis", "y_axis", "z_axis"):
            if axis_role in resolved:
                ax_id, ax_path = resolved[axis_role]
                self.add_node(ax_id, "calibration_field", sfile, name=ax_path, line=line,
                              metadata={"calibration_path": ax_path, "source_extractor": "clang"})
                self.add_edge(map_id, ax_id, axis_role, sfile, line)
        for role in ("input_x", "input_y", "input_z", "length_x", "length_y", "length_z"):
            if role not in roles:
                continue
            idx = roles.index(role)
            if idx >= len(args):
                continue
            res = self._resolve_var_or_cal(args[idx], sfile)
            if res is None:
                continue
            nid, label, kind = res
            self.add_node(nid, kind, sfile, name=label)
            self.add_edge(map_id, nid, role, sfile, line)

    def _handle_assignment_write(self, cursor, fn_id, sfile):
        if fn_id is None:
            return False
        op = self._operator_str(cursor)
        if op not in _ASSIGNMENT_OPS:
            return False
        kids = list(cursor.get_children())
        if len(kids) != 2:
            return False
        lhs, rhs = kids
        handled_lhs = False
        inner = self._peel(lhs)
        if inner.kind in (self.K.MEMBER_REF_EXPR, self.K.ARRAY_SUBSCRIPT_EXPR) \
                and self._handle_calibration_access(inner, fn_id, sfile):
            handled_lhs = True
        else:
            root, extras = self._lvalue_root(lhs)
            if root is not None:
                line = cursor.location.line
                var_id = self._global_var(root.referenced, sfile)
                self.add_edge(fn_id, var_id, "writes_var", sfile, line)
                if op != "=":
                    self.add_edge(fn_id, var_id, "reads_var", sfile, line)
                for x in extras:
                    self.walk(x, fn_id, sfile)
                handled_lhs = True
            elif self._cur_params:
                pinfo = self._deref_chain(lhs)
                if pinfo is not None:                          # `*p = v`, `p->m = v`, `p[i] = v`: writes through parameter p
                    fx = self._fx(pinfo[0])
                    fx["w"] = True
                    if op != "=":
                        fx["r"] = True
                    for x in pinfo[1]:
                        self.walk(x, fn_id, sfile)
                    handled_lhs = True
        self.walk(rhs, fn_id, sfile)
        if not handled_lhs:
            self.walk(lhs, fn_id, sfile)
        return True

    def _handle_unary_access(self, cursor, fn_id, sfile):
        """`x++` / `--x` read AND write x; `&x` reads x and flags it `address_taken`
        (the callee or pointer may write it; that cannot be resolved statically)."""
        uk = self._c_op_kind(cursor, "clang_getCursorUnaryOperatorKind")
        if uk not in _C_UNOP_INCDEC and uk != _C_UNOP_ADDROF:
            return False
        kids = list(cursor.get_children())
        if len(kids) != 1:
            return False
        inner = self._peel(kids[0])
        if inner.kind in (self.K.MEMBER_REF_EXPR, self.K.ARRAY_SUBSCRIPT_EXPR) \
                and self._handle_calibration_access(inner, fn_id, sfile):
            return True
        if uk in _C_UNOP_INCDEC and self._cur_params:
            pinfo = self._deref_chain(kids[0])
            if pinfo is not None:                              # `p->n++`: reads and writes through parameter p
                fx = self._fx(pinfo[0])
                fx["w"] = fx["r"] = True
                for x in pinfo[1]:
                    self.walk(x, fn_id, sfile)
                return True
        root, extras = self._lvalue_root(kids[0])
        if root is None:
            return False
        line = cursor.location.line
        var_id = self._global_var(root.referenced, sfile)
        if uk in _C_UNOP_INCDEC:
            self.add_edge(fn_id, var_id, "writes_var", sfile, line)
            self.add_edge(fn_id, var_id, "reads_var", sfile, line)
        else:
            self.add_edge(fn_id, var_id, "reads_var", sfile, line)
            self.edges[(fn_id, var_id, "reads_var")]["metadata"]["address_taken"] = True
        for x in extras:
            self.walk(x, fn_id, sfile)
        return True

    # ---- walk ---------------------------------------------------------------------

    def walk(self, cursor, fn_id=None, sfile=None):
        K = self.K
        kind = cursor.kind
        if kind in (K.MEMBER_REF_EXPR, K.ARRAY_SUBSCRIPT_EXPR):
            if self._handle_calibration_access(cursor, fn_id, sfile):
                return
        if kind == K.BINARY_OPERATOR:
            if self._handle_bitmask_access(cursor, fn_id, sfile):
                return
            if self._handle_assignment_write(cursor, fn_id, sfile):
                return
        if kind == K.COMPOUND_ASSIGNMENT_OPERATOR:
            if self._handle_assignment_write(cursor, fn_id, sfile):
                return
        if kind == K.UNARY_OPERATOR and fn_id is not None:
            if self._handle_unary_access(cursor, fn_id, sfile):
                return

        if kind == K.FUNCTION_DECL and cursor.is_definition():
            loc = cursor.location
            fpath = str(loc.file) if loc.file else (sfile or "")
            func_id = make_id(self.stem(fpath), cursor.spelling)
            ret = cursor.result_type.spelling if cursor.result_type else ""
            self.add_node(func_id, "function", fpath, name=f"{cursor.spelling}()", line=loc.line,
                          metadata={"return_type": ret, "has_definition": True,
                                    "parameters": self._parameters(cursor), "source_extractor": "clang",
                                    **self._comment_meta(cursor), **self._doxygen_of(cursor)},
                          definition=True)
            params = [ch for ch in cursor.get_children() if ch.kind == K.PARM_DECL]
            saved = (self._cur_fn_id, self._cur_params)
            self._cur_fn_id = func_id
            self._cur_params = {self._pkey(pm): i for i, pm in enumerate(params) if self._is_ptr_type(pm.type)}
            self.param_fx[func_id] = {i: {"w": False, "r": False, "u": False, "fwd": set()} for i in self._cur_params.values()}
            for child in cursor.get_children():
                self.walk(child, func_id, fpath)
            if self.flow is not None:
                self.flow.record_function(cursor, func_id, fpath)
            if self.cfg.can_tx_functions and self.cfg.dbc:
                self._can_tx_scan(cursor, func_id, fpath)
            self._cur_fn_id, self._cur_params = saved
            return

        if kind == K.CALL_EXPR and fn_id is not None:
            callee = cursor.referenced
            callee_id = None
            if callee is not None and callee.spelling:
                defn = None
                try:
                    defn = callee.get_definition()
                except Exception:
                    pass
                target = defn if defn is not None else callee
                loc = target.location
                cfile = str(loc.file) if loc.file else (sfile or "")
                callee_id = make_id(self.stem(cfile), callee.spelling) if cfile else make_id("unknown", callee.spelling)
                self.add_node(callee_id, "function", cfile, name=f"{callee.spelling}()", line=loc.line,
                              definition=defn is not None, decl_only=defn is None,
                              metadata={"source_extractor": "clang", **self._doxygen_of(target)})
                self.add_edge(fn_id, callee_id, "calls", sfile, cursor.location.line)
                end = cursor.extent.end
                self.call_seq.setdefault(fn_id, []).append((end.line, end.column, " > ".join(self._ctx[-3:]),
                                                            cursor.location.line, callee_id))
            self._handle_ipo(cursor, fn_id, sfile)
            if cursor.spelling in self.register_funcs:
                return  # &ptr / &rom are registration plumbing, not data reads
            if self._handle_call_args(cursor, fn_id, sfile, callee_id, callee.spelling if callee is not None else ""):
                return

        if kind == K.DECL_REF_EXPR and fn_id is not None:
            ref = cursor.referenced
            if self._cur_params and ref is not None and ref.kind == K.PARM_DECL:
                pi = self._cur_params.get(self._pkey(ref))
                if pi is not None:
                    self._fx(pi)["r"] = True
            if self._is_global_var(ref):
                var_id = self._global_var(ref, sfile)
                self.add_edge(fn_id, var_id, "reads_var", sfile, cursor.location.line)

        if kind == K.FUNCTION_DECL and fn_id is None and not cursor.is_definition():
            if self.cfg.header_declarations and cursor.spelling:  # prototype in a header: file --contains--> function
                loc = cursor.location
                fpath = str(loc.file) if loc.file else (sfile or "")
                self.add_node(make_id(self.stem(fpath), cursor.spelling), "function", fpath,
                              name=f"{cursor.spelling}()", line=loc.line, decl_only=True,
                              metadata={"return_type": cursor.result_type.spelling if cursor.result_type else "",
                                        "parameters": self._parameters(cursor), "source_extractor": "clang",
                                        **self._comment_meta(cursor), **self._doxygen_of(cursor)})
            else:
                self.skipped_extern_decls += 1
            return
        if kind == K.VAR_DECL and fn_id is None and self._is_global_var(cursor):
            if self._is_var_definition(cursor):
                # `static int x;`, `int x;` (tentative definition) and `int x = 1;` all DEFINE x
                self._mark_var_definition(self._global_var(cursor, sfile), cursor, sfile)
                if self.flow is not None:
                    self.flow.record_global_init(cursor, sfile)
            elif self.cfg.header_declarations:  # `extern T x;` in a header: file --contains--> variable
                self._global_var(cursor, sfile)
            else:
                self.skipped_extern_decls += 1

        if fn_id is not None and (kind in self._control_kinds or
                                  (kind == K.BINARY_OPERATOR and self._shortcircuit(cursor))):
            self._walk_control(cursor, fn_id, sfile)
            return

        for child in cursor.get_children():
            self.walk(child, fn_id, sfile)

    def _walk_control(self, cursor, fn_id, sfile):
        """Walk if / else / loops / switch / `?:` / `&&` `||` bodies with their context pushed, so every call
        site knows whether it always runs, runs conditionally or repeatedly."""
        K, kind = self.K, cursor.kind
        kids = list(cursor.get_children())
        if kind == K.IF_STMT:
            plan = [("", kids[:1]), ("if", kids[1:2]), ("else", kids[2:])]
        elif kind == K.SWITCH_STMT:
            plan = [("", kids[:1]), ("switch", kids[1:])]
        elif kind == K.CONDITIONAL_OPERATOR:
            plan = [("", kids[:1]), ("?:", kids[1:])]
        elif kind == K.BINARY_OPERATOR:
            plan = [("", kids[:1]), (self._shortcircuit(cursor), kids[1:])]
        else:                                             # for / while / do: all parts repeat
            plan = [("loop", kids)]
        for ctx, part in plan:
            if ctx:
                self._ctx.append(ctx)
            try:
                for ch in part:
                    self.walk(ch, fn_id, sfile)
            finally:
                if ctx:
                    self._ctx.pop()

    def _shortcircuit(self, cursor) -> str:
        """`&&` / `||` (the right operand runs only conditionally), else ''."""
        return _C_BINOP_SHORT.get(self._c_op_kind(cursor, "clang_getCursorBinaryOperatorKind"), "")

    # ---- translation units ------------------------------------------------------------

    def _args_for(self, path: Path):
        if self.cc_index is not None:
            hit = self.cc_index.get(os.path.normcase(os.path.normpath(os.path.abspath(path))))
            if hit:
                args, directory = hit
                self._args_src = "compile_commands"
                return normalize_args(args, directory, self.cfg, path)
            _warn_once(f"cc:{path}", f"{path.name} not in compile_commands.json; using extra_args")
            self._args_src = "extra_args (NOT in compile_commands.json)"
        else:
            self._args_src = "extra_args"
        args = list(self.cfg.extra_args)
        if not args:
            args = [f"-I{path.parent}"]
            self._args_src = "default -I<file dir> (no compile flags: includes may be missing)"
        return normalize_args(["clang"] + args, self.cfg.base_dir, self.cfg, path)

    def _scan_registrations(self, tu_cursor) -> dict:
        found: dict = {}

        def visit(cursor):
            if cursor.kind == self.K.CALL_EXPR and cursor.spelling in self.register_funcs:
                args = list(cursor.get_children())[1:]
                if len(args) >= 2:
                    ptr = self._find_base_decl_ref(args[0])
                    rom = self._find_base_decl_ref(args[1])
                    if ptr is not None and rom is not None:
                        found[ptr.spelling] = rom.spelling
            if cursor.kind == self.K.VAR_DECL:
                for child in cursor.get_children():
                    if child.kind == self.K.TYPE_REF:
                        continue
                    rom = self._find_base_decl_ref(child)
                    if rom is not None and rom.spelling != cursor.spelling:
                        found[cursor.spelling] = rom.spelling
                    break
            for child in cursor.get_children():
                visit(child)

        visit(tu_cursor)
        return found

    @staticmethod
    def _skip(cursor) -> bool:
        loc = cursor.location
        if loc.file is None:
            return True
        try:
            return bool(loc.is_in_system_header)
        except AttributeError:
            return False

    def parse(self, path: Path):
        if not path.is_file():
            return None
        index = self.ci.Index.create()
        rel = self.sf(str(path))
        args = self._args_for(path)
        for i, a in enumerate(args):
            d = a[len("-isystem"):] if a.startswith("-isystem") and len(a) > 8 else (args[i + 1] if a == "-isystem" and i + 1 < len(args) else "")
            if d:
                self.system_dirs.add(str(d).replace("\\", "/").lower().rstrip("/") + "/")
        info = {"args_source": self._args_src, "args": args, "errors": 0, "warnings": 0, "error_samples": []}
        self.file_info[rel] = info
        LOG.debug("parse %s | args from %s | %d arg(s)", rel, self._args_src, len(args))
        LOG.debug("  args: %s", " ".join(args))
        try:
            tu = index.parse(str(path), args=args)
        except self.ci.TranslationUnitLoadError as exc:
            _warn_once(f"tu:{path}", f"clang could not load {path.name}: {exc}")
            LOG.error("FAILED to load %s: %s", rel, exc)
            info["load_error"] = str(exc)
            self.failed_files.append(rel)
            return None
        sev = self.ci.Diagnostic
        for d in tu.diagnostics:
            loc = d.location
            where = f"{self.sf(str(loc.file))}:{loc.line}:{loc.column}" if loc.file else "?"
            if d.severity >= sev.Error:
                info["errors"] += 1
                m = re.search(r"'([^']+)' file not found", d.spelling)
                if m:
                    self.missing_includes[m.group(1)] = self.missing_includes.get(m.group(1), 0) + 1
                    info.setdefault("missing_includes", []).append(m.group(1))
                if len(info["error_samples"]) < 10:
                    info["error_samples"].append(f"{where}: {d.spelling}")
                LOG.warning("clang error %s: %s", where, d.spelling)
            elif d.severity == sev.Warning:
                info["warnings"] += 1
                LOG.debug("clang warning %s: %s", where, d.spelling)
        errors = info["errors"]
        if errors:
            self.parse_errors += errors
            _warn_once(f"diag:{path}", f"{path.name}: {errors} clang error(s) "
                                       f"(first: {info['error_samples'][0]}); results may be partial. "
                                       f"Re-run with --clang-debug for all of them.")
        try:  # real include resolution (honours -I), the part tree-sitter cannot do
            for inc in tu.get_includes():
                if inc.source is None or inc.include is None:
                    continue
                if self.looks_system(inc.source.name) or self.looks_system(inc.include.name):
                    continue
                a, b = self.sf(inc.source.name), self.sf(inc.include.name)
                if a != b:
                    self.includes.setdefault((a, b), inc.location.line)
        except Exception as exc:  # pragma: no cover - libclang quirk
            LOG.debug("get_includes failed for %s: %s", rel, exc)
        self.parsed_files.append(rel)
        return tu

    def run(self, c_files: list, cached_ptr_maps: dict) -> None:
        tus = []
        for path in c_files:
            tu = self.parse(path)
            if tu is not None:
                tus.append((path, tu))
                self.files_parsed += 1
        # pass 1: calibration pointer registrations across ALL parsed files + cached ones
        for path, tu in tus:
            rel = self.sf(str(path))
            self.ptr_maps[rel] = self._scan_registrations(tu.cursor)
            LOG.debug("registrations in %s: %s", rel, self.ptr_maps[rel] or "none")
        merged = {}
        for rel, mapping in cached_ptr_maps.items():
            if rel not in self.ptr_maps:
                merged.update(mapping)
        for mapping in self.ptr_maps.values():
            merged.update(mapping)
        self.ptr_to_rom = merged
        LOG.info("calibration pointer registrations (ptr -> ROM): %s", merged or "NONE FOUND - no calibration edges can be produced")
        # pass 2: structure walk
        for path, tu in tus:
            self._pending_contains = []
            sfile = str(path)
            n0, e0 = len(self.nodes), len(self.edges)
            for child in tu.cursor.get_children():
                if self._skip(child):
                    continue
                self.walk(child, None, sfile)
            if self.cfg.dbc:
                self._can_scan(tu, sfile)
            rel = self.sf(sfile)
            self.file_info[rel]["nodes_added"] = len(self.nodes) - n0
            self.file_info[rel]["edges_added"] = len(self.edges) - e0
            LOG.info("walked %s: +%d nodes, +%d edges (before dedup)", rel,
                     len(self.nodes) - n0, len(self.edges) - e0)
        LOG.info("header declarations skipped (header_declarations=false): %d", self.skipped_extern_decls)
        if self.missing_includes:
            top = sorted(self.missing_includes.items(), key=lambda kv: -kv[1])[:15]
            LOG.warning("PREPROCESSING: %d distinct header(s) not found - add their folders as -I in "
                        "compile_commands or append_args. Most frequent: %s", len(self.missing_includes), top)
        if self.rejected_ptrs:
            LOG.debug("member accesses ignored (pointer NOT registered as calibration): %s", self.rejected_ptrs)

    # ---- finalize -----------------------------------------------------------------------

    def _add_flow_edges(self, edges: dict, remap: dict) -> None:
        """derived_from (data flow), `calls` argument variables and indirect_call (function pointers)."""
        derived, arg_sites, indirect, self_feed = self.flow.edges(remap, self.nodes)
        for tx in self.can_tx:
            summ = (getattr(self.flow, "summaries", {}) or {}).get(tx["function"]) or {}
            vs = {remap.get(it[0][1], it[0][1]) for it in summ.get("ret", ()) if it[0][0] == "g"}
            tx["sources"] = sorted(v for v in vs if v in self.nodes)
        for vid, fns in self_feed.items():
            self.nodes[vid].setdefault("metadata", {})["feeds_itself"] = fns
        for e in derived:
            edges.setdefault((e["source"], e["target"], "derived_from"), e)
        for (src, tgt), sites in arg_sites.items():
            ce = edges.get((src, tgt, "calls"))
            if ce is not None:
                ce["metadata"]["args"] = sites
        n_ind = 0
        for caller, target, line, ctx, label, sfile in indirect:
            key = (caller, target, "indirect_call")
            e = edges.get(key)
            if e is None:
                e = {"source": caller, "target": target, "relation": "indirect_call", "confidence": "INFERRED",
                     "source_file": self.nodes[caller].get("source_file", ""), "weight": 1.0,
                     "metadata": {"via": [label], "lines": [line]}, "source_location": f"L{line}"}
                edges[key] = e
                n_ind += 1
            else:
                md = e["metadata"]
                if label not in md["via"] and len(md["via"]) < 5:
                    md["via"].append(label)
                if line not in md["lines"] and len(md["lines"]) < _MAX_LINES_PER_EDGE:
                    md["lines"].append(line)
            self.call_seq.setdefault(caller, []).append((line, 10 ** 6, (ctx + " > " if ctx else "") + "ptr",
                                                         line, target))
        LOG.info("data flow: %d derived_from edge(s), %d indirect_call edge(s), %d function(s) not analysed",
                 len(derived), n_ind, self.flow.errors)

    def finalize(self):
        """-> (nodes, edges): unify decl-only symbols, collapse read+write pairs."""
        self._resolve_binds()
        by_name: dict = {}
        for nid, n in self.nodes.items():
            if n["type"] in ("function", "variable") and nid not in self.decl_only:
                by_name.setdefault((n["type"], n["label"]), []).append(nid)
        remap = {}
        for nid in list(self.decl_only):
            n = self.nodes[nid]
            defs = by_name.get((n["type"], n["label"]), [])
            if len(defs) == 1:
                remap[nid] = defs[0]
        for nid in remap:
            self.nodes.pop(nid, None)

        edges: dict = {}
        for (src, tgt, rel), e in self.edges.items():
            src, tgt = remap.get(src, src), remap.get(tgt, tgt)
            if src == tgt or src not in self.nodes or tgt not in self.nodes:
                continue
            key = (src, tgt, rel)
            if key in edges:
                prev = edges[key]
                for ln in e["metadata"].get("lines", []):
                    lines = prev["metadata"].setdefault("lines", [])
                    if ln not in lines and len(lines) < _MAX_LINES_PER_EDGE:
                        lines.append(ln)
                for cv in e["metadata"].get("ctx", []):
                    cl = prev["metadata"].setdefault("ctx", [])
                    if cv not in cl and len(cl) < _MAX_CTX_VALUES:
                        cl.append(cv)
                if e["confidence"] == "AMBIGUOUS":
                    prev["confidence"] = "AMBIGUOUS"
            else:
                e = dict(e, source=src, target=tgt)
                edges[key] = e

        if self.flow is not None:
            self._add_flow_edges(edges, remap)

        # one edge per node pair survives graph loading: merge reads_var + writes_var
        for (src, tgt, rel) in list(edges):
            if rel != "reads_var":
                continue
            w_key = (src, tgt, "writes_var")
            if w_key not in edges:
                continue
            r, w = edges.pop((src, tgt, "reads_var")), edges.pop(w_key)
            lines = sorted(set(r["metadata"].get("lines", [])) | set(w["metadata"].get("lines", [])))
            merged = dict(r, relation="reads_writes_var", context=context_for("reads_writes_var"))
            merged["metadata"] = {"lines": lines[:_MAX_LINES_PER_EDGE], "merged_from": ["reads_var", "writes_var"]}
            ctxs = list(dict.fromkeys(list(r["metadata"].get("ctx", [])) + list(w["metadata"].get("ctx", []))))
            if ctxs:
                merged["metadata"]["ctx"] = ctxs[:_MAX_CTX_VALUES]
            if r["metadata"].get("address_taken") or w["metadata"].get("address_taken"):
                merged["metadata"]["address_taken"] = True
            if lines:
                merged["source_location"] = f"L{lines[0]}"
            edges[(src, tgt, "reads_writes_var")] = merged

        for fid, seq in self.call_seq.items():             # calls of a function in execution order (end of the call expr)
            node = self.nodes.get(remap.get(fid, fid))
            if node is None:
                continue
            ordered = []
            for _el, _ec, ctx, line, cid in sorted(seq, key=lambda x: (x[0], x[1])):
                cid = remap.get(cid, cid)
                if cid in self.nodes:
                    ordered.append({"id": cid, "line": line, **({"ctx": ctx} if ctx else {})})
            if ordered:
                node["metadata"]["call_sequence"] = ordered[:_MAX_CALL_SEQ]
        self.final_decl_only = {nid for nid in self.decl_only if nid in self.nodes}
        for nid in self.final_decl_only:
            self.nodes[nid]["metadata"]["declaration_only"] = True
        return list(self.nodes.values()), list(edges.values())


# ---------------------------------------------------------------------------
# Hook called from extract()
# ---------------------------------------------------------------------------


def _cache_file(root: Path) -> Path:
    from graphify.paths import out_path
    base = out_path("cache")
    if not base.is_absolute():
        base = root / base
    return base / "clang_ptr_rom.json"


def _is_file_node(n: dict) -> bool:
    sf = str(n.get("source_file") or "").replace("\\", "/")
    return bool(sf) and str(n.get("label", "")) == sf.rsplit("/", 1)[-1]


def _replace_treesitter(all_nodes, all_edges, nodes, edges, covered: set, root: Path) -> dict:
    """extractor=clang: drop tree-sitter's symbol nodes (and every edge touching them) for the
    files clang parsed, then add clang's. File nodes and file->file edges (imports) stay: they are
    the structure clang does not provide. Files clang could NOT parse are not in ``covered`` and
    keep their tree-sitter symbols (per-file fallback)."""
    def _rel(sf: str) -> str:  # tree-sitter source_file may still be absolute at this point
        try:
            return Path(sf).resolve().relative_to(root).as_posix() if Path(sf).is_absolute() else sf.replace("\\", "/")
        except (ValueError, OSError):
            return sf

    removed_ids = {n["id"] for n in all_nodes
                   if n.get("source_file") and _rel(str(n["source_file"])) in covered and not _is_file_node(n)
                   and n.get("file_type") == "code"}
    kept_nodes = [n for n in all_nodes if n.get("id") not in removed_ids]
    kept_edges = [e for e in all_edges
                  if e.get("source") not in removed_ids and e.get("target") not in removed_ids]
    dropped_edges = len(all_edges) - len(kept_edges)
    all_nodes[:] = kept_nodes
    all_edges[:] = kept_edges

    existing = {n["id"] for n in all_nodes}
    for node in nodes:
        if node["id"] in existing:
            continue
        node["metadata"]["source_extractor"] = "clang"
        all_nodes.append(node)
        existing.add(node["id"])
    seen = {(e.get("source"), e.get("target"), e.get("relation")) for e in all_edges}
    e_added = 0
    for edge in edges:
        key = (edge["source"], edge["target"], edge["relation"])
        if key in seen or edge["source"] not in existing or edge["target"] not in existing:
            continue
        seen.add(key)
        all_edges.append(edge)
        e_added += 1
    fmap = _file_id_map(all_nodes, root)
    for node in nodes:  # file --contains--> function/variable (tree-sitter's contains edges were dropped)
        if node["type"] not in ("function", "variable") or not node.get("source_file"):
            continue
        for cfile, role in _contains_specs(node):
            file_id = fmap.get(str(cfile).replace("\\", "/"))
            if file_id and file_id in existing and file_id != node["id"]:
                key = (file_id, node["id"], "contains")
                if key not in seen:
                    seen.add(key)
                    all_edges.append({"source": file_id, "target": node["id"], "relation": "contains",
                                      "confidence": "EXTRACTED", "source_file": cfile, "weight": 1.0,
                                      "metadata": {"role": role},
                                      **({"source_location": node["source_location"]} if node.get("source_location") else {})})
                    e_added += 1
    return {"nodes_added": len(nodes), "nodes_enriched": 0, "edges_added": e_added,
            "treesitter_nodes_removed": len(removed_ids), "treesitter_edges_removed": dropped_edges}


def _contains_specs(node: dict) -> list:
    """[(file, role)] of the files that hold a symbol: a header declaration and/or the defining file."""
    meta = node.get("metadata") or {}
    sf = node.get("source_file")
    if meta.get("declaration_only"):
        return [(sf, "declaration")]
    dfile = meta.get("defined_in")
    if dfile and str(dfile).replace("\\", "/") != str(sf).replace("\\", "/"):
        return [(sf, "declaration"), (dfile, "definition")]
    return [(sf, "definition")]


def _unify_declarations(ex, nodes, edges, all_nodes, covered=None, root: Path | None = None) -> int:
    """A header declaration (decl-only clang node) whose definition is a node tree-sitter (or an earlier
    pass) already made under a different id is the SAME symbol: point the declaration's edges at that node and
    drop the duplicate. Candidates are grouped by (root-relative) source file, so the absolute-path and
    relative-path forms of one file count once; if several files define the name, the one whose stem equals the
    header's stem (vwh.h <-> vwh.c) wins, otherwise nothing is merged. ``covered`` (clang mode): never merge into
    a node that is about to be replaced."""
    def rel(sf) -> str:
        sf = str(sf or "").replace("\\", "/")
        try:
            if root is not None and Path(sf).is_absolute():
                return Path(sf).resolve().relative_to(root).as_posix()
        except (ValueError, OSError):
            pass
        return sf

    clang_ids = {n["id"] for n in nodes}
    idx: dict = {}
    for n in all_nodes:
        if n["id"] in clang_ids or _is_file_node(n) or n.get("file_type") != "code" or not n.get("source_file"):
            continue
        if covered is not None and str(n["source_file"]).replace("\\", "/") in covered:
            continue
        idx.setdefault(n.get("label"), []).append((rel(n["source_file"]), n["id"]))
    remap = {}
    for n in nodes:
        if n["id"] not in ex.final_decl_only:
            continue
        hits = idx.get(n["label"], [])
        files = {}
        for sf, nid in hits:
            files.setdefault(sf, nid)
        if len(files) > 1:
            stem = Path(str(n.get("source_file") or "")).stem.lower()
            same = {sf: nid for sf, nid in files.items() if Path(sf).stem.lower() == stem}
            files = same if len(same) == 1 else {}
        if len(files) == 1:
            remap[n["id"]] = next(iter(files.values()))
    if not remap:
        return 0
    nodes[:] = [n for n in nodes if n["id"] not in remap]
    for e in edges:
        e["source"] = remap.get(e["source"], e["source"])
        e["target"] = remap.get(e["target"], e["target"])
    edges[:] = [e for e in edges if e["source"] != e["target"]]
    return len(remap)


def _file_id_map(all_nodes, root: Path) -> dict:
    """rel source_file -> id of its tree-sitter file node (ids may still be absolute-path based here)."""
    out = {}
    for n in all_nodes:
        if not _is_file_node(n):
            continue
        sf = str(n.get("source_file") or "")
        try:
            rel = Path(sf).resolve().relative_to(root).as_posix() if Path(sf).is_absolute() else sf.replace("\\", "/")
        except (ValueError, OSError):
            rel = sf.replace("\\", "/")
        out.setdefault(rel, n["id"])
    return out


def _ensure_file_nodes(ex, nodes, all_nodes, root: Path) -> int:
    """One file node per project file clang saw (every included header, in or out of the scan root) so
    header symbols get a `contains` edge and include edges have both ends. Same id scheme tree-sitter
    uses for file nodes (path based; extract()'s id pass canonicalises it)."""
    have = set(_file_id_map(all_nodes, root))
    wanted = {str(f).replace("\\", "/") for pair in ex.includes for f in pair}
    wanted |= {str(n["source_file"]).replace("\\", "/") for n in nodes
               if n["type"] in ("function", "variable") and n.get("source_file")}
    added = 0
    existing_ids = {n.get("id") for n in all_nodes}
    for sf in sorted(wanted - have):
        if ex.looks_system(sf) or not sf.lower().endswith((".h", ".c", ".hpp", ".cpp", ".inc")):
            continue
        absolute = Path(sf) if Path(sf).is_absolute() else (root / sf)
        nid = make_id(str(absolute))
        if nid in existing_ids:
            continue
        all_nodes.append({"id": nid, "label": Path(sf).name, "file_type": "code", "source_file": sf,
                          "source_location": "L1", "metadata": {"source_extractor": "clang", "file_node_created_by": "clang"}})
        existing_ids.add(nid)
        added += 1
    return added


def _clang_import_edges(ex, all_nodes, all_edges, root: Path, replace: bool) -> int:
    """File -> file `imports` edges from clang's include resolution (same -I as the real build).
    replace=True (extractor=clang): tree-sitter `imports` edges of every file clang saw as an
    includer are dropped first (they only resolved includes next to the file), and tree-sitter
    placeholder `ext_*` nodes left without any edge are removed."""
    if not ex.includes:
        return 0
    fmap = _file_id_map(all_nodes, root)
    pairs = {}
    for (a, b), line in ex.includes.items():  # tolerate Windows spellings (backslashes)
        pairs.setdefault((str(a).replace("\\", "/"), str(b).replace("\\", "/")), line)
    if replace:
        includers = {fmap[a] for a, _ in pairs if a in fmap}
        all_edges[:] = [e for e in all_edges if not (e.get("relation") == "imports" and e.get("source") in includers)]
        used = {e.get("source") for e in all_edges} | {e.get("target") for e in all_edges}
        all_nodes[:] = [n for n in all_nodes if not (str(n.get("id", "")).startswith("ext_") and n["id"] not in used)]
    seen = {(e.get("source"), e.get("target"), e.get("relation")) for e in all_edges}
    added = 0
    for (a, b), line in sorted(pairs.items()):
        if a not in fmap or b not in fmap:
            continue
        key = (fmap[a], fmap[b], "imports")
        if key in seen:
            continue
        seen.add(key)
        all_edges.append({"source": fmap[a], "target": fmap[b], "relation": "imports", "context": "import",
                          "confidence": "EXTRACTED", "source_file": a, "source_location": f"L{line}",
                          "weight": 1.0, "metadata": {"resolved_by": "clang"}})
        added += 1
    return added


def _write_report(root: Path, cfg: ClangConfig, ex, stats: dict, c_files: list) -> Path | None:
    try:
        from graphify.paths import out_path
        out = out_path()
        out = out if out.is_absolute() else root / out
        out.mkdir(parents=True, exist_ok=True)
        path = out / "clang_report.json"
        report = {
            "extractor": cfg.extractor, "config_source": cfg.source,
            "compile_commands": str(cfg.resolve(cfg.compile_commands)) if cfg.compile_commands else None,
            "a2l": str(cfg.resolve(cfg.a2l)) if cfg.a2l else None,
            "c_files_requested": len(c_files), "c_files_parsed": ex.files_parsed if ex else 0,
            "failed_to_load": ex.failed_files if ex else [],
            "total_clang_errors": ex.parse_errors if ex else 0,
            "calibration_pointers": ex.ptr_to_rom if ex else {},
            "ignored_unregistered_pointers": ex.rejected_ptrs if ex else {},
            "missing_includes_top": dict(sorted(ex.missing_includes.items(), key=lambda kv: -kv[1])[:40]) if ex else {},
            "per_file": ex.file_info if ex else {},
            "stats": {k: v for k, v in stats.items() if k != "a2l"},
            "a2l_stats": stats.get("a2l"),
        }
        path.write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
        return path
    except Exception as exc:
        LOG.warning("could not write clang_report.json: %s", exc)
        return None


def _dbc_files(cfg) -> list:
    """`dbc` may be one file, a folder (every .dbc in it), a glob pattern, or several of these separated by `;` or `,`."""
    import glob as _glob
    out: list = []
    for tok in re.split(r"[;,]", str(cfg.dbc or "")):
        tok = tok.strip()
        if not tok:
            continue
        p = cfg.resolve(tok)
        if p is None:
            continue
        if p.is_dir():
            found = sorted((f for f in p.iterdir() if f.is_file() and f.suffix.lower() == ".dbc"), key=lambda f: f.name.lower())
        elif p.is_file():
            found = [p]
        else:
            found = sorted(Path(g) for g in _glob.glob(str(p)) if Path(g).is_file())
        for f in found:
            if f not in out:
                out.append(f)
    return out


def _apply_sok_offset(ex, cfg) -> None:
    """The enum of Sic_Data_CfgSokSigU8_ci is the element number of SokSig_Data_CfgSig_ci. Usually it equals the position
    (0, 1, 2 ...); when the enum starts at 1 (0 = "no signal") it is position + 1. auto: offset 1 when the map has no enum 0
    and its smallest enum is 1."""
    mode = str(cfg.can_sok_offset if cfg.can_sok_offset is not None else "auto").strip().lower()
    enums = sorted({c["index"] for c in ex.can_calls if c.get("src") == "sok" and c.get("index") is not None})
    if not enums:
        ex.sok_offset = {"value": 0, "mode": mode, "reason": "no sok map rows"}
        return
    if re.match(r"^-?[0-9]+$", mode):
        off, why = int(mode), "from config"
    elif enums[0] == 1:
        off, why = 1, f"enum values start at 1 (no enum 0, smallest = 1, largest = {enums[-1]}): element number = enum - 1"
    else:
        off, why = 0, f"smallest enum = {enums[0]}, largest = {enums[-1]}"
    for r in ex.can_rows:
        if r.get("src") == "sok":
            r["position"] = r["index"]
            r["index"] = r["index"] + off
    ex.sok_offset = {"value": off, "mode": mode, "reason": why}
    if off:
        print(f"[graphify] CAN scan: SokSig enum = position + {off} ({why})", file=sys.stderr)


_TX_SHAPE = re.compile(r"\breturn\s+[A-Za-z_]\w*\s*\([^;]*,\s*[A-Za-z_]\w*\s*\)\s*;")


def _can_scan_report(ex, cfg, root) -> None:
    """Says which of the configured CAN arrays / functions were found, how many rows, and which rows were skipped and why
    (graphify-out/can_scan.json + a few lines on stderr). This is the first place to look when a mapping is missing."""
    import fnmatch
    from graphify.paths import out_path
    found = {i["array"] for i in ex.can_scan}
    rows = {}
    for r in ex.can_rows:
        rows[r.get("src", "")] = rows.get(r.get("src", ""), 0) + 1
    report = {"sok_enum_offset": getattr(ex, "sok_offset", None), "arrays": ex.can_scan, "table_rows": {"bilsig": rows.get("", 0), "sok": rows.get("sok", 0)},
              "map_rows": {"bilsig": sum(1 for c in ex.can_calls if not c.get("src")), "sok": sum(1 for c in ex.can_calls if c.get("src") == "sok")},
              "not_found": []}
    if not rows.get("", 0):
        report["not_found"].append({"config": "can_table", "name": cfg.can_table})
    for role, pats in (("can_sok_table", cfg.can_sok_table), ("can_sok_map", cfg.can_sok_map), ("can_maps", cfg.can_maps)):
        for pat in [x.strip() for x in str(pats or "").split(",") if x.strip()]:
            if not any(fnmatch.fnmatchcase(a, pat) for a in found):
                report["not_found"].append({"config": role, "name": pat})
    outp = out_path()
    outp = outp if outp.is_absolute() else Path(root) / outp
    outp.mkdir(parents=True, exist_ok=True)
    (outp / "can_scan.json").write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    for i in ex.can_scan:
        sk = len(i["skipped"])
        print(f"[graphify] CAN scan: {i['array']} ({i['role']}) {i['file']}:{i['line']} -> {i['rows']} row(s)"
              + (f", {sk} skipped (see can_scan.json)" if sk else ""), file=sys.stderr)
        if i.get("warning"):
            print(f"[graphify] CAN scan: WARNING {i['array']}: {i['warning']}", file=sys.stderr)
            for er in i.get("clang_errors", [])[:2]:
                print(f"[graphify] CAN scan:   clang: {er}", file=sys.stderr)
    for nf in report["not_found"]:
        print(f"[graphify] CAN scan: {nf['config']} '{nf['name']}' not found in any parsed C file or included header", file=sys.stderr)


def run_clang_pass(paths, root, all_nodes: list, all_edges: list):
    """Run the clang (+ A2L) pass and merge its output into ``all_nodes`` / ``all_edges``.

    ``cfg.extractor``: ``both`` (default) enriches tree-sitter's graph; ``clang`` replaces
    tree-sitter's symbols for every C file clang parsed; ``treesitter`` skips this pass.
    Returns a stats dict, or None when the pass is not configured / not available.
    """
    root = Path(root).resolve()
    cfg = load_config(root)
    c_files = [Path(p).resolve() for p in paths if Path(p).suffix.lower() == ".c"]
    if cfg is None:
        if c_files:  # say WHY, once: a silent fallback looks like a bug
            _warn_once("noconfig", f"clang pass OFF (tree-sitter only): no {CONFIG_NAME} in {root} or the "
                                   f"current directory, $GRAPHIFY_CLANG_CONFIG unset, no --clang flag. "
                                   f"Run `graphify clang-check` for details.")
        return None
    log_path = _setup_logging(cfg, root)
    LOG.info("extractor=%s | config: %s | root: %s | %d C file(s) in this run", cfg.extractor, cfg.source,
             root, len(c_files))
    if cfg.extractor == "treesitter":
        LOG.info("extractor=tree-sitter chosen: clang pass skipped on purpose")
        if c_files:
            _warn_once("tsonly", "extractor = tree-sitter: clang pass skipped (as requested).")
        return None
    stats: dict = {"files": 0}
    ex = None
    if c_files:
        cindex = _load_cindex(cfg)
        if cindex is None:
            LOG.error("libclang unavailable -> falling back to tree-sitter for ALL files")
            return None
        LOG.info("libclang module: %s", getattr(cindex, "__file__", "?"))
        ex = ClangExtractor(cindex, root, cfg)
        cache_path = _cache_file(root)
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.is_file() else {}
        except (OSError, ValueError):
            cached = {}
        LOG.debug("pointer cache %s: %d file(s) cached", cache_path, len(cached))
        ex.run(c_files, cached)
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps({**cached, **ex.ptr_maps}, indent=1), encoding="utf-8")
        except OSError:
            pass
        nodes, edges = ex.finalize()
        LOG.info("clang produced %d nodes / %d edges after dedup", len(nodes), len(edges))
        if not ex.files_parsed:
            LOG.error("0 C files parsed: keeping tree-sitter output unchanged")
        else:
            stats["file_nodes_added"] = _ensure_file_nodes(ex, nodes, all_nodes, root)
            if cfg.extractor == "clang":
                covered = set(ex.parsed_files) | {n["source_file"] for n in nodes
                                                   if n["type"] in ("function", "variable") and n.get("source_file")}
                stats["declarations_unified"] = _unify_declarations(ex, nodes, edges, all_nodes, covered, root)
                if ex.failed_files:
                    _warn_once("clangfallback", "extractor = clang: these C files could not be parsed and keep "
                                                f"their tree-sitter symbols: {', '.join(ex.failed_files[:10])}")
                stats.update(_replace_treesitter(all_nodes, all_edges, nodes, edges, covered, root))
                stats["imports_added"] = _clang_import_edges(ex, all_nodes, all_edges, root, replace=True)
            else:
                stats["declarations_unified"] = _unify_declarations(ex, nodes, edges, all_nodes, None, root)
                stats.update(_merge_into(all_nodes, all_edges, nodes, edges, cfg, ex, root))
                stats["imports_added"] = _clang_import_edges(ex, all_nodes, all_edges, root, replace=False)
            LOG.info("declarations merged into existing definitions: %d", stats.get("declarations_unified", 0))
            outside = sorted({f for pair in ex.includes for f in pair if Path(f).is_absolute()})
            if outside:
                LOG.info("project files OUTSIDE the scan root (%d, e.g. %s): their symbols get ext_* ids; scan a higher folder "
                         "if they should be normal nodes", len(outside), outside[:5])
            LOG.info("clang added %d header/file node(s) and %d include edge(s) (%d include pairs seen)",
                     stats["file_nodes_added"], stats["imports_added"], len(ex.includes))
        stats["files"] = ex.files_parsed
        stats["ptr_to_rom"] = len(ex.ptr_to_rom)

    a2l_path = cfg.resolve(cfg.a2l)
    a2l_parsed = None
    if a2l_path is not None:
        if not a2l_path.is_file():
            _warn_once("noa2l", f"A2L file not found: {a2l_path}")
            LOG.error("A2L file not found: %s", a2l_path)
        else:
            from graphify.extractors.a2l import join_a2l, scan_a2l
            try:
                rel = a2l_path.resolve().relative_to(root).as_posix()
            except ValueError:
                rel = str(a2l_path.resolve())
            parsed = a2l_parsed = scan_a2l(str(a2l_path))
            LOG.info("A2L parsed: %d measurements, %d characteristics, %d axis_pts",
                     len(parsed.get("measurements", {})), len(parsed.get("characteristics", {})),
                     len(parsed.get("axis_pts", {})))
            stats["a2l"] = join_a2l(all_nodes, all_edges, parsed, rel)
            LOG.info("A2L join: %s", {k: v for k, v in stats["a2l"].items() if not k.startswith("unmatched")})
            if stats["a2l"].get("unmatched_code"):
                LOG.debug("code calibration fields with NO A2L match: %s", stats["a2l"]["unmatched_code"])
            if stats["a2l"].get("unmatched_a2l"):
                LOG.debug("A2L characteristics NOT matched by any code symbol: %s", stats["a2l"]["unmatched_a2l"])

    dbc_files = _dbc_files(cfg)
    if cfg.dbc and not dbc_files:
        _warn_once("nodbc", f"DBC file(s) not found: {cfg.dbc}")
        LOG.error("DBC file(s) not found: %s", cfg.dbc)
    if dbc_files:
        if True:
            try:
                from graphify.extractors.dbc import join_dbc, scan_dbc
                ecu0 = "" if cfg.dbc_node in ("", "*") else cfg.dbc_node
                total = {"messages": 0, "signals": 0, "TX": 0, "RX": 0, "unrelated": 0, "overlaps": [], "duplicate_signal_names": [],
                         "files": [], "failed": []}
                used_stems: set = set()
                names_in: dict = {}
                for dbc_path in dbc_files:
                    try:
                        try:
                            rel = dbc_path.resolve().relative_to(root).as_posix()
                        except ValueError:
                            rel = str(dbc_path.resolve())
                        ecu = ecu0
                        dbc_parsed = scan_dbc(str(dbc_path), ecu)
                        if ecu and ecu not in dbc_parsed["nodes"]:
                            _warn_once("dbcnode_" + dbc_path.name, f"DBC {dbc_path.name}: ECU '{ecu}' not in the DBC (nodes: {', '.join(dbc_parsed['nodes'][:12])}); whole bus is used")
                            dbc_parsed["node"] = ecu = ""
                        stem = dbc_path.stem
                        n = 2
                        while stem in used_stems:
                            stem, n = f"{dbc_path.stem}_{n}", n + 1
                        used_stems.add(stem)
                        st1 = join_dbc(all_nodes, all_edges, dbc_parsed, rel, node_filter=bool(ecu), stem=stem)
                    except Exception as exc:     # one broken file must not stop the others
                        total["failed"].append({"file": dbc_path.name, "error": str(exc)[:200]})
                        _warn_once("dbcfail_" + dbc_path.name, f"DBC {dbc_path.name} could not be read: {exc}")
                        continue
                    for k in ("messages", "signals", "TX", "RX", "unrelated"):
                        total[k] += st1[k]
                    total["overlaps"] += [f"{stem}: {o}" for o in st1["overlaps"]]
                    for nm in {m for ms in dbc_parsed["messages"].values() for m in [s["name"] for s in ms["signals"]]}:
                        names_in.setdefault(nm, set()).add(stem)
                    total["files"].append({"file": dbc_path.name, "network": stem, "messages": st1["messages"], "signals": st1["signals"],
                                           "TX": st1["TX"], "RX": st1["RX"], "unrelated": st1["unrelated"], "overlaps": len(st1["overlaps"])})
                    total["duplicate_signal_names"] += st1["duplicate_signal_names"]
                total["same_name_in_several_networks"] = sorted(nm for nm, ss in names_in.items() if len(ss) > 1)[:200]
                if total["files"]:
                    stats["dbc"] = total
                    LOG.info("DBC: %s", {k: v for k, v in total.items() if not isinstance(v, list)})
                    if total["overlaps"]:
                        _warn_once("dbcoverlap", f"DBC: {len(total['overlaps'])} overlapping signal(s), e.g. {total['overlaps'][0]}")
                    for f in total["files"]:
                        print(f"[graphify] DBC {f['file']}: {f['messages']} messages, {f['signals']} signals (TX {f['TX']}, RX {f['RX']})", file=sys.stderr)
                    if len(total["files"]) > 1:
                        print(f"[graphify] DBC total: {total['messages']} messages, {total['signals']} signals in {len(total['files'])} networks"
                              + (f"; {len(total['same_name_in_several_networks'])} signal name(s) occur in several networks" if total["same_name_in_several_networks"] else ""),
                              file=sys.stderr)
            except Exception as exc:  # never break the extraction for the CAN step
                _warn_once("dbcfail", f"DBC step failed: {exc}")
                LOG.exception("DBC step failed")
            if stats.get("dbc") and (ex.can_rows or ex.can_calls):
                try:
                    from graphify.can_map import join_can, write_outputs
                    from graphify.paths import out_path
                    _apply_sok_offset(ex, cfg)
                    res = join_can(all_nodes, all_edges, ex.can_rows, ex.can_calls)
                    outp = out_path()
                    outp = outp if outp.is_absolute() else root / outp
                    cp, _jp = write_outputs(res, outp)
                    stats["can_map"] = res["stats"]
                    st = res["stats"]
                    print(f"[graphify] CAN mapping: {st['rows']} table rows, {st['getter_calls']} getter calls, "
                          f"{st['linked_signals']} DBC signals linked to a variable -> {cp}", file=sys.stderr)
                    for k in ("rows_not_in_dbc", "rows_without_getter", "getters_without_row", "rows_without_name", "duplicate_index"):
                        if st[k]:
                            _warn_once("canmap_" + k, f"CAN mapping: {st[k]} {k.replace('_', ' ')} (see can_mapping.json)")
                except Exception as exc:
                    _warn_once("canmapfail", f"CAN mapping step failed: {exc}")
                    LOG.exception("CAN mapping step failed")
            if stats.get("dbc") and ex.can_tx:
                try:
                    from graphify.can_map import join_can_tx
                    from graphify.paths import out_path
                    outp = out_path()
                    outp = outp if outp.is_absolute() else root / outp
                    txr = join_can_tx(all_nodes, all_edges, ex.can_tx, outp)
                    stats["can_tx"] = txr["stats"]
                    print(f"[graphify] CAN TX: {txr['stats']['functions']} function(s), {txr['stats']['linked_signals']} DBC signals linked", file=sys.stderr)
                    if txr["stats"]["not_in_dbc"]:
                        _warn_once("cantx_nodbc", f"CAN TX: {txr['stats']['not_in_dbc']} label(s) are not a DBC signal (see can_tx_mapping.csv)")
                except Exception as exc:
                    _warn_once("cantxfail", f"CAN TX step failed: {exc}")
                    LOG.exception("CAN TX step failed")
            if stats.get("dbc"):
                try:
                    _can_scan_report(ex, cfg, root)
                except Exception as exc:
                    LOG.exception("CAN scan report failed: %s", exc)
            if stats.get("dbc") and not (ex.can_rows or ex.can_calls):
                LOG.info("CAN mapping: no table '%s' / reader '%s' found in the parsed C files", cfg.can_table, cfg.can_reader)

    par_path = cfg.resolve(cfg.par)
    if par_path is not None:
        if not par_path.is_file():
            _warn_once("nopar", f".par file not found: {par_path}")
            LOG.error(".par file not found: %s", par_path)
        else:
            try:
                from graphify.paths import out_path
                from graphify.params import extraction_step
                out = out_path()
                out = out if out.is_absolute() else root / out
                if a2l_parsed is None:
                    _warn_once("parnoa2l", "--par given without --a2l: values are stored, but the "
                                           "A2L/PAR/code coverage report needs the A2L too.")
                stats["par"] = extraction_step(par_path, a2l_parsed, all_nodes, out, cfg.par_name or "", edges=all_edges)
                t = stats["par"].get("totals")
                print(f"[graphify] parameters: dataset '{stats['par']['dataset']}', {stats['par']['entries']} entries"
                      + (f" | A2L {t['in_a2l']}, PAR {t['in_par']}, code {t['in_code']} of {t['parameters']} names; "
                         f"{stats['par']['by_status']} -> {stats['par']['csv']}" if t else ""), file=sys.stderr)
            except Exception as exc:  # never break the extraction for the parameter step
                _warn_once("parfail", f"parameter step failed: {exc}")
                LOG.exception("parameter step failed")

    a2l = stats.get("a2l") or {}
    if c_files and not stats.get("files"):
        _warn_once("nofiles", "clang pass ran but parsed 0 C files (all failed to load); results are tree-sitter only.")
    report = _write_report(root, cfg, ex, stats, c_files) if cfg.debug else None
    print(
        f"[graphify] clang pass ({cfg.extractor}): {stats.get('files', 0)} C file(s), "
        f"+{stats.get('nodes_added', 0)} nodes ({stats.get('nodes_enriched', 0)} enriched)"
        + (f", -{stats.get('treesitter_nodes_removed', 0)} tree-sitter nodes" if cfg.extractor == "clang" else "")
        + f", +{stats.get('edges_added', 0)} edges, +{stats.get('imports_added', 0)} include edges"
        + (f", A2L matched {a2l.get('characteristics', 0)} characteristics / "
           f"{a2l.get('measurements', 0)} measurements" if a2l else "")
        + (f" | debug log: {log_path}, report: {report}" if log_path else ""),
        file=sys.stderr,
    )
    return stats


def _merge_into(all_nodes, all_edges, nodes, edges, cfg: ClangConfig, ex: ClangExtractor, root: Path) -> dict:

    existing = {n["id"]: n for n in all_nodes if n.get("id")}
    scope = [s.lower() for s in cfg.scope]
    added = enriched = 0
    kept_ids = set(existing)
    for node in nodes:
        nid = node["id"]
        if nid in existing:
            tgt = existing[nid]
            if not tgt.get("type"):
                tgt["type"] = node["type"]
            meta = tgt.setdefault("metadata", {})
            for k, v in node["metadata"].items():
                meta.setdefault(k, v)
            if not tgt.get("source_location") and node.get("source_location"):
                tgt["source_location"] = node["source_location"]
            enriched += 1
            continue
        if scope:
            hay = f"{node.get('source_file', '')} {node.get('label', '')}".lower()
            if not any(s in hay for s in scope):
                continue
        node["metadata"]["source_extractor"] = "clang_only"
        all_nodes.append(node)
        kept_ids.add(nid)
        added += 1

    seen = {(e.get("source"), e.get("target"), e.get("relation")) for e in all_edges}
    e_added = 0
    for edge in edges:
        key = (edge["source"], edge["target"], edge["relation"])
        if key in seen or edge["source"] not in kept_ids or edge["target"] not in kept_ids:
            continue
        seen.add(key)
        all_edges.append(edge)
        e_added += 1

    # file --contains--> function/variable (deduped against tree-sitter's own contains edges)
    fmap = _file_id_map(all_nodes, root)
    for node in nodes:
        if node["type"] not in ("function", "variable") or node["id"] not in kept_ids or not node.get("source_file"):
            continue
        for cfile, role in _contains_specs(node):
            file_id = fmap.get(str(cfile).replace("\\", "/"))
            if file_id and file_id in kept_ids and file_id != node["id"]:
                key = (file_id, node["id"], "contains")
                if key not in seen:
                    seen.add(key)
                    all_edges.append({
                        "source": file_id, "target": node["id"], "relation": "contains",
                        "confidence": "EXTRACTED", "source_file": cfile, "weight": 1.0,
                        "metadata": {"role": role},
                        **({"source_location": node["source_location"]} if node.get("source_location") else {}),
                    })
                    e_added += 1
    return {"nodes_added": added, "nodes_enriched": enriched, "edges_added": e_added}


def check_setup(root: Path | None = None) -> int:
    """`graphify clang-check`: explain, step by step, whether the clang pass will run."""
    root = Path(root or ".").resolve()
    ok = True

    def line(flag, msg):
        print(f"[{'OK ' if flag else 'FAIL'}] {msg}")

    try:
        import clang.cindex as cindex  # noqa: F401
        line(True, f"python package 'libclang' importable (python: {sys.executable})")
    except ImportError:
        line(False, f"python package 'libclang' NOT installed in this Python ({sys.executable}). "
                    f"Install it into the SAME environment as graphify: "
                    f"`{sys.executable} -m pip install libclang`")
        return 1
    cfg = load_config(root)
    if cfg is None:
        line(False, f"no config found: create {root / CONFIG_NAME} (or pass --clang) - see wiki")
        return 1
    line(True, f"config loaded from {cfg.source} (base dir {cfg.base_dir}); extractor = {cfg.extractor}; debug = {cfg.debug}")
    ci = _load_cindex(cfg)
    line(ci is not None, "libclang shared library loads" if ci else "libclang could not be loaded (set \"libclang\" in the config)")
    ok &= ci is not None
    cc = cfg.resolve(cfg.compile_commands)
    if cc is None:
        line(True, "no compile_commands.json configured: using extra_args / -I<file dir> (includes may be missing)")
    else:
        line(cc.is_file(), f"compile_commands.json: {cc}")
        ok &= cc.is_file()
    a2l = cfg.resolve(cfg.a2l)
    if a2l is not None:
        line(a2l.is_file(), f"A2L file: {a2l}")
        ok &= a2l.is_file()
    n_c = sum(1 for _ in root.rglob("*.c"))
    line(n_c > 0, f"{n_c} .c file(s) under {root}")
    print("Ready: the clang pass will run on `graphify update`/`extract`." if ok else
          "Not ready: fix the FAIL lines above.")
    return 0 if ok else 1


def check_file(root: Path, c_file: Path) -> int:
    """`graphify clang-check <root> --file x.c`: parse ONE file and show the exact command,
    every error, and the headers clang could not find (preprocessing problems)."""
    root = Path(root or ".").resolve()
    cfg = load_config(root) or ClangConfig(base_dir=str(root))
    ci = _load_cindex(cfg)
    if ci is None:
        print("[FAIL] libclang not available - run `graphify clang-check` first")
        return 1
    c_file = Path(c_file)
    c_file = (c_file if c_file.is_absolute() else Path.cwd() / c_file).resolve()
    ex = ClangExtractor(ci, root, cfg)
    tu = ex.parse(c_file)
    rel = ex.sf(str(c_file))
    info = ex.file_info.get(rel, {})
    print(f"file:        {rel}")
    print(f"flags from:  {info.get('args_source')}")
    print(f"arguments:   {' '.join(info.get('args', []))}")
    if tu is None:
        print(f"[FAIL] could not load: {info.get('load_error')}")
        return 1
    print(f"errors: {info.get('errors', 0)}   warnings: {info.get('warnings', 0)}")
    for d in tu.diagnostics:
        if d.severity >= ci.Diagnostic.Error:
            loc = d.location
            print(f"  {ex.sf(str(loc.file)) if loc.file else '?'}:{loc.line}: {d.spelling}")
    if ex.missing_includes:
        print("\nHeaders NOT FOUND (preprocessing): add their folders with -I:")
        for h, n in sorted(ex.missing_includes.items(), key=lambda kv: -kv[1]):
            print(f"  {h}  (x{n})")
    return 0 if not info.get("errors") else 2
