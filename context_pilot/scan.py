#!/usr/bin/env python3
"""ContextPilot Scanner — generates a structured project briefing for spawned agents.

Usage:
    python scan.py /path/to/project [--out context-brief.md] [--depth normal|deep]

The briefing is a self-contained Markdown document that gives any agent instant
orientation to the codebase — replacing 30-50 discovery tool calls with one read.

Output sections:
    Overview          — language, size, entry points, package manager
    Module Map        — every source file: path, lines, responsibility (from docstrings)
    Dependency Graph  — which modules import which (internal edges only)  
    Data Flows        — traced entry point → dependency chains
    Conventions       — coordinate systems, naming patterns, config vars
    Test Map          — test files and what they cover
    Key Decisions     — architectural choices extracted from comments/docstrings

The scanner is heuristic-driven, not model-dependent: it parses Python imports,
counts lines, extracts module-level docstrings, and traces call chains. No LLM needed.
"""

import argparse
import ast
import os
import re
import sys
from collections import defaultdict
from pathlib import Path


# --- language detection & file discovery -----------------------------------------

LANGUAGE_MARKERS = {
    "python": ("pyproject.toml", "setup.py", "requirements.txt", "Pipfile"),
    "javascript": ("package.json",),
    "typescript": ("tsconfig.json",),
    "go": ("go.mod",),
    "rust": ("Cargo.toml",),
}

SOURCE_EXTS = {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs"}
TEST_PATTERNS = {"test_", "_test.", "tests/", "__tests__", ".spec.", ".test."}
VENDOR_PATTERNS = {"node_modules/", "vendor/", "__pycache__/", ".git/", ".egg-info/"}


def detect_language(root):
    for lang, markers in LANGUAGE_MARKERS.items():
        if any((root / m).exists() for m in markers):
            return lang
    # Fallback: count source files by extension
    counts = defaultdict(int)
    for f in root.rglob("*"):
        if f.is_file() and f.suffix in SOURCE_EXTS:
            counts[f.suffix] += 1
    if not counts:
        return "unknown"
    ext = max(counts, key=counts.get)
    return {".py": "python", ".js": "javascript", ".ts": "typescript"}.get(ext, "unknown")


def discover_files(root, language):
    """Return (source_files, test_files) as sorted lists of Path."""
    exts = {".py"} if language == "python" else SOURCE_EXTS
    sources, tests = [], []
    for f in root.rglob("*"):
        if not f.is_file() or f.suffix not in exts:
            continue
        rel = str(f.relative_to(root))
        if any(v in rel for v in VENDOR_PATTERNS):
            continue
        # Skip generated/binary files
        if f.suffix in {".pyc", ".pyo"}:
            continue
        if any(p in rel for p in TEST_PATTERNS):
            tests.append(f)
        else:
            sources.append(f)
    return sorted(sources, key=lambda p: str(p.relative_to(root))), \
           sorted(tests, key=lambda p: str(p.relative_to(root)))


# --- Python AST analysis ----------------------------------------------------------

def extract_docstring_summary(tree):
    """Extract the module-level docstring, truncated to first paragraph + key signatures."""
    ds = ast.get_docstring(tree) or ""
    lines = [l.strip() for l in ds.split("\n") if l.strip()]
    # First paragraph (summary) + any function signatures mentioned
    summary = []
    for line in lines:
        if not line and summary:
            break
        summary.append(line)
    return "\n".join(summary[:5])  # first 5 non-empty lines


def extract_imports(tree):
    """Return set of top-level module names imported."""
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                # Relative imports (level > 0) are internal
                top = node.module.split(".")[0]
                imports.add(f".{top}" if node.level else top)
    return imports


def extract_functions(tree):
    """Return list of (name, line_number) for top-level functions/classes."""
    items = []
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            items.append((node.name, node.lineno))
    return items


def extract_config_vars(tree):
    """Heuristic: look for os.environ.get(), argparse, config patterns."""
    vars_found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            # os.environ.get("KEY") or os.getenv("KEY")
            if isinstance(func, ast.Attribute) and func.attr in ("get",):
                if isinstance(func.value, ast.Name) and func.value.id == "environ":
                    if node.args and isinstance(node.args[0], ast.Constant):
                        vars_found.add(node.args[0].value)
                    elif node.keywords and node.keywords[0].arg is None:
                        pass  # positional
            # os.environ["KEY"]
            if isinstance(func, ast.Subscript):
                pass
    # Scan for environ references via source text
    return vars_found


def scan_config_vars_source(source_text):
    """Extract config/env var references from raw source text — focused on real env vars."""
    # os.environ.get("KEY"), os.getenv("KEY"), os.environ["KEY"]
    env_vars = set()
    for m in re.finditer(r'os\.environ(?:\[["\'](\w+)["\']\]|\.get\(["\']([A-Z_]\w*)["\'])', source_text):
        env_vars.add(m.group(1) or m.group(2) or "")
    for m in re.finditer(r'os\.getenv\(["\']([A-Z_]\w*)["\']', source_text):
        env_vars.add(m.group(1))
    for m in re.finditer(r'(?:SPLATTER|MAP_ANYTHING|MUGE)\w*', source_text):
        env_vars.add(m.group(0).upper())
    
    return {v for v in env_vars if len(v) > 1}


# --- language-agnostic analysis ---------------------------------------------------

def count_lines(path):
    try:
        with open(path) as f:
            return sum(1 for _ in f)
    except Exception:
        return 0


def extract_first_paragraph(text, max_lines=5):
    """Extract the first meaningful paragraph from a file (docstring or comment block)."""
    lines = []
    in_docstring = False
    for line in text.split("\n"):
        stripped = line.strip()
        # Python docstring
        if not in_docstring:
            if stripped.startswith('"""') or stripped.startswith("'''"):
                quote = stripped[:3]
                content = stripped[3:].strip()
                if stripped.endswith(quote) and len(stripped) > 6:
                    return stripped[3:-3].strip()  # single-line docstring
                in_docstring = True
                if content:
                    lines.append(content)
                continue
            # Skip leading comments/imports for non-Python
            if stripped.startswith("#") or stripped.startswith("import ") or stripped.startswith("from "):
                continue
            # First real content line (TypeScript/Go/JSDoc)
            if stripped.startswith("/**") or stripped.startswith("*"):
                lines.append(stripped.lstrip("* /"))
                continue
            if stripped and not stripped.startswith("//"):
                break  # hit code, stop scanning header
        else:
            if stripped.endswith('"""') or stripped.endswith("'''"):
                content = stripped[:-3].strip()
                if content:
                    lines.append(content)
                break
            if stripped:
                lines.append(stripped)
        if len(lines) >= max_lines:
            break
    return " ".join(lines).strip() if lines else ""


# --- dependency graph -------------------------------------------------------------

def build_dependency_graph(source_files, root, language):
    """Build internal import graph: {module_name: [imported_module_names]}.
    
    Focuses on the main package's internal dependencies, excluding CLI wrappers
    that import everything (they add noise to the graph).
    """
    if language != "python":
        return {}  # Python-only for now; extendable

    # Map file paths to module names
    mod_names = {}
    package_modules = set()  # modules inside the main package
    top_level_modules = set()  # top-level files (CLI wrappers, etc.)
    
    for f in source_files:
        rel = f.relative_to(root)
        parts = list(rel.parts[:-1])  # directory components
        mod_name = ".".join(parts + [rel.stem]) if rel.stem != "__init__" else ".".join(parts)
        mod_names[str(f.relative_to(root))] = mod_name
        
        if parts:  # inside a subdirectory (package)
            package_modules.add(mod_name)
        else:
            top_level_modules.add(mod_name)

    graph = defaultdict(set)
    cli_wrappers = set()  # modules that import from many others (likely CLI entry points)
    
    for f in source_files:
        try:
            with open(f) as src:
                tree = ast.parse(src.read(), filename=str(f))
        except (SyntaxError, ValueError):
            continue

        mod = mod_names.get(str(f.relative_to(root)))
        if not mod:
            continue

        internal_imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:  # relative import = internal
                target = ".".join(node.module.split(".")[:1]) if node.module else mod.rsplit(".", 1)[0]
                internal_imports.add(target)
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                for other_mod in mod_names.values():
                    if other_mod != mod and (other_mod == top or other_mod.startswith(top + ".")):
                        internal_imports.add(other_mod)
        
        # Mark CLI wrappers (import from >50% of package modules) as such
        if len(internal_imports) > max(len(package_modules) * 0.5, 3):
            cli_wrappers.add(mod)
        
        graph[mod] = internal_imports

    # Filter: exclude CLI wrappers from the graph (they're leaves that connect to everything)
    clean_graph = {}
    
    # Build a short-name -> full module name resolver
    short_to_full = {}
    for pm in package_modules:
        parts = pm.split(".")
        short_to_full[parts[-1]] = pm  # "multiview" -> "splatter.multiview"
    
    for mod, deps in graph.items():
        if mod not in cli_wrappers:
            pkg_deps = []
            for d in deps:
                if d in package_modules:
                    pkg_deps.append(d)
                elif d in short_to_full:
                    pkg_deps.append(short_to_full[d])
            clean_graph[mod] = sorted(set(pkg_deps))
    
    return clean_graph, cli_wrappers


# --- briefing generation ----------------------------------------------------------

def generate_briefing(root, sources, tests, language, depth="normal"):
    """Generate the full context-brief.md content."""
    root = Path(root)
    lines = []

    def w(text=""):
        lines.append(text)

    # ---- header ----
    w("# Project Context Briefing")
    w(f"Auto-generated by [ContextPilot](https://github.com/context-pilot/context-pilot)")
    w()

    # ---- overview ----
    total_lines = sum(count_lines(f) for f in sources)
    test_lines = sum(count_lines(f) for f in tests) if tests else 0
    w("## Overview")
    w(f"- **Language**: {language}")
    w(f"- **Source files**: {len(sources)} ({total_lines:,} lines)")
    w(f"- **Test files**: {len(tests)} ({test_lines:,} lines)")
    w(f"- **Test ratio**: {test_lines/max(total_lines,1)*100:.0f}%")

    # Package manager / manifest
    manifests = [m for m in ["pyproject.toml", "setup.py", "requirements.txt",
                              "package.json", "go.mod", "Cargo.toml"] if (root / m).exists()]
    if manifests:
        w(f"- **Manifest**: {', '.join(manifests)}")

    # Entry points
    entry_points = []
    for f in sources:
        rel = str(f.relative_to(root))
        text = f.read_text(errors="ignore")
        if any(kw in text for kw in ["if __name__", "def main(", ".command(", "app.listen",
                                       "http.ServeHTTP", "func main()"]):
            entry_points.append(rel)
    if entry_points:
        w(f"- **Entry points**: {', '.join(entry_points[:10])}")

    # Top-level files (not in subdirectories)
    top_files = [str(f.relative_to(root)) for f in sources if f.parent == root]
    if top_files:
        w(f"- **Top-level files**: {', '.join(top_files[:10])}")
    w()

    # ---- module map ----
    w("## Module Map")
    w("| Path | Lines | Responsibility |")
    w("|------|-------|---------------|")

    for f in sources:
        rel = str(f.relative_to(root))
        lc = count_lines(f)
        try:
            text = f.read_text(errors="ignore")
            if language == "python":
                try:
                    tree = ast.parse(text, filename=str(f))
                    summary = extract_docstring_summary(tree)
                except SyntaxError:
                    summary = extract_first_paragraph(text)
            else:
                summary = extract_first_paragraph(text)
        except Exception:
            summary = ""
        # Truncate long summaries
        if len(summary) > 120:
            summary = summary[:117] + "..."
        w(f"| {rel} | {lc:>5} | {summary} |")
    w()

    # ---- dependency graph (Python) ----
    if language == "python":
        result = build_dependency_graph(sources, root, language)
        if isinstance(result, tuple):
            graph, cli_wrappers = result
        else:
            graph = result
            cli_wrappers = set()
        
        if graph:
            w("## Dependency Graph")
            
            # Show all package modules with their edges
            active_mods = set(graph.keys())
            for deps in graph.values():
                active_mods.update(deps)
            
            dep_count = defaultdict(int)
            for deps in graph.values():
                for d in deps:
                    dep_count[d] += 1
            
            w("```mermaid")
            w("graph TD")
            for mod in sorted(active_mods, key=lambda m: -dep_count.get(m, 0)):
                safe = mod.replace(".", "_").replace("-", "_")
                deps_in_active = [d for d in graph.get(mod, []) if d in active_mods]
                if deps_in_active:
                    for dep in deps_in_active:
                        safe_dep = dep.replace(".", "_").replace("-", "_")
                        w(f"    {safe} --> {safe_dep}")
                else:
                    w(f"    {safe}[{mod}]")
            w("```")
            if cli_wrappers:
                w(f"\n> **Note**: `{', '.join(sorted(cli_wrappers))}` are CLI wrappers that import from all modules")
            w()

        # Config / environment variables
        config_vars = set()
        for f in sources:
            try:
                text = f.read_text(errors="ignore")
                config_vars.update(scan_config_vars_source(text))
            except Exception:
                pass
        if config_vars:
            w("## Configuration & Environment")
            for var in sorted(config_vars):
                w(f"- `{var}`")
            w()

    # ---- data flows ----
    if language == "python":
        w("## Data Flows")
        # Rebuild module name map for data flow tracing
        mod_names = {}
        for f in sources:
            rel = f.relative_to(root)
            parts = list(rel.parts[:-1])
            mod_name = ".".join(parts + [rel.stem]) if rel.stem != "__init__" else ".".join(parts)
            mod_names[str(f.relative_to(root))] = mod_name

        all_internal = set(mod_names.values())
        
        # Trace entry points through their internal module calls only
        for f in sources:
            rel = str(f.relative_to(root))
            text = f.read_text(errors="ignore")
            if "if __name__" not in text and "def main(" not in text:
                continue
            try:
                tree = ast.parse(text, filename=str(f))
                funcs = extract_functions(tree)
            except SyntaxError:
                continue

            internal_calls = []
            try:
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                        if hasattr(node.func.value, 'id'):
                            caller = node.func.value.id
                            if any(caller == m or caller in m for m in all_internal):
                                internal_calls.append(f"`{caller}.{node.func.attr}()`")
            except Exception:
                pass

            if not internal_calls and funcs:
                continue

            w(f"### {rel}")
            for func_name, lineno in funcs:
                if func_name in ("main", "entrypoint") or f"def {func_name}(" in text:
                    w(f"- **`{func_name}()`** (line {lineno})")
            seen = set()
            for c in internal_calls:
                if c not in seen:
                    seen.add(c)
                    w(f"  - → {c}")
            w()

    # ---- test map ----
    if tests:
        w("## Test Coverage")
        w("| Test File | Lines | Covers |")
        w("|-----------|-------|--------|")
        for f in tests:
            rel = str(f.relative_to(root))
            lc = count_lines(f)
            # Infer what it covers from filename and imports
            try:
                text = f.read_text(errors="ignore")
                if language == "python":
                    try:
                        tree = ast.parse(text)
                        imports = extract_imports(tree)
                        # Filter to internal imports (the modules being tested)
                        internal = [i for i in imports if not i.startswith(".") and
                                    i not in ("pytest", "unittest", "parametrize", "numpy",
                                              "torch", "cv2", "PIL", "json", "pathlib",
                                              "subprocess", "os", "sys", "io")]
                        covers = ", ".join(internal) if internal else f"module `{rel.stem.replace('test_', '')}`"
                    except SyntaxError:
                        covers = f"module `{rel.stem.replace('test_', '')}`"
                else:
                    base = rel.rsplit(".", 1)[0]  # remove .test/.spec suffix
                    covers = f"module `{base}`"
            except Exception:
                covers = "unknown"
            w(f"| {rel} | {lc:>5} | {covers} |")
        w()

    # ---- key observations ----
    w("## Key Observations")
    
    # Framework detection
    frameworks = []
    all_text = ""
    for f in sources[:20]:  # sample
        try:
            all_text += f.read_text(errors="ignore")
        except Exception:
            pass
    
    fw_map = {
        "Flask": ["flask", "from flask"], "FastAPI": ["fastapi", "from fastapi"],
        "Django": ["django", "from django"], "React": ["react", "from react"],
        "Next.js": ["next/", "from next"], "Modal": ["modal.App", "import modal"],
        "PyTorch": ["torch.", "from torch"], "TensorFlow": ["tensorflow", "tf."],
        "gsplat": ["from gsplat", "import gsplat"], "OpenCV": ["cv2.", "import cv2"],
        "MapAnything": ["map-anything", "MapAnything"], "MoGe": ["moge", "MoGe"],
    }
    for name, markers in fw_map.items():
        if any(m in all_text for m in markers):
            frameworks.append(name)
    
    if frameworks:
        w(f"- **Frameworks/Libraries**: {', '.join(frameworks)}")
    
    # GPU/ML indicators
    if any(kw in all_text for kw in [".cuda()", ".to(device)", "torch.no_grad", "@torch.no_grad"]):
        w("- **GPU compute**: PyTorch CUDA operations present — requires GPU for inference")
    
    if any(kw in all_text for kw in ["moderngl", "OpenGL", "glsl"]):
        w("- **GPU rendering**: OpenGL/Metal path available for non-CUDA platforms")

    # File I patterns
    if "subprocess" in all_text and ("ffmpeg" in all_text or "ffprobe" in all_text):
        w("- **Media processing**: ffmpeg/ffprobe used for video encoding/decoding")

    # Note about the briefing
    w()
    w("> **For agents**: Use this briefing to orient yourself. Read specific source files")
    w("> only when you need implementation details for your task. The module map above")
    w("> tells you where to look; the data flows tell you how pieces connect.")

    return "\n".join(lines)


# --- CLI --------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Generate a structured project briefing for spawned AI agents.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("project", help="Path to the project root directory")
    ap.add_argument("--out", default="context-brief.md", help="Output file path (default: context-brief.md)")
    ap.add_argument("--depth", choices=["normal", "deep"], default="normal",
                    help="Analysis depth (deep adds call chain tracing)")
    a = ap.parse_args(argv if argv is not None else None)

    root = Path(a.project).resolve()
    if not root.is_dir():
        print(f"Error: {root} is not a directory", file=sys.stderr)
        sys.exit(1)

    language = detect_language(root)
    sources, tests = discover_files(root, language)

    if not sources:
        print(f"Warning: no source files found in {root}", file=sys.stderr)
        sys.exit(1)

    briefing = generate_briefing(root, sources, tests, language, a.depth)
    
    out_path = Path(a.out) if not os.path.isabs(a.out) else Path(a.out)
    out_path.write_text(briefing)

    total_lines = sum(count_lines(f) for f in sources)
    print(f"Scanned {len(sources)} source files ({total_lines:,} lines) + {len(tests)} tests")
    print(f"Language: {language}")
    print(f"Briefing written to {out_path} ({len(briefing):,} chars)")


if __name__ == "__main__":
    main()
