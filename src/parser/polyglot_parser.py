from __future__ import annotations

import dataclasses
import os
import re
from pathlib import Path
from typing import Any

SKIP_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "env", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "node_modules", "bower_components", "dist", "build",
    "out", "target", ".next", ".nuxt", ".svelte-kit", "bin", "obj", ".idea", ".vscode",
    "coverage", "vendor", ".gradle", ".cache", "ai_cache", "chroma_db", "cloned_repos",
    "uploaded_repos", "data", "datasets", "outputs", "output", "logs", "tmp", "temp",
    "artifacts", "weights", "checkpoints", "site-packages",
}

SKIP_FILENAMES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
    "composer.lock", "cargo.lock", "gemfile.lock",
}

NON_INDEXABLE_EXTENSIONS = {
    # Binary / media / archives
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".svg", ".pdf",
    ".zip", ".tar", ".gz", ".7z", ".rar", ".exe", ".dll", ".so", ".dylib", ".class",
    ".jar", ".war", ".pyc", ".pyo", ".pyd", ".o", ".a", ".lib", ".wasm", ".bin",
    ".dat", ".db", ".sqlite", ".sqlite3", ".mp3", ".mp4", ".wav", ".avi", ".mov",
    ".mkv", ".ttf", ".otf", ".woff", ".woff2", ".eot",
    # ML / scientific / geospatial / bulk data files
    ".parquet", ".npy", ".npz", ".pt", ".pth", ".onnx", ".safetensors", ".gguf",
    ".pkl", ".pickle", ".h5", ".hdf5", ".nc", ".csv", ".tsv", ".geojson", ".jsonl",
    ".ndjson", ".tif", ".tiff", ".shp", ".shx", ".dbf", ".prj", ".cpg", ".gpkg",
    ".log", ".map", ".lock",
}

EXT_TO_LANG = {
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".tsx": "tsx", ".vue": "vue", ".svelte": "svelte",
    ".java": "java", ".kt": "kotlin", ".kts": "kotlin", ".scala": "scala",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp",
    ".hpp": "cpp", ".hh": "cpp", ".hxx": "cpp", ".cs": "csharp",
    ".go": "go", ".rs": "rust", ".php": "php", ".rb": "ruby",
    ".swift": "swift", ".dart": "dart", ".m": "objc", ".mm": "objc",
    ".lua": "lua", ".r": "r", ".R": "r", ".pl": "perl", ".pm": "perl",
    ".sh": "bash", ".bash": "bash", ".zsh": "bash", ".ps1": "powershell", ".psm1": "powershell",
    ".sql": "sql", ".html": "html", ".htm": "html", ".css": "css", ".scss": "scss", ".less": "less",
    ".json": "json", ".yaml": "yaml", ".yml": "yaml", ".toml": "toml", ".xml": "xml",
    ".ini": "ini", ".cfg": "ini", ".md": "markdown", ".txt": "text",
    ".ex": "elixir", ".exs": "elixir", ".hs": "haskell", ".jl": "julia",
    ".groovy": "groovy", ".sol": "solidity", ".zig": "zig", ".nim": "nim",
    ".proto": "protobuf", ".graphql": "graphql", ".gql": "graphql", ".tf": "hcl", ".hcl": "hcl",
}

CONFIG_OR_DOC_LANGS = {
    "json", "yaml", "toml", "ini", "xml", "markdown", "text",
    "css", "scss", "less", "html", "dockerfile", "makefile",
}

TS_LANG_MAP = {
    "javascript": "javascript", "typescript": "typescript", "tsx": "tsx",
    "java": "java", "c": "c", "cpp": "cpp", "csharp": "c_sharp",
    "go": "go", "rust": "rust", "php": "php", "ruby": "ruby",
    "kotlin": "kotlin", "swift": "swift", "dart": "dart", "scala": "scala",
    "lua": "lua", "bash": "bash", "sql": "sql",
}

BRACE_LANGS = {
    "javascript", "typescript", "tsx", "java", "kotlin", "scala", "c", "cpp",
    "csharp", "go", "rust", "php", "swift", "dart", "objc", "groovy", "solidity", "zig",
}

END_BLOCK_LANGS = {"ruby", "lua", "elixir", "julia"}

CALL_KEYWORDS = {
    "if", "else", "elif", "for", "while", "switch", "case", "catch", "try", "finally",
    "return", "sizeof", "typeof", "instanceof", "new", "delete", "throw", "await",
    "yield", "import", "from", "export", "class", "struct", "interface", "enum",
    "function", "def", "fn", "func", "match", "when", "select", "where", "super",
    "this", "self", "print", "println", "printf", "console", "log", "len", "range",
    "int", "float", "str", "bool", "string", "void", "var", "let", "const", "async",
    "public", "private", "protected", "static", "final", "override", "using", "namespace",
}

MAX_FILE_BYTES = 200 * 1024
MAX_FILE_PREVIEW_CHARS = 1500
MAX_FALLBACK_CHUNKS = 8

_TS_GET_PARSER: Any = None
_TS_CHECKED = False


def _get_ts_parser(lang: str) -> Any:
    global _TS_GET_PARSER, _TS_CHECKED
    if not _TS_CHECKED:
        _TS_CHECKED = True
        try:
            from tree_sitter_language_pack import get_parser
            _TS_GET_PARSER = get_parser
        except Exception:
            _TS_GET_PARSER = None
    if _TS_GET_PARSER is None:
        return None
    ts_name = TS_LANG_MAP.get(lang)
    if not ts_name:
        return None
    try:
        return _TS_GET_PARSER(ts_name)
    except Exception:
        return None


def _is_skippable_file(path: Path) -> bool:
    low_name = path.name.lower()
    if low_name in SKIP_FILENAMES or low_name.endswith((".min.js", ".min.css", ".bundle.js")):
        return True
    if path.suffix.lower() in NON_INDEXABLE_EXTENSIONS:
        return True
    try:
        size = path.stat().st_size
        if size == 0 or size > MAX_FILE_BYTES:
            return True
        with path.open("rb") as fh:
            chunk = fh.read(2048)
        return b"\x00" in chunk
    except OSError:
        return True


def _detect_language(path: Path) -> str:
    lower_name = path.name.lower()
    if lower_name == "dockerfile" or lower_name.startswith("dockerfile."):
        return "dockerfile"
    if lower_name == "makefile":
        return "makefile"
    return EXT_TO_LANG.get(path.suffix.lower(), path.suffix.lower().lstrip(".") or "text")


def _mask_comments_and_strings(source: str, lang: str) -> str:
    n = len(source)
    out = list(source)
    i = 0
    hash_comments = lang in {"ruby", "bash", "powershell", "r", "perl", "elixir", "yaml", "toml", "ini", "dockerfile", "makefile", "julia", "nim"}
    dash_comments = lang in {"sql", "lua", "haskell"}
    slash_comments = lang not in {"html", "xml", "markdown", "text", "yaml", "toml", "ini"}

    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""

        if slash_comments and ch == "/" and nxt == "/":
            while i < n and source[i] != "\n":
                out[i] = " "
                i += 1
            continue

        if slash_comments and ch == "/" and nxt == "*":
            out[i] = " "
            out[i + 1] = " "
            i += 2
            while i < n:
                if source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    out[i] = " "
                    out[i + 1] = " "
                    i += 2
                    break
                if source[i] != "\n":
                    out[i] = " "
                i += 1
            continue

        if hash_comments and ch == "#":
            while i < n and source[i] != "\n":
                out[i] = " "
                i += 1
            continue

        if dash_comments and ch == "-" and nxt == "-":
            while i < n and source[i] != "\n":
                out[i] = " "
                i += 1
            continue

        if ch in ('"', "'", "`"):
            quote = ch
            out[i] = " "
            i += 1
            while i < n:
                c = source[i]
                if c == "\\" and i + 1 < n:
                    if source[i] != "\n":
                        out[i] = " "
                    if source[i + 1] != "\n":
                        out[i + 1] = " "
                    i += 2
                    continue
                if c == quote:
                    out[i] = " "
                    i += 1
                    break
                if c != "\n":
                    out[i] = " "
                i += 1
            continue

        i += 1

    return "".join(out)


def _find_brace_end_line(masked_lines: list[str], start_idx: int) -> int:
    depth = 0
    seen_open = False
    limit = min(len(masked_lines), start_idx + 400)
    for idx in range(start_idx, limit):
        line = masked_lines[idx]
        for ch in line:
            if ch == "{":
                depth += 1
                seen_open = True
            elif ch == "}":
                depth -= 1
                if seen_open and depth <= 0:
                    return idx + 1
        if not seen_open and ";" in line and idx > start_idx:
            return idx + 1
        if not seen_open and idx >= start_idx + 4:
            return min(len(masked_lines), start_idx + 1)
    return min(len(masked_lines), start_idx + 1)


def _find_end_keyword_line(masked_lines: list[str], start_idx: int) -> int:
    depth = 1
    opener = re.compile(r"\b(def|class|module|function|if|do|while|for|case|begin)\b")
    closer = re.compile(r"\bend\b")
    limit = min(len(masked_lines), start_idx + 300)
    for idx in range(start_idx + 1, limit):
        line = masked_lines[idx]
        depth += len(opener.findall(line))
        depth -= len(closer.findall(line))
        if depth <= 0:
            return idx + 1
    return min(len(masked_lines), start_idx + 1)


def _extract_with_tree_sitter(
    source: str,
    rel_path: str,
    lang: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    parser = _get_ts_parser(lang)
    if parser is None:
        return [], []
    src_bytes = source.encode("utf-8", errors="ignore")
    tree = parser.parse(src_bytes)
    lines = source.splitlines()
    symbols: list[dict[str, Any]] = []
    imports: list[str] = []

    class_types = {
        "class_declaration", "class_definition", "class_specifier", "struct_item",
        "struct_specifier", "interface_declaration", "trait_item", "enum_declaration",
        "enum_item", "impl_item", "type_declaration", "module",
    }
    func_types = {
        "function_declaration", "function_definition", "function_item", "method_declaration",
        "method_definition", "constructor_declaration", "arrow_function",
        "function_expression", "singleton_method", "method",
    }
    import_types = {
        "import_statement", "import_declaration", "preproc_include", "use_declaration",
        "using_directive", "require_call",
    }

    def get_name(node: Any) -> str:
        name_node = node.child_by_field_name("name")
        if name_node is not None:
            return src_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8", errors="ignore").strip()
        for child in node.children:
            if child.type in ("identifier", "type_identifier", "property_identifier", "field_identifier"):
                return src_bytes[child.start_byte:child.end_byte].decode("utf-8", errors="ignore").strip()
        if node.parent is not None and node.parent.type in ("variable_declarator", "assignment_expression", "pair"):
            return get_name(node.parent)
        return ""

    def walk(node: Any, current_class: str | None = None) -> None:
        ntype = node.type
        if ntype in import_types:
            raw_imp = src_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="ignore")
            imports.append(raw_imp)
            return

        if ntype in class_types:
            cname = get_name(node)
            if cname:
                sl = node.start_point[0] + 1
                el = node.end_point[0] + 1
                sig = lines[sl - 1].strip() if 0 <= sl - 1 < len(lines) else cname
                code = "\n".join(lines[sl - 1:el])
                symbols.append({
                    "name": cname,
                    "node_type": "class",
                    "parent_class": None,
                    "start_line": sl,
                    "end_line": el,
                    "signature": sig,
                    "code": code,
                })
                for child in node.children:
                    walk(child, cname)
                return

        if ntype in func_types:
            fname = get_name(node)
            if fname and fname not in CALL_KEYWORDS:
                sl = node.start_point[0] + 1
                el = node.end_point[0] + 1
                sig = lines[sl - 1].strip() if 0 <= sl - 1 < len(lines) else fname
                code = "\n".join(lines[sl - 1:el])
                symbols.append({
                    "name": fname,
                    "node_type": "method" if current_class else "function",
                    "parent_class": current_class,
                    "start_line": sl,
                    "end_line": el,
                    "signature": sig,
                    "code": code,
                })
                return

        for child in node.children:
            walk(child, current_class)

    walk(tree.root_node, None)
    return symbols, imports


def _extract_imports_regex(source: str) -> list[str]:
    patterns = [
        r'''^\s*import\s+.*?from\s+["']([^"']+)["']''',
        r'''^\s*import\s+["']([^"']+)["']''',
        r'''require\(\s*["']([^"']+)["']\s*\)''',
        r'''^\s*#include\s*[<"]([^>"]+)[>"]''',
        r'''^\s*import\s+([A-Za-z0-9_.\*]+)\s*;?''',
        r'''^\s*(?:using|use)\s+([A-Za-z0-9_.:\\]+)\s*;?''',
        r'''^\s*(?:require|require_relative|include_once|require_once)\s+["']([^"']+)["']''',
        r'''(?:src|href)\s*=\s*["']([^"']+\.(?:js|ts|css|html|json))["']''',
    ]
    found: list[str] = []
    for pat in patterns:
        for m in re.finditer(pat, source, flags=re.MULTILINE):
            val = m.group(1).strip()
            if val:
                found.append(val)
    return found


def _extract_symbols_regex(source: str, lang: str) -> list[dict[str, Any]]:
    if lang in CONFIG_OR_DOC_LANGS:
        return []

    lines = source.splitlines()
    masked = _mask_comments_and_strings(source, lang)
    masked_lines = masked.splitlines()
    if len(masked_lines) < len(lines):
        masked_lines.extend([""] * (len(lines) - len(masked_lines)))

    symbols: list[dict[str, Any]] = []
    class_spans: list[tuple[str, int, int]] = []

    class_pat = re.compile(
        r"^\s*(?:export\s+)?(?:default\s+)?(?:public\s+|private\s+|protected\s+|internal\s+|abstract\s+|final\s+|sealed\s+|open\s+|data\s+|pub\s+)?(?:class|struct|interface|trait|enum|record|impl)\s+([A-Za-z_][A-Za-z0-9_]*)"
    )

    func_patterns = [
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\("),
        re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>"),
        re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)\s*[<(]"),
        re.compile(r"^\s*func\s+(?:\([^)]*\)\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*[<(]"),
        re.compile(r"^\s*(?:public\s+|private\s+|protected\s+|static\s+|final\s+|abstract\s+|virtual\s+|override\s+|async\s+|synchronized\s+|inline\s+|extern\s+|constexpr\s+)*(?:fun|function|def|sub|proc)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*[(<]?"),
        re.compile(r"^\s*(?:public|private|protected|internal|static|final|virtual|override|async|synchronized|inline|extern|constexpr)\s+(?:[A-Za-z_][A-Za-z0-9_<>\[\]:*&,\s]+?)\s+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*$"),
        re.compile(r"^\s*(?:[A-Za-z_][A-Za-z0-9_<>\[\]:*&]+)\s+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*\)\s*(?:const\s*)?(?:throws\s+[A-Za-z0-9_,\s]+)?\{?\s*$"),
        re.compile(r"^\s*(?:async\s+)?([A-Za-z_$][A-Za-z0-9_$]*)\s*\([^)]*\)\s*(?::\s*[A-Za-z0-9_<>\[\]|&?\s]+)?\s*\{\s*$"),
        re.compile(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE|VIEW|TRIGGER|TABLE)\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z0-9_.\"`]+)", re.IGNORECASE),
    ]

    for idx, mline in enumerate(masked_lines):
        if not mline.strip() or len(mline) > 300:
            continue
        cm = class_pat.match(mline)
        if cm:
            cname = cm.group(1)
            if cname not in CALL_KEYWORDS:
                end_line = (
                    _find_end_keyword_line(masked_lines, idx)
                    if lang in END_BLOCK_LANGS
                    else _find_brace_end_line(masked_lines, idx)
                )
                class_spans.append((cname, idx + 1, end_line))
                symbols.append({
                    "name": cname,
                    "node_type": "class",
                    "parent_class": None,
                    "start_line": idx + 1,
                    "end_line": end_line,
                    "signature": lines[idx].strip(),
                    "code": "\n".join(lines[idx:end_line]),
                })

    seen_starts: set[int] = {s["start_line"] for s in symbols}

    for idx, mline in enumerate(masked_lines):
        if (idx + 1) in seen_starts or not mline.strip() or len(mline) > 300:
            continue

        matched_name = None
        for pat in func_patterns:
            fm = pat.match(mline)
            if fm:
                cand = fm.group(1).strip('`"')
                if cand and cand not in CALL_KEYWORDS:
                    matched_name = cand
                    break

        if not matched_name:
            continue

        if lang in END_BLOCK_LANGS:
            end_line = _find_end_keyword_line(masked_lines, idx)
        elif lang == "sql":
            end_line = idx + 1
            for j in range(idx, min(len(masked_lines), idx + 120)):
                if ";" in masked_lines[j]:
                    end_line = j + 1
                    break
        elif lang in BRACE_LANGS or "{" in mline or (idx + 1 < len(masked_lines) and "{" in masked_lines[idx + 1]):
            end_line = _find_brace_end_line(masked_lines, idx)
        else:
            end_line = min(len(lines), idx + 25)

        parent_cls = None
        for cname, cstart, cend in class_spans:
            if cstart < (idx + 1) <= cend:
                parent_cls = cname
                break

        symbols.append({
            "name": matched_name,
            "node_type": "method" if parent_cls else "function",
            "parent_class": parent_cls,
            "start_line": idx + 1,
            "end_line": end_line,
            "signature": lines[idx].strip(),
            "code": "\n".join(lines[idx:end_line]),
        })
        seen_starts.add(idx + 1)

    return symbols


def _extract_calls_from_code(code: str, lang: str, self_name: str) -> set[str]:
    masked = _mask_comments_and_strings(code, lang)
    calls: set[str] = set()
    for m in re.finditer(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\s*\(", masked):
        name = m.group(1)
        if name != self_name and name not in CALL_KEYWORDS and len(name) > 1:
            calls.add(name)
    return calls


def _resolve_import_target(raw_imp: str, current_rel: str, all_files: set[str]) -> str | None:
    cleaned = raw_imp.strip().strip('"').strip("'")
    m_quote = re.search(r'''["']([^"']+)["']''', cleaned)
    if m_quote:
        cleaned = m_quote.group(1)
    if not cleaned:
        return None

    cur_dir = Path(current_rel).parent
    candidates: list[str] = []
    if cleaned.startswith("."):
        base = (cur_dir / cleaned).as_posix()
        parts: list[str] = []
        for p in base.split("/"):
            if p == "..":
                if parts:
                    parts.pop()
            elif p and p != ".":
                parts.append(p)
        norm = "/".join(parts)
        candidates.append(norm)
        for ext in EXT_TO_LANG:
            candidates.append(norm + ext)
            candidates.append(norm + "/index" + ext)
    else:
        slash_path = cleaned.replace("::", "/").replace("\\", "/").replace(".", "/")
        candidates.append(cleaned)
        candidates.append(slash_path)
        for ext in (".js", ".ts", ".tsx", ".jsx", ".py", ".java", ".go", ".rs", ".c", ".h", ".cpp", ".hpp", ".cs", ".rb", ".php"):
            candidates.append(slash_path + ext)

    for cand in candidates:
        if cand in all_files and cand != current_rel:
            return cand

    stem = Path(cleaned.replace("::", "/")).stem.lower()
    if stem and len(stem) > 2:
        matches = [f for f in all_files if f != current_rel and Path(f).stem.lower() == stem]
        if len(matches) == 1:
            return matches[0]
    return None


def _get_model_fields(cls: Any) -> dict[str, Any]:
    if hasattr(cls, "model_fields"):
        return dict(cls.model_fields)
    if hasattr(cls, "__fields__"):
        return dict(cls.__fields__)
    if dataclasses.is_dataclass(cls):
        return {f.name: f for f in dataclasses.fields(cls)}
    return {}


def _build_compatible_instance(cls: Any, values: dict[str, Any]) -> Any:
    fields = _get_model_fields(cls)
    if not fields:
        return cls(**values)
    kwargs: dict[str, Any] = {}
    for fname, finfo in fields.items():
        if fname in values:
            kwargs[fname] = values[fname]
        else:
            has_default = False
            if dataclasses.is_dataclass(cls):
                has_default = (
                    finfo.default is not dataclasses.MISSING
                    or finfo.default_factory is not dataclasses.MISSING
                )
            elif hasattr(finfo, "is_required"):
                has_default = not finfo.is_required()
            elif hasattr(finfo, "required"):
                has_default = not finfo.required
            if not has_default:
                kwargs[fname] = ""
    return cls(**kwargs)


@dataclasses.dataclass
class _PolyglotEdge:
    source: str = ""
    target: str = ""
    relation: str = "CALLS"
    edge_type: str = ""
    src: str = ""
    dst: str = ""
    from_id: str = ""
    to_id: str = ""
    source_id: str = ""
    target_id: str = ""
    relation_type: str = ""

    def __post_init__(self) -> None:
        self.source = self.source or self.source_id or self.src or self.from_id
        self.target = self.target or self.target_id or self.dst or self.to_id
        self.relation = self.relation or self.relation_type or self.edge_type or "CALLS"
        self.source_id = self.source_id or self.source
        self.target_id = self.target_id or self.target
        self.src = self.src or self.source
        self.dst = self.dst or self.target
        self.from_id = self.from_id or self.source
        self.to_id = self.to_id or self.target
        self.edge_type = self.edge_type or self.relation
        self.relation_type = self.relation_type or self.relation


def _find_ast_classes(ast_module: Any) -> tuple[Any, Any, Any]:
    repo_cls = getattr(ast_module, "ParsedRepository", None)
    node_cls = getattr(ast_module, "CodeNode", None)
    edge_cls = (
        getattr(ast_module, "CodeEdge", None)
        or getattr(ast_module, "CodeRelation", None)
        or getattr(ast_module, "GraphEdge", None)
        or _PolyglotEdge
    )
    return repo_cls, node_cls, edge_cls


def _make_node(node_cls: Any, data: dict[str, Any]) -> Any:
    values = {
        "node_id": data["node_id"],
        "id": data["node_id"],
        "name": data["name"],
        "symbol_name": data["name"],
        "node_type": data["node_type"],
        "type": data["node_type"],
        "kind": data["node_type"],
        "file_path": data["file_path"],
        "filepath": data["file_path"],
        "path": data["file_path"],
        "module": data["module"],
        "module_name": data["module"],
        "start_line": data["start_line"],
        "end_line": data["end_line"],
        "signature": data["signature"],
        "code": data["code"],
        "source_code": data["code"],
        "source": data["code"],
        "content": data["code"],
        "docstring": data["docstring"],
        "language": data["language"],
        "parent_id": data.get("parent_id"),
        "calls": data.get("calls", []),
        "imports": data.get("imports", []),
    }
    return _build_compatible_instance(node_cls, values)


def _make_edge(edge_cls: Any, src: str, dst: str, rel: str) -> Any:
    values = {
        "source": src,
        "source_id": src,
        "src": src,
        "target": dst,
        "target_id": dst,
        "dst": dst,
        "relation": rel,
        "relation_type": rel,
        "edge_type": rel,
        "kind": rel,
        "type": rel,
    }
    return _build_compatible_instance(edge_cls, values)


def _iter_non_python_files(repo_root: Path) -> list[Path]:
    """Walk the repo while pruning ignored and hidden directories immediately."""
    collected: list[Path] = []
    for root, dirnames, filenames in os.walk(repo_root, topdown=True):
        dirnames[:] = sorted(
            d for d in dirnames
            if not d.startswith(".") and d.lower() not in SKIP_DIRS
        )
        root_path = Path(root)
        for fname in sorted(filenames):
            if fname.startswith(".") or fname.lower().endswith(".py"):
                continue
            fpath = root_path / fname
            if _is_skippable_file(fpath):
                continue
            collected.append(fpath)
    return collected


def parse_repository_universal(
    repo_path: str | Path,
    py_parser_fn: Any,
    ast_module: Any,
    *args: Any,
    **kwargs: Any,
) -> Any:
    repo_root = Path(repo_path).resolve()
    repo_cls, node_cls, edge_cls = _find_ast_classes(ast_module)

    parsed_repo = None
    try:
        parsed_repo = py_parser_fn(repo_root, *args, **kwargs)
    except Exception:
        parsed_repo = None

    non_py_files = _iter_non_python_files(repo_root)
    if not non_py_files and parsed_repo is not None:
        return parsed_repo

    if parsed_repo is None and repo_cls is not None:
        parsed_repo = _build_compatible_instance(
            repo_cls,
            {
                "repo_path": str(repo_root),
                "root_path": str(repo_root),
                "nodes": [],
                "edges": [],
                "relations": [],
                "files": [],
                "file_count": 0,
                "files_parsed": 0,
            },
        )

    if parsed_repo is None or node_cls is None or edge_cls is None:
        return parsed_repo

    nodes_attr = "nodes" if hasattr(parsed_repo, "nodes") else next(
        (k for k in vars(parsed_repo) if isinstance(getattr(parsed_repo, k), list)),
        "nodes",
    )
    edges_attr = (
        "edges" if hasattr(parsed_repo, "edges")
        else ("relations" if hasattr(parsed_repo, "relations") else "edges")
    )

    existing_nodes = list(getattr(parsed_repo, nodes_attr, []))
    existing_edges = list(getattr(parsed_repo, edges_attr, []))

    all_rel_files: set[str] = {
        getattr(n, "file_path", "") for n in existing_nodes if getattr(n, "file_path", "")
    }
    for fpath in non_py_files:
        all_rel_files.add(fpath.relative_to(repo_root).as_posix())

    new_node_records: list[dict[str, Any]] = []
    raw_edges: list[tuple[str, str, str]] = []
    seen_node_ids: set[str] = {
        getattr(n, "node_id", getattr(n, "id", "")) for n in existing_nodes
    }

    symbol_by_name: dict[str, list[tuple[str, str]]] = {}
    for n in existing_nodes:
        nid = getattr(n, "node_id", getattr(n, "id", ""))
        nname = getattr(n, "name", "")
        nfile = getattr(n, "file_path", "")
        if nid and nname:
            symbol_by_name.setdefault(nname, []).append((nid, nfile))

    file_imports_map: dict[str, set[str]] = {}
    file_call_candidates: list[tuple[str, str, str, str, str]] = []

    for fpath in non_py_files:
        try:
            source = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if not source.strip():
            continue

        rel_path = fpath.relative_to(repo_root).as_posix()
        lang = _detect_language(fpath)
        lines = source.splitlines()
        total_lines = max(1, len(lines))
        module_name = rel_path.rsplit(".", 1)[0].replace("/", ".")

        if rel_path not in seen_node_ids:
            preview_code = source[:MAX_FILE_PREVIEW_CHARS]
            new_node_records.append({
                "node_id": rel_path,
                "name": fpath.name,
                "node_type": "file",
                "file_path": rel_path,
                "module": module_name,
                "start_line": 1,
                "end_line": total_lines,
                "signature": f"[{lang}] {rel_path}",
                "code": preview_code,
                "docstring": f"{lang} source file ({total_lines} lines)",
                "language": lang,
                "parent_id": None,
            })
            seen_node_ids.add(rel_path)

        # Keep config/doc/markup files as a single fast file node
        if lang in CONFIG_OR_DOC_LANGS:
            for imp in _extract_imports_regex(source):
                target = _resolve_import_target(imp, rel_path, all_rel_files)
                if target:
                    raw_edges.append((rel_path, target, "IMPORTS"))
            continue

        symbols, ts_imports = _extract_with_tree_sitter(source, rel_path, lang)
        if not symbols:
            symbols = _extract_symbols_regex(source, lang)
        raw_imports = ts_imports + _extract_imports_regex(source)

        resolved_imps: set[str] = set()
        for imp in raw_imports:
            target = _resolve_import_target(imp, rel_path, all_rel_files)
            if target:
                resolved_imps.add(target)
                raw_edges.append((rel_path, target, "IMPORTS"))
        file_imports_map[rel_path] = resolved_imps

        class_id_map: dict[str, str] = {}
        for sym in symbols:
            sname = sym["name"]
            stype = sym["node_type"]
            pcls = sym.get("parent_class")
            base_id = (
                f"{rel_path}::{pcls}.{sname}" if (stype == "method" and pcls)
                else f"{rel_path}::{sname}"
            )
            nid = base_id if base_id not in seen_node_ids else f"{base_id}@L{sym['start_line']}"
            seen_node_ids.add(nid)

            if stype == "class":
                class_id_map[sname] = nid

            parent_id = class_id_map.get(pcls) if (stype == "method" and pcls) else rel_path
            raw_edges.append((parent_id or rel_path, nid, "DEFINES"))

            new_node_records.append({
                "node_id": nid,
                "name": sname,
                "node_type": stype,
                "file_path": rel_path,
                "module": module_name,
                "start_line": sym["start_line"],
                "end_line": sym["end_line"],
                "signature": sym["signature"],
                "code": sym["code"],
                "docstring": f"{lang} {stype} in {rel_path}",
                "language": lang,
                "parent_id": parent_id,
            })
            symbol_by_name.setdefault(sname, []).append((nid, rel_path))
            if stype in ("function", "method"):
                file_call_candidates.append((nid, rel_path, sname, sym["code"], lang))

        if not symbols and total_lines > 120:
            chunk_size = 120
            chunks_added = 0
            for start in range(0, total_lines, chunk_size):
                if chunks_added >= MAX_FALLBACK_CHUNKS:
                    break
                end = min(total_lines, start + chunk_size)
                chunk_code = "\n".join(lines[start:end])
                if not chunk_code.strip():
                    continue
                cname = f"{fpath.stem}_L{start + 1}_{end}"
                nid = f"{rel_path}::{cname}"
                if nid in seen_node_ids:
                    continue
                seen_node_ids.add(nid)
                chunks_added += 1
                raw_edges.append((rel_path, nid, "DEFINES"))
                new_node_records.append({
                    "node_id": nid,
                    "name": cname,
                    "node_type": "function",
                    "file_path": rel_path,
                    "module": module_name,
                    "start_line": start + 1,
                    "end_line": end,
                    "signature": f"[{lang}] {rel_path}:L{start + 1}-L{end}",
                    "code": chunk_code,
                    "docstring": f"{lang} block L{start + 1}-L{end}",
                    "language": lang,
                    "parent_id": rel_path,
                })

    for caller_id, caller_file, caller_name, caller_code, lang in file_call_candidates:
        called_names = _extract_calls_from_code(caller_code, lang, caller_name)
        imported_files = file_imports_map.get(caller_file, set())
        for cname in called_names:
            targets = symbol_by_name.get(cname)
            if not targets:
                continue
            chosen = [tid for tid, tfile in targets if tfile == caller_file and tid != caller_id]
            if not chosen:
                chosen = [tid for tid, tfile in targets if tfile in imported_files and tid != caller_id]
            if not chosen and len(targets) <= 3:
                chosen = [tid for tid, _ in targets if tid != caller_id]
            for tid in chosen[:2]:
                raw_edges.append((caller_id, tid, "CALLS"))

    existing_edge_keys: set[tuple[str, str, str]] = set()
    for e in existing_edges:
        s = getattr(e, "source", getattr(e, "source_id", ""))
        t = getattr(e, "target", getattr(e, "target_id", ""))
        r = getattr(e, "relation", getattr(e, "relation_type", ""))
        existing_edge_keys.add((s, t, r))

    added_nodes = [_make_node(node_cls, rec) for rec in new_node_records]
    added_edges = []
    for src, dst, rel in raw_edges:
        key = (src, dst, rel)
        if key not in existing_edge_keys and src != dst:
            existing_edge_keys.add(key)
            added_edges.append(_make_edge(edge_cls, src, dst, rel))

    setattr(parsed_repo, nodes_attr, existing_nodes + added_nodes)
    try:
        setattr(parsed_repo, edges_attr, existing_edges + added_edges)
    except Exception:
        object.__setattr__(parsed_repo, edges_attr, existing_edges + added_edges)

    for count_field in ("file_count", "files_parsed", "total_files"):
        if hasattr(parsed_repo, count_field) and isinstance(getattr(parsed_repo, count_field), int):
            setattr(parsed_repo, count_field, getattr(parsed_repo, count_field) + len(non_py_files))

    return parsed_repo

_JS_TS_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_RESOLVE_EXTS = ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".css", ".scss", ".json")
_INDEX_SUFFIXES = ("/index.ts", "/index.tsx", "/index.js", "/index.jsx")

_JS_IMPORT_FROM_RE = re.compile(
    r"""(?<![\w$])(?:import|export)\s+(?:type\s+)?([^;]*?)\s+from\s+['"]([^'"]+)['"]""",
    re.MULTILINE,
)
_JS_BARE_IMPORT_RE = re.compile(
    r"""(?:^|[;\r\n])\s*import\s+['"]([^'"]+)['"]""",
    re.MULTILINE,
)
_JS_DYNAMIC_OR_REQ_RE = re.compile(
    r"""(?:import|require)\s*\(\s*['"]([^'"]+)['"]\s*\)""",
)


def _to_rel_posix(raw_path: str, repo_root: Path) -> str:
    if not raw_path:
        return ""
    p_str = raw_path.replace("\\", "/").strip()
    root_str = repo_root.as_posix().rstrip("/")
    if p_str.lower().startswith(root_str.lower() + "/"):
        p_str = p_str[len(root_str) + 1 :]
    while p_str.startswith("./"):
        p_str = p_str[2:]
    return p_str.lstrip("/")


def _load_ts_aliases(repo_root: Path) -> list[tuple[str, str, str]]:
    """Return list of (scope_prefix, alias_prefix, target_prefix) from tsconfig/jsconfig files."""
    import json as _json

    aliases: list[tuple[str, str, str]] = []
    config_names = ("tsconfig.json", "tsconfig.app.json", "jsconfig.json")
    candidates: list[Path] = []
    for name in config_names:
        p = repo_root / name
        if p.is_file():
            candidates.append(p)
    for child in sorted(repo_root.iterdir()):
        if child.is_dir() and child.name not in SKIP_DIRS and not child.name.startswith("."):
            for name in config_names:
                p = child / name
                if p.is_file():
                    candidates.append(p)

    for cfg in candidates:
        try:
            raw = cfg.read_text(encoding="utf-8", errors="ignore")
            raw = re.sub(r"/\*[\s\S]*?\*/", "", raw)
            raw = re.sub(r"(?<!:)//[^\r\n]*", "", raw)
            raw = re.sub(r",\s*([}\]])", r"\1", raw)
            data = _json.loads(raw)
        except Exception:
            continue
        comp = data.get("compilerOptions") or {}
        if not isinstance(comp, dict):
            continue
        scope = _to_rel_posix(str(cfg.parent), repo_root)
        base_url = str(comp.get("baseUrl") or "").replace("\\", "/").strip("./")
        base_prefix = f"{scope}/{base_url}".strip("/") if scope else base_url

        paths = comp.get("paths") or {}
        if isinstance(paths, dict):
            for pat, targets in paths.items():
                if not isinstance(targets, list) or not targets:
                    continue
                alias_pfx = str(pat).replace("*", "")
                for t in targets:
                    t_clean = str(t).replace("*", "").replace("\\", "/").strip("./")
                    full_target = f"{base_prefix}/{t_clean}".strip("/") if base_prefix else t_clean
                    aliases.append((scope, alias_pfx, full_target))
        if base_prefix:
            aliases.append((scope, "", base_prefix))
    return aliases


def _extract_imported_names(clause: str) -> list[str]:
    names: list[str] = []
    cleaned = re.sub(r"\btype\b", "", clause or "").strip()
    if not cleaned:
        return names
    brace = re.search(r"\{([^}]*)\}", cleaned)
    if brace:
        for part in brace.group(1).split(","):
            tok = part.strip().split(" as ")[0].strip()
            if tok and re.match(r"^[A-Za-z_$][\w$]*$", tok):
                names.append(tok)
        cleaned = (cleaned[: brace.start()] + " " + cleaned[brace.end() :]).strip()
    if cleaned and not cleaned.startswith("*"):
        default_tok = cleaned.split(",")[0].strip()
        if default_tok and re.match(r"^[A-Za-z_$][\w$]*$", default_tok):
            names.append(default_tok)
    return names


def _resolve_ts_specifier(
    src_rel: str,
    specifier: str,
    file_node_by_path: dict[str, str],
    file_node_lower: dict[str, tuple[str, str]],
    ts_aliases: list[tuple[str, str, str]],
) -> tuple[str | None, str | None]:
    import posixpath

    spec = specifier.strip().split("?", 1)[0].split("#", 1)[0]
    if not spec:
        return None, None

    candidates: list[str] = []
    src_parent = src_rel.rsplit("/", 1)[0] if "/" in src_rel else ""

    if spec.startswith(("./", "../")):
        joined = posixpath.normpath(f"{src_parent}/{spec}" if src_parent else spec)
        candidates.append(joined.lstrip("/"))
    elif spec.startswith(("@/", "~/")):
        rest = spec[2:].lstrip("/")
        if "/src/" in f"/{src_rel}":
            prefix = src_rel.split("/src/", 1)[0]
            if prefix and prefix != src_rel:
                candidates.append(f"{prefix}/src/{rest}")
        candidates.append(f"src/{rest}")
        candidates.append(rest)
    elif spec.startswith("/"):
        candidates.append(spec.lstrip("/"))

    # Match tsconfig/jsconfig aliases & baseUrl
    for scope, alias_pfx, target_pfx in ts_aliases:
        if scope and not (src_rel == scope or src_rel.startswith(scope + "/")):
            continue
        if alias_pfx and spec.startswith(alias_pfx):
            rest = spec[len(alias_pfx) :].lstrip("/")
            candidates.append(f"{target_pfx}/{rest}".strip("/"))
        elif not alias_pfx and not spec.startswith((".", "/")):
            candidates.append(f"{target_pfx}/{spec}".strip("/"))

    # Bare repo-root relative fallback (e.g. "src/components/...")
    if not spec.startswith((".", "/")):
        candidates.append(spec.lstrip("/"))

    seen_base: set[str] = set()
    for base in candidates:
        base_clean = base.rstrip("/")
        if not base_clean or base_clean in seen_base:
            continue
        seen_base.add(base_clean)
        for ext in _RESOLVE_EXTS:
            probe = f"{base_clean}{ext}"
            if probe in file_node_by_path:
                return probe, file_node_by_path[probe]
            hit = file_node_lower.get(probe.lower())
            if hit:
                return hit
        for idx in _INDEX_SUFFIXES:
            probe = f"{base_clean}{idx}"
            if probe in file_node_by_path:
                return probe, file_node_by_path[probe]
            hit = file_node_lower.get(probe.lower())
            if hit:
                return hit
    return None, None


def _augment_js_ts_edges(parsed_repo: Any, repo_path: str | Path | None) -> Any:
    if parsed_repo is None or repo_path is None:
        return parsed_repo
    nodes = list(getattr(parsed_repo, "nodes", None) or [])
    if not nodes:
        return parsed_repo

    repo_root = Path(repo_path).resolve()
    file_node_by_path: dict[str, str] = {}
    symbols_by_file: dict[str, dict[str, str]] = {}

    for n in nodes:
        nid = str(getattr(n, "node_id", getattr(n, "id", "")) or "")
        fpath = _to_rel_posix(str(getattr(n, "file_path", "") or ""), repo_root)
        ntype = str(getattr(n, "node_type", "") or "").lower()
        nname = str(getattr(n, "name", "") or "")
        if not nid or not fpath:
            continue
        if ntype in ("file", "module") or fpath not in file_node_by_path:
            file_node_by_path[fpath] = nid
        if ntype not in ("file", "module") and nname:
            symbols_by_file.setdefault(fpath, {}).setdefault(nname, nid)

    file_node_lower = {k.lower(): (k, v) for k, v in file_node_by_path.items()}
    ts_aliases = _load_ts_aliases(repo_root)

    existing_edges = list(getattr(parsed_repo, "edges", None) or [])
    seen: set[tuple[str, str, str]] = set()
    for e in existing_edges:
        if isinstance(e, tuple) and len(e) >= 2:
            seen.add((str(e[0]), str(e[1]), str(e[2] if len(e) >= 3 else "CALLS").upper()))
        elif isinstance(e, dict):
            seen.add((
                str(e.get("source") or e.get("src") or ""),
                str(e.get("target") or e.get("dst") or ""),
                str(e.get("relation") or e.get("edge_type") or "CALLS").upper(),
            ))
        else:
            seen.add((
                str(getattr(e, "source", "") or getattr(e, "src", "")),
                str(getattr(e, "target", "") or getattr(e, "dst", "")),
                str(getattr(e, "relation", "") or getattr(e, "edge_type", "") or "CALLS").upper(),
            ))

    def _add_edge(src_id: str, dst_id: str, rel: str) -> None:
        key = (src_id, dst_id, rel)
        if not src_id or not dst_id or src_id == dst_id or key in seen:
            return
        seen.add(key)
        existing_edges.append(_PolyglotEdge(source=src_id, target=dst_id, relation=rel))

    for rel_path, src_file_id in list(file_node_by_path.items()):
        if not rel_path.lower().endswith(_JS_TS_EXTS):
            continue
        full_path = repo_root / rel_path
        if not full_path.is_file():
            continue
        try:
            text = full_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        for m in _JS_IMPORT_FROM_RE.finditer(text):
            clause, spec = m.group(1), m.group(2)
            if "\nimport " in clause or "\nexport " in clause:
                clause = clause.rsplit("\n", 1)[-1]
            dst_path, dst_file_id = _resolve_ts_specifier(
                rel_path, spec, file_node_by_path, file_node_lower, ts_aliases
            )
            if not dst_file_id or not dst_path:
                continue
            _add_edge(src_file_id, dst_file_id, "IMPORTS")
            target_syms = symbols_by_file.get(dst_path, {})
            for sym_name in _extract_imported_names(clause):
                sym_id = target_syms.get(sym_name)
                if sym_id:
                    _add_edge(src_file_id, sym_id, "CALLS")

        for rx in (_JS_BARE_IMPORT_RE, _JS_DYNAMIC_OR_REQ_RE):
            for m in rx.finditer(text):
                _, dst_file_id = _resolve_ts_specifier(
                    rel_path, m.group(1), file_node_by_path, file_node_lower, ts_aliases
                )
                if dst_file_id:
                    _add_edge(src_file_id, dst_file_id, "IMPORTS")

    try:
        setattr(parsed_repo, "edges", existing_edges)
    except Exception:
        object.__setattr__(parsed_repo, "edges", existing_edges)
    return parsed_repo


_base_parse_repository_universal = parse_repository_universal


def parse_repository_universal(
    repo_path: str | Path,
    py_parser_fn: Any,
    ast_module: Any,
    *args: Any,
    **kwargs: Any,
) -> Any:
    parsed = _base_parse_repository_universal(
        repo_path, py_parser_fn, ast_module, *args, **kwargs
    )
    return _augment_js_ts_edges(parsed, repo_path)
