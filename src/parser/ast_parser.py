from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from config import IGNORED_DIRS

NodeType = Literal["file", "class", "function", "method"]


class CodeNode(BaseModel):
    """Structured representation of a Python file, class, function, or method."""

    node_id: str                # e.g., "services/billing.py::Invoice.calculate_total"
    name: str                   # Short identifier, e.g., "calculate_total"
    node_type: NodeType
    file_path: str              # Relative POSIX path, e.g., "services/billing.py"
    start_line: int
    end_line: int
    signature: str = ""
    docstring: str = ""
    source_code: str = ""
    parent_id: str | None = None
    imports: list[str] = Field(default_factory=list)
    calls: list[str] = Field(default_factory=list)
    bases: list[str] = Field(default_factory=list)  # Parent classes for ClassDef


class ParsedRepository(BaseModel):
    """Complete output of parsing a local Python repository."""

    repo_path: str
    nodes: list[CodeNode] = Field(default_factory=list)
    skipped_files: list[str] = Field(default_factory=list)


def _extract_call_name(func_node: ast.expr) -> str | None:
    """Convert an AST call target into a clean dotted name (e.g., 'self.validate')."""
    if isinstance(func_node, ast.Name):
        return func_node.id
    if isinstance(func_node, ast.Attribute):
        prefix = _extract_call_name(func_node.value)
        return f"{prefix}.{func_node.attr}" if prefix else func_node.attr
    return None


def _get_source_segment(lines: list[str], node: ast.AST) -> tuple[int, int, str]:
    """Slice exact source lines for a node, including any decorators above it."""
    start = getattr(node, "lineno", 1)
    decorators = getattr(node, "decorator_list", [])
    if decorators:
        start = min(start, *(d.lineno for d in decorators if hasattr(d, "lineno")))
    end = getattr(node, "end_lineno", start) or start
    snippet = "\n".join(lines[start - 1 : end])
    return start, end, snippet


def _build_function_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Reconstruct a readable function signature with type hints and defaults."""
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args_str = ast.unparse(node.args)
    returns = f" -> {ast.unparse(node.returns)}" if node.returns else ""
    return f"{prefix} {node.name}({args_str}){returns}:"


class _FileASTVisitor(ast.NodeVisitor):
    """Walks a single Python file's AST and collects nodes, imports, and calls."""

    def __init__(self, rel_path: str, source: str) -> None:
        self.rel_path = rel_path
        self.lines = source.splitlines()
        self.nodes: list[CodeNode] = []
        self.file_imports: list[str] = []

        # Create the root file-level node
        self.file_node = CodeNode(
            node_id=rel_path,
            name=Path(rel_path).name,
            node_type="file",
            file_path=rel_path,
            start_line=1,
            end_line=max(len(self.lines), 1),
            signature=f"# File: {rel_path}",
            source_code=source[:1500],  # Cap raw file preview for embedding efficiency
        )
        self.nodes.append(self.file_node)

        # Stack tracks the currently active lexical scope (file -> class -> method)
        self._scope_stack: list[CodeNode] = [self.file_node]
        self._class_stack: list[str] = []

    @property
    def _current_scope(self) -> CodeNode:
        return self._scope_stack[-1]

    def visit_Module(self, node: ast.Module) -> None:
        self.file_node.docstring = ast.get_docstring(node) or ""
        self.generic_visit(node)
        self.file_node.imports = sorted(set(self.file_imports))
        self.file_node.calls = sorted(set(self.file_node.calls))

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.file_imports.append(alias.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        dots = "." * node.level
        prefix = f"{dots}{module}" if module else dots
        for alias in node.names:
            if alias.name == "*":
                self.file_imports.append(prefix)
            else:
                target = f"{prefix}.{alias.name}" if module else f"{prefix}{alias.name}"
                self.file_imports.append(target)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        start, end, snippet = _get_source_segment(self.lines, node)
        bases = [ast.unparse(b) for b in node.bases]
        bases_str = f"({', '.join(bases)})" if bases else ""
        qualified_name = ".".join([*self._class_stack, node.name])

        class_node = CodeNode(
            node_id=f"{self.rel_path}::{qualified_name}",
            name=node.name,
            node_type="class",
            file_path=self.rel_path,
            start_line=start,
            end_line=end,
            signature=f"class {node.name}{bases_str}:",
            docstring=ast.get_docstring(node) or "",
            source_code=snippet,
            parent_id=self._current_scope.node_id,
            bases=bases,
        )
        self.nodes.append(class_node)

        self._scope_stack.append(class_node)
        self._class_stack.append(node.name)
        self.generic_visit(node)
        self._class_stack.pop()
        self._scope_stack.pop()

        class_node.calls = sorted(set(class_node.calls))

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        start, end, snippet = _get_source_segment(self.lines, node)
        is_method = self._current_scope.node_type == "class"
        prefix_parts = [*self._class_stack, node.name]
        qualified_name = ".".join(prefix_parts)

        # Handle nested functions inside functions cleanly
        if self._current_scope.node_type in ("function", "method"):
            node_id = f"{self._current_scope.node_id}.{node.name}"
        else:
            node_id = f"{self.rel_path}::{qualified_name}"

        func_node = CodeNode(
            node_id=node_id,
            name=node.name,
            node_type="method" if is_method else "function",
            file_path=self.rel_path,
            start_line=start,
            end_line=end,
            signature=_build_function_signature(node),
            docstring=ast.get_docstring(node) or "",
            source_code=snippet,
            parent_id=self._current_scope.node_id,
        )
        self.nodes.append(func_node)

        self._scope_stack.append(func_node)
        self.generic_visit(node)
        self._scope_stack.pop()

        func_node.calls = sorted(set(func_node.calls))

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_Call(self, node: ast.Call) -> None:
        call_name = _extract_call_name(node.func)
        if call_name:
            self._current_scope.calls.append(call_name)
        # Continue visiting arguments (e.g., foo(bar()) records both foo and bar)
        self.generic_visit(node)


def parse_file(file_path: Path, repo_root: Path) -> list[CodeNode]:
    """Parse a single Python file into CodeNodes."""
    source = file_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(file_path))
    rel_path = file_path.relative_to(repo_root).as_posix()
    visitor = _FileASTVisitor(rel_path=rel_path, source=source)
    visitor.visit(tree)
    return visitor.nodes


def parse_repository(repo_path: str | Path) -> ParsedRepository:
    """Recursively parse all Python files in a local repository."""
    root = Path(repo_path).resolve()
    if not root.exists() or not root.is_dir():
        raise ValueError(f"Repository path does not exist or is not a directory: {root}")

    all_nodes: list[CodeNode] = []
    skipped: list[str] = []

    for py_file in sorted(root.rglob("*.py")):
        # Skip virtual environments, git internals, and build directories
        if any(part in IGNORED_DIRS for part in py_file.relative_to(root).parts):
            continue
        try:
            all_nodes.extend(parse_file(py_file, root))
        except (SyntaxError, UnicodeDecodeError) as exc:
            rel = py_file.relative_to(root).as_posix()
            skipped.append(f"{rel} ({type(exc).__name__}: {exc})")

    return ParsedRepository(
        repo_path=str(root),
        nodes=all_nodes,
        skipped_files=skipped,
    )


if __name__ == "__main__":
    # Quick CLI smoke test: run against this project itself or any local repo path
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
    result = parse_repository(target)

    print(f"\nParsed repository: {result.repo_path}")
    print(f"Total nodes extracted: {len(result.nodes)}")
    if result.skipped_files:
        print(f"Skipped files: {len(result.skipped_files)}")

    print("\n--- Extracted Nodes Preview ---")
    for n in result.nodes:
        calls_preview = ", ".join(n.calls[:5]) + ("..." if len(n.calls) > 5 else "")
        print(f"[{n.node_type:8s}] {n.node_id} (L{n.start_line}-L{n.end_line})")
        if n.imports:
            print(f"           IMPORTS: {', '.join(n.imports[:5])}")
        if calls_preview:
            print(f"           CALLS:   {calls_preview}")
_original_parse_repository = parse_repository


def parse_repository(repo_path, *args, **kwargs):
    import sys as _sys
    from src.parser.polyglot_parser import parse_repository_universal
    return parse_repository_universal(
        repo_path,
        _original_parse_repository,
        _sys.modules[__name__],
        *args,
        **kwargs,
    )