#!/usr/bin/env python3
"""Static MISP API contract extractor, manifest generator, drift validator, and differ.

Uses only the Python 3 standard library so it runs in CI, CakePHP shells,
and developer hosts without external dependencies such as PyYAML.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[2]
HTTP_VERBS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}
IGNORED_LIFECYCLE_METHODS = {
    "beforeFilter", "afterFilter", "beforeRender", "getEventManager",
    "implementedEvents", "__construct", "blackhole",
}
COMPONENT_METHOD_RULES: Dict[Tuple[str, str], Tuple[Set[str], Set[str]]] = {
    ("AdminCrud", "adminDelete"): ({"POST"}, {"POST"}),
    ("AdminCrud", "adminAdd"): (set(), {"POST"}),
    ("AdminCrud", "adminEdit"): (set(), {"POST", "PUT"}),
    ("AdminCrud", "adminIndex"): (set(), {"GET"}),
    ("BlockList", "delete"): ({"POST"}, {"POST"}),
    ("BlockList", "deleteSelection"): (set(), {"POST", "PUT", "DELETE"}),
    ("BlockList", "add"): (set(), {"POST"}),
    ("BlockList", "edit"): (set(), {"POST"}),
    ("BlockList", "index"): (set(), {"GET"}),
    ("CRUD", "add"): (set(), {"POST", "PUT"}),
    ("CRUD", "edit"): (set(), {"POST", "PUT"}),
    ("CRUD", "delete"): (set(), {"POST", "DELETE"}),
    ("CRUD", "deleteSelection"): (set(), {"POST", "PUT", "DELETE"}),
    ("CRUD", "index"): (set(), {"GET", "POST"}),
    ("CRUD", "view"): (set(), {"GET"}),
}

_PHP_STRIP_RE = re.compile(r"'(?:[^'\\]+|\\.)*'|\"(?:[^\"\\]+|\\.)*\"|/\*.*?\*/|//[^\n]*|#[^\n]*", re.DOTALL)
_PHP_ARRAY_TOK_RE = re.compile(r"array\s*\(|=>|[()\[\],]|'(?:[^'\\]+|\\.)*'|\"(?:[^\"\\]+|\\.)*\"|[^\s,\)\]\(=>]+")
_METHOD_HDR_RE = re.compile(r"\b(public|protected|private)\s+(?:static\s+)?function\s+([A-Za-z0-9_]+)\s*\(")
_IF_RE = re.compile(r"if\s*\(")
_ELSEIF_RE = re.compile(r"(?:elseif|else\s+if)\s*\(")
_ELSE_RE = re.compile(r"else\b")
_ELSE_HTTP_HINT_RE = re.compile(r"\b(method|post|put|delete|get|http|verb|rest)\b", re.IGNORECASE)
_MNA_THROW_RE = re.compile(r"^throw\s+new\s+MethodNotAllowedException\s*\(([^;]*)\)\s*;\s*$", re.DOTALL)
_IS_REST_RE = re.compile(r"\$this->(?:_isRest|IndexFilter->isRest)\s*\(")
_DESCRIBE_RE = re.compile(r"\$this->RestResponse->describe\s*\(")


_YAML_DQ = r'"(?:[^"\\]|\\.)*"'
_YAML_SQ = r"'(?:[^']|'')*'"
_YAML_KEY_RE = re.compile(rf"""({_YAML_DQ}|{_YAML_SQ}|[^\s"'\[\]{{}}&*!|>@`%?,:#-].*?):(?:\s+(.*))?$""")
_YAML_QUOTED_RE = re.compile(rf"({_YAML_DQ}|{_YAML_SQ})(?:\s+#.*)?")
_YAML_BLOCK_RE = re.compile(r"[|>][0-9+-]*(?:\s+#.*)?")
_YAML_FLOW_ITEM = rf"""(?:{_YAML_DQ}|{_YAML_SQ}|[^\s"'\[\]{{}}&*!|>@`%?,#:-][^\[\]{{}},#:]*)"""
_YAML_FLOW_RE = re.compile(rf"\[\s*(?:{_YAML_FLOW_ITEM}\s*(?:,\s*{_YAML_FLOW_ITEM}\s*)*)?\](?:\s+#.*)?")


def camel_to_snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def controller_aliases(controller_name: str) -> Tuple[str, List[str]]:
    base = controller_name[:-10] if controller_name.endswith("Controller") else controller_name
    snake = camel_to_snake(base)
    camel = base[0].lower() + base[1:] if base else ""
    return snake, ([snake, camel] if camel and camel != snake else [snake])


# ---------------------------------------------------------------------------
# Repository File Loaders
# ---------------------------------------------------------------------------


class SourceLoader:
    def list_files(self, prefix: str) -> List[str]:
        raise NotImplementedError

    def read_text(self, rel_path: str) -> str:
        raise NotImplementedError

    def exists(self, rel_path: str) -> bool:
        raise NotImplementedError


class WorktreeLoader(SourceLoader):
    def __init__(self, repo_root: Path):
        self.repo_root = Path(repo_root).resolve()

    def list_files(self, prefix: str) -> List[str]:
        target = self.repo_root / prefix
        if not target.exists():
            return []
        return sorted(
            (Path(root) / f).relative_to(self.repo_root).as_posix()
            for root, _, files in os.walk(target)
            for f in files
        )

    def read_text(self, rel_path: str) -> str:
        return (self.repo_root / rel_path).read_text(encoding="utf-8", errors="replace")

    def exists(self, rel_path: str) -> bool:
        return (self.repo_root / rel_path).exists()


class GitRevisionLoader(SourceLoader):
    """Read repository files at a Git revision in batch without checking it out."""

    def __init__(self, repo_root: Path, rev: str):
        self.repo_root = Path(repo_root).resolve()
        self.rev = rev
        verify = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
            cwd=str(self.repo_root), capture_output=True, text=True,
        )
        if verify.returncode != 0:
            raise RuntimeError(
                f"Git revision '{rev}' could not be resolved in {self.repo_root}. "
                "If running in a shallow clone, fetch the commit first."
            )
        self.commit_sha = verify.stdout.strip()
        tree = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", self.commit_sha],
            cwd=str(self.repo_root), capture_output=True, text=True, check=True,
        )
        self._all_files: Set[str] = {l.strip() for l in tree.stdout.splitlines() if l.strip()}
        self._cache: Dict[str, str] = {}

    def _preload(self, paths: Sequence[str]) -> None:
        missing = [p for p in paths if p in self._all_files and p not in self._cache]
        if not missing:
            return
        query = "".join(f"{self.commit_sha}:{p}\n" for p in missing).encode("utf-8")
        raw = subprocess.run(
            ["git", "cat-file", "--batch"],
            cwd=str(self.repo_root), input=query, capture_output=True, check=True,
        ).stdout
        pos = 0
        for p in missing:
            nl = raw.find(b"\n", pos)
            if nl == -1:
                break
            parts = raw[pos:nl].decode("utf-8", errors="replace").split()
            pos = nl + 1
            if len(parts) >= 3 and parts[1] == "blob":
                size = int(parts[2])
                self._cache[p] = raw[pos : pos + size].decode("utf-8", errors="replace")
                pos += size + 1

    def list_files(self, prefix: str) -> List[str]:
        norm = prefix.rstrip("/") + "/"
        return sorted(p for p in self._all_files if p.startswith(norm))

    def read_text(self, rel_path: str) -> str:
        if rel_path not in self._all_files:
            raise FileNotFoundError(f"{rel_path} not found at {self.rev}")
        if rel_path not in self._cache:
            self._preload(self.list_files("app/Controller") if rel_path.startswith("app/Controller/") else [rel_path])
        return self._cache[rel_path]

    def exists(self, rel_path: str) -> bool:
        return rel_path in self._all_files


# ---------------------------------------------------------------------------
# PHP Lexing, Method Extraction & Token-Stream Array Parsing
# ---------------------------------------------------------------------------


def strip_php_comments(src: str) -> str:
    """Strip /* ... */, // ..., and # ... comments while preserving string literals."""
    def _repl(m: re.Match[str]) -> str:
        txt = m.group(0)
        if txt[0] in ("'", '"'):
            return txt
        return "\n" * txt.count("\n") if txt.startswith("/*") else ""
    return _PHP_STRIP_RE.sub(_repl, src)


def _scan_quoted(src: str, i: int) -> int:
    q, n = src[i], len(src)
    i += 1
    while i < n:
        if src[i] == "\\":
            i += 2
        elif src[i] == q:
            return i + 1
        else:
            i += 1
    return n


def _find_matching_delim(src: str, start_idx: int, open_ch: str, close_ch: str) -> int:
    depth, i, n = 0, start_idx, len(src)
    while i < n:
        ch = src[i]
        if ch in ("'", '"'):
            i = _scan_quoted(src, i)
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_top_level(text: str, sep: str = ",") -> List[str]:
    parts, start, pd, bd, i, n = [], 0, 0, 0, 0, len(text)
    while i < n:
        ch = text[i]
        if ch in ("'", '"'):
            i = _scan_quoted(text, i)
            continue
        if ch == "(":
            pd += 1
        elif ch == ")":
            pd = max(0, pd - 1)
        elif ch == "[":
            bd += 1
        elif ch == "]":
            bd = max(0, bd - 1)
        elif ch == sep and pd == 0 and bd == 0:
            if item := text[start:i].strip():
                parts.append(item)
            start = i + 1
        i += 1
    if tail := text[start:].strip():
        parts.append(tail)
    return parts


def parse_php_parameters(param_str: str) -> List[Dict[str, Any]]:
    params: List[Dict[str, Any]] = []
    for raw in _split_top_level(param_str.strip(), ","):
        # Split on top-level '=' only when not inside strings/brackets/parens
        sides = _split_top_level(raw, "=")
        lhs = sides[0]
        m_var = re.search(r"\$([A-Za-z_][A-Za-z0-9_]*)", lhs)
        if not m_var:
            continue
        default_val = "=".join(sides[1:]).strip() if len(sides) > 1 else None
        params.append({"name": m_var.group(1), "required": len(sides) == 1, "default": default_val})
    return params


@dataclass
class PhpMethod:
    visibility: str
    name: str
    params: List[Dict[str, Any]]
    body: str


def extract_php_methods(clean_src: str) -> Dict[str, PhpMethod]:
    methods: Dict[str, PhpMethod] = {}
    pos, n = 0, len(clean_src)
    while pos < n and (m := _METHOD_HDR_RE.search(clean_src, pos)):
        vis, name = m.group(1), m.group(2)
        rparen = _find_matching_delim(clean_src, m.end() - 1, "(", ")")
        if rparen == -1:
            break
        j = rparen + 1
        while j < n and clean_src[j] not in "{;":
            j += 1
        if j >= n or clean_src[j] == ";":
            pos = j + 1
            continue
        rbrace = _find_matching_delim(clean_src, j, "{", "}")
        if rbrace == -1:
            break
        methods[name] = PhpMethod(vis, name, parse_php_parameters(clean_src[m.end() : rparen]), clean_src[j : rbrace + 1])
        pos = rbrace + 1
    return methods


def parse_php_array_literal(clean_src: str, start_idx: int) -> Tuple[Any, int]:
    """Parse a PHP array(...) or [...] literal using a regex token stream."""
    tokens = _PHP_ARRAY_TOK_RE.finditer(clean_src, start_idx)
    first = next(tokens, None)
    if first is None:
        return [], start_idx

    def _decode(tok: str) -> Any:
        if tok[0] in ("'", '"'):
            return re.sub(r"\\(.)", r"\1", tok[1:-1])
        low = tok.lower()
        if low == "true":
            return True
        if low == "false":
            return False
        if low == "null":
            return None
        return int(tok) if re.fullmatch(r"-?\d+", tok) else tok

    def _parse_body(it: Iterator[re.Match[str]]) -> Tuple[Any, int]:
        mapping: Dict[Any, Any] = {}
        items: List[Any] = []
        is_dict = False
        pending: Any = None
        has_pending = False
        expect_val = False
        end_pos = start_idx

        for m in it:
            tok = m.group(0)
            end_pos = m.end()
            if tok in (")", "]"):
                if has_pending:
                    items.append(pending)
                return ({**{str(i): v for i, v in enumerate(items)}, **mapping} if is_dict else items), end_pos
            if tok == ",":
                if has_pending:
                    items.append(pending)
                    has_pending = False
                continue
            if tok == "=>":
                is_dict = True
                expect_val = True
                continue
            val = _parse_body(it)[0] if (tok.startswith("array") or tok in ("[", "(")) else _decode(tok)
            if expect_val:
                mapping[pending] = val
                has_pending = expect_val = False
            else:
                pending, has_pending = val, True
        return (mapping if is_dict else items), end_pos

    return _parse_body(tokens)


# ---------------------------------------------------------------------------
# Control-Flow-Aware PHP HTTP Guard & Component Analyzer
# ---------------------------------------------------------------------------


def _extract_verbs_from_arg(arg: str) -> Tuple[Set[str], bool]:
    verbs, ajax = set(), False
    for m in re.finditer(r"['\"]([A-Za-z]+)['\"]", arg):
        u = m.group(1).upper()
        if u in HTTP_VERBS:
            verbs.add(u)
        elif u == "AJAX":
            ajax = True
    return verbs, ajax


def _find_top_level_if_chains(block_inner: str) -> List[Tuple[str, str, Optional[str]]]:
    if "if" not in block_inner:
        return []
    chains: List[Tuple[str, str, Optional[str]]] = []
    i, n = 0, len(block_inner)
    while i < n:
        ch = block_inner[i]
        if ch in ("'", '"'):
            i = _scan_quoted(block_inner, i)
            continue
        if ch == "{":
            end = _find_matching_delim(block_inner, i, "{", "}")
            i = (end + 1) if end != -1 else n
            continue
        if ch == "i" and (i == 0 or not (block_inner[i - 1].isalnum() or block_inner[i - 1] == "_")) and (m := _IF_RE.match(block_inner, i)):
            rp = _find_matching_delim(block_inner, m.end() - 1, "(", ")")
            if rp == -1:
                break
            cond = block_inner[m.end() : rp]
            k = rp + 1
            while k < n and block_inner[k] in " \t\r\n":
                k += 1
            if k < n and block_inner[k] == "{":
                then_end = _find_matching_delim(block_inner, k, "{", "}")
                if then_end == -1:
                    break
                then_body = block_inner[k : then_end + 1]
                cur, elseifs, else_body = then_end + 1, [], None
                while cur < n:
                    while cur < n and block_inner[cur] in " \t\r\n":
                        cur += 1
                    if m_elif := _ELSEIF_RE.match(block_inner, cur):
                        erp = _find_matching_delim(block_inner, m_elif.end() - 1, "(", ")")
                        if erp == -1:
                            break
                        ek = erp + 1
                        while ek < n and block_inner[ek] in " \t\r\n":
                            ek += 1
                        if ek < n and block_inner[ek] == "{":
                            eb_end = _find_matching_delim(block_inner, ek, "{", "}")
                            if eb_end == -1:
                                break
                            elseifs.append((block_inner[m_elif.end() : erp], block_inner[ek : eb_end + 1]))
                            cur = eb_end + 1
                            continue
                    if m_else := _ELSE_RE.match(block_inner, cur):
                        ek = m_else.end()
                        while ek < n and block_inner[ek] in " \t\r\n":
                            ek += 1
                        if ek < n and block_inner[ek] == "{":
                            eb_end = _find_matching_delim(block_inner, ek, "{", "}")
                            if eb_end != -1:
                                else_body = block_inner[ek : eb_end + 1]
                                cur = eb_end + 1
                    break
                chains.append((cond, then_body, else_body if not elseifs else None))
                for ec, eb in elseifs:
                    chains.append((ec, eb, None))
                if elseifs and else_body is not None:
                    chains.append((cond + " || " + " || ".join(ec for ec, _ in elseifs), "", else_body))
                i = cur
                continue
        i += 1
    return chains


def _parse_request_is_cond(cond: str, negated: bool) -> Tuple[Set[str], bool]:
    """Parse purely negated (`&&`) or purely positive (`||`) `$this->request->is(...)` conditions."""
    s = cond.strip()
    if negated:
        if "||" in s or " or " in s.lower():
            return set(), False
        parts = re.split(r"&&|\band\b", s, flags=re.IGNORECASE)
        pat = r"!\s*\$this->(?:[Cc]ontroller->)?request->is\s*\((.+)\)"
    else:
        if "&&" in s or " and " in s.lower() or "!" in s:
            return set(), False
        parts = re.split(r"\|\||\bor\b", s, flags=re.IGNORECASE)
        pat = r"\$this->(?:[Cc]ontroller->)?request->is\s*\((.+)\)"
    verbs, saw_ajax = set(), False
    for p in parts:
        m = re.fullmatch(pat, p.strip(), re.DOTALL)
        if not m:
            return set(), False
        v, ax = _extract_verbs_from_arg(m.group(1))
        verbs |= v
        saw_ajax = saw_ajax or (ax and not v)
    return verbs, (saw_ajax and not verbs)


def _direct_mna_msg(block: str) -> Optional[str]:
    inner = block.strip()
    if inner.startswith("{") and inner.endswith("}"):
        inner = inner[1:-1].strip()
    m = _MNA_THROW_RE.match(inner)
    return m.group(1).strip() if m else None


def _strip_nested_braces(inner: str) -> str:
    out, i, n = [], 0, len(inner)
    while i < n:
        ch = inner[i]
        if ch in ("'", '"'):
            nxt = _scan_quoted(inner, i)
            out.append(inner[i:nxt])
            i = nxt
        elif ch == "{":
            end = _find_matching_delim(inner, i, "{", "}")
            if end == -1:
                break
            out.append("{}")
            i = end + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _analyze_method_body(
    body: str,
    all_methods: Dict[str, PhpMethod],
    visited: Optional[Set[str]] = None,
    in_theme_branch: bool = False,
) -> Dict[str, Any]:
    if visited is None:
        visited = set()
    res: Dict[str, Any] = {
        "enforced_methods": set(),
        "rest_enforced_methods": set(),
        "conditional_enforced_methods": set(),
        "accepted_methods": set(),
        "describe_only_methods": set(),
        "ajax_only": False,
    }
    inner = body[1:-1] if body.startswith("{") and body.endswith("}") else body
    saw_write_branch = False

    def _merge(sub: Dict[str, Any]) -> None:
        for k in ("enforced_methods", "rest_enforced_methods", "conditional_enforced_methods", "accepted_methods", "describe_only_methods"):
            res[k] |= sub[k]
        res["ajax_only"] = res["ajax_only"] or sub["ajax_only"]

    for cond, then_body, else_body in _find_top_level_if_chains(inner):
        is_theme = in_theme_branch or ("$this->theme" in cond)
        pos_verbs, _ = _parse_request_is_cond(cond, negated=False)
        if pos_verbs & {"POST", "PUT", "DELETE", "PATCH"}:
            saw_write_branch = True

        if _DESCRIBE_RE.search(then_body):
            c_verbs, _ = _extract_verbs_from_arg(" ".join(re.findall(r"request->is\s*\(([^)]+)\)", cond)))
            if ("GET" in c_verbs and "!" not in cond and not (c_verbs & {"POST", "PUT", "DELETE"})) or (
                _IS_REST_RE.search(cond) and saw_write_branch and not pos_verbs
            ):
                res["describe_only_methods"].add("GET")

        neg_verbs, neg_ajax = _parse_request_is_cond(cond, negated=True)
        if neg_verbs or neg_ajax:
            if _direct_mna_msg(then_body) is not None:
                if neg_ajax:
                    res["ajax_only"] = True
                elif is_theme:
                    res["conditional_enforced_methods"] |= neg_verbs
                else:
                    res["enforced_methods"] |= neg_verbs
                    res["accepted_methods"] |= neg_verbs
            else:
                for sub_cond, sub_then, _ in _find_top_level_if_chains(then_body[1:-1] if then_body.startswith("{") else then_body):
                    if _IS_REST_RE.search(sub_cond) and _direct_mna_msg(sub_then) is not None and neg_verbs:
                        res["rest_enforced_methods"] |= neg_verbs
                        res["accepted_methods"] |= neg_verbs
                    if _IS_REST_RE.search(sub_cond) and _DESCRIBE_RE.search(sub_then):
                        res["describe_only_methods"].add("GET")

        if pos_verbs and else_body is not None:
            msg = _direct_mna_msg(else_body)
            if msg is not None and (_ELSE_HTTP_HINT_RE.search(msg) or "not allowed" in msg.lower()):
                target_bucket = "conditional_enforced_methods" if is_theme else "enforced_methods"
                res[target_bucket] |= pos_verbs
                if not is_theme:
                    res["accepted_methods"] |= pos_verbs
            if _DESCRIBE_RE.search(else_body) and re.search(r"_(?:isRest|IndexFilter->isRest)|RestResponse->describe", else_body):
                res["describe_only_methods"].add("GET")

        for child in (then_body, else_body):
            if child:
                _merge(_analyze_method_body(child, all_methods, visited=visited, in_theme_branch=is_theme))

    top_only = _strip_nested_braces(inner)
    for m in re.finditer(r"\$this->(?:[Cc]ontroller->)?request->allowMethod\s*\(([^)]+)\)", top_only):
        verbs, _ = _extract_verbs_from_arg(m.group(1))
        if verbs:
            res["conditional_enforced_methods" if in_theme_branch else "enforced_methods"] |= verbs
            if not in_theme_branch:
                res["accepted_methods"] |= verbs

    for m in re.finditer(r"\$this->(CRUD|AdminCrud|Block[Ll]ist)->([A-Za-z0-9_]+)\s*\(", top_only):
        comp = "BlockList" if m.group(1).lower() == "blocklist" else m.group(1)
        if rule := COMPONENT_METHOD_RULES.get((comp, m.group(2))):
            res["enforced_methods"] |= rule[0]
            res["accepted_methods"] |= rule[1]

    for m in re.finditer(r"\$this->(?:[Cc]ontroller->)?request->is\s*\(([^)]+)\)", inner):
        res["accepted_methods"] |= _extract_verbs_from_arg(m.group(1))[0]

    for m in re.finditer(r"\$this->([A-Za-z0-9_]+)\s*\(", inner):
        hname = m.group(1)
        if hname in all_methods and hname not in visited and (all_methods[hname].visibility != "public" or hname.startswith("_")):
            visited.add(hname)
            _merge(_analyze_method_body(all_methods[hname].body, all_methods, visited=visited, in_theme_branch=in_theme_branch))

    res["accepted_methods"] -= res["describe_only_methods"]
    return res


# ---------------------------------------------------------------------------
# Routes, ACLComponent, RestResponseComponent & OpenAPI Parsers
# ---------------------------------------------------------------------------


def parse_routes_php(clean_src: str) -> Dict[str, Any]:
    rest_resources: List[str] = []
    custom_routes: List[Dict[str, Any]] = []

    for m in re.finditer(r"Router::mapResources\s*\(", clean_src):
        rp = _find_matching_delim(clean_src, m.end() - 1, "(", ")")
        if rp != -1:
            rest_resources.extend(sm.group(1).lower() for sm in re.finditer(r"['\"]([A-Za-z0-9_]+)['\"]", clean_src[m.end() : rp]))

    for m in re.finditer(r"Router::connect\s*\(", clean_src):
        rp = _find_matching_delim(clean_src, m.end() - 1, "(", ")")
        if rp == -1:
            continue
        args = _split_top_level(clean_src[m.end() : rp], ",")
        if len(args) < 2 or not (len(args[0]) >= 2 and args[0][0] in ("'", '"') and args[0][-1] == args[0][0]):
            continue
        t_arg = args[1]
        arr_idx = 0 if t_arg.startswith("[") else (t_arg.find("(") if re.match(r"array\s*\(", t_arg) else -1)
        if arr_idx == -1:
            continue
        target_val, _ = parse_php_array_literal(t_arg, arr_idx)
        if isinstance(target_val, dict) and "controller" in target_val and "action" in target_val:
            action = str(target_val["action"])
            if target_val.get("admin") and not action.startswith("admin_"):
                action = "admin_" + action
            custom_routes.append({"path": args[0][1:-1], "controller": str(target_val["controller"]).lower(), "action": action})

    return {"map_resources": sorted(set(rest_resources)), "custom_routes": custom_routes}


def parse_acl_list(clean_src: str) -> Dict[str, Dict[str, Any]]:
    m = re.search(r"const\s+ACL_LIST\s*=\s*(array\s*\(|\[)", clean_src)
    if not m:
        raise RuntimeError("Could not locate ACLComponent::ACL_LIST")
    parsed, _ = parse_php_array_literal(clean_src, m.end() - 1)
    if not isinstance(parsed, dict):
        raise RuntimeError("Parsed ACLComponent::ACL_LIST is not an associative array")
    return {str(k): (v if isinstance(v, dict) else {}) for k, v in parsed.items()}


def parse_rest_response_descriptions(clean_src: str) -> Dict[str, Dict[str, Dict[str, Any]]]:
    m = re.search(r"private\s+\$__descriptions\s*=\s*(array\s*\(|\[)", clean_src)
    if not m:
        raise RuntimeError("Could not locate RestResponseComponent::$__descriptions")
    parsed, _ = parse_php_array_literal(clean_src, m.end() - 1)
    if not isinstance(parsed, dict):
        raise RuntimeError("Parsed RestResponseComponent::$__descriptions is not an associative array")
    return {
        str(s): {str(a): (meta if isinstance(meta, dict) else {}) for a, meta in acts.items()}
        for s, acts in parsed.items()
        if isinstance(acts, dict)
    }


def parse_openapi_paths(yaml_src: str) -> List[Dict[str, Any]]:
    """Stdlib indentation-aware parser for OpenAPI 3.0 `paths:` operations."""
    ops: List[Dict[str, Any]] = []
    in_paths, cur_path, cur_op = False, None, None
    for line_no, raw in enumerate(yaml_src.splitlines(), 1):
        if raw == "paths:":
            in_paths, cur_path, cur_op = True, None, None
            continue
        if in_paths and raw and not raw[0].isspace() and not raw.startswith("#"):
            break
        if not in_paths or not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if m_path := re.match(r'^  (["\']?)(/[^\n]*?)\1:\s*(?:#.*)?$', raw):
            cur_path, cur_op = m_path.group(2), None
        elif cur_path is not None and (m_meth := re.match(r"^    (get|post|put|delete|patch|head|options):\s*(?:#.*)?$", raw, re.IGNORECASE)):
            cur_op = {"path": cur_path, "method": m_meth.group(1).upper(), "line": line_no, "operation_id": None}
            ops.append(cur_op)
        elif re.match(r"^    \S", raw):
            cur_op = None
        elif cur_op is not None and (m_opid := re.match(r'^      operationId:\s*(["\']?)([^"\'\s#]+)\1', raw)):
            cur_op["operation_id"] = m_opid.group(2)
    return ops


def parse_yaml_subset(src: str) -> Any:
    """Parse the YAML subset used by openapi.yaml, raising ValueError on any other syntax.

    Scalars stay strings. Block scalars become None because their text is not needed.
    """
    lines = src.split("\n")
    pos = 0

    def fail(reason: str) -> None:
        raise ValueError(f"Unsupported YAML at line {pos + 1} ({reason}): {lines[pos].strip()[:80] if pos < len(lines) else 'end of file'}")

    def peek() -> Tuple[int, str]:
        nonlocal pos
        while pos < len(lines):
            text = lines[pos].strip(" \r")
            if text and text[0] != "#":
                if "\t" in text:
                    fail("tab character")
                return len(lines[pos]) - len(lines[pos].lstrip(" ")), text
            pos += 1
        return -1, ""

    def unquote(token: str) -> str:
        if token[0] == "'":
            return token[1:-1].replace("''", "'")
        try:
            return json.loads(token) if token[0] == '"' else token.strip()
        except ValueError:
            fail("escape sequence")
            raise

    def scalar(text: str, parent_indent: int) -> Any:
        """Consume a value that starts on the current line."""
        nonlocal pos
        out: Any = None
        if _YAML_BLOCK_RE.fullmatch(text):
            min_indent = 0
            while pos + 1 < len(lines):
                nxt = lines[pos + 1]
                indent = len(nxt) - len(nxt.lstrip(" "))
                if nxt.strip():
                    min_indent = min_indent or max(indent, parent_indent + 1)
                    if indent < min_indent:
                        break
                pos += 1
        elif text[0] in "\"'":
            if not (m := _YAML_QUOTED_RE.fullmatch(text)):
                fail("quoted scalar")
            out = unquote(m.group(1))
        elif re.fullmatch(r"\{\s*\}(?:\s+#.*)?", text):
            out = {}
        elif text[0] == "[":
            if not _YAML_FLOW_RE.fullmatch(text):
                fail("flow sequence")
            out = [unquote(t) for t in re.findall(_YAML_FLOW_ITEM, text[1 : text.rindex("]")])]
        else:
            out = re.sub(r"\s+#.*", "", text)
            if text[0] in "{}]&*!|>@`%," or re.match(r"[-?:](\s|$)", text) or re.search(r":(\s|$)", out):
                fail("plain scalar")
        pos += 1
        return out

    def node(parent_indent: int, in_mapping: bool = False) -> Any:
        nonlocal pos
        indent, text = peek()
        is_seq = text == "-" or text.startswith("- ")
        if indent <= parent_indent and not (is_seq and in_mapping and indent == parent_indent):
            return ""
        if is_seq:
            items: List[Any] = []
            while (nxt := peek())[0] == indent and (nxt[1] == "-" or nxt[1].startswith("- ")):
                lines[pos] = " " * (indent + 1) + nxt[1][1:]
                items.append(node(indent))
            if peek()[0] > indent:
                fail("indentation")
            return items
        if not _YAML_KEY_RE.match(text):
            return scalar(text, parent_indent)
        mapping: Dict[str, Any] = {}
        while (nxt := peek())[0] == indent and not (nxt[1] == "-" or nxt[1].startswith("- ")):
            m = _YAML_KEY_RE.match(nxt[1])
            if not m or (m.group(1)[0] not in "\"'" and " #" in m.group(1)):
                fail("mapping key")
            key, rest = unquote(m.group(1)), m.group(2)
            if key in mapping or key == "<<":
                fail("duplicate or merge key")
            if rest and rest[0] != "#":
                mapping[key] = scalar(rest, indent)
            else:
                pos += 1
                mapping[key] = node(indent, in_mapping=True)
        if peek()[0] > indent:
            fail("indentation")
        return mapping

    doc = node(-1)
    if peek()[0] != -1:
        fail("trailing content")
    return doc


def parse_openapi_request_bodies(yaml_src: str) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Map (path, METHOD) to its JSON request body: `required`, all `fields`, and `required_fields`.

    Fields are path tuples; "[]" stands for the items of an array and () for the body itself.
    """
    doc = parse_yaml_subset(yaml_src)

    def deref(obj: Dict[str, Any], seen: Tuple[str, ...]) -> Tuple[Dict[str, Any], Tuple[str, ...]]:
        while "$ref" in obj:
            ref = obj["$ref"]
            if ref in seen:
                return {}, seen
            seen += (ref,)
            obj = doc
            for part in ref.split("/")[1:] if ref.startswith("#/") else [ref]:
                if not isinstance(obj, dict) or part not in obj:
                    raise ValueError(f"Unresolved OpenAPI $ref '{ref}'")
                obj = obj[part]
        return obj, seen

    def walk(schema: Dict[str, Any], path: Tuple[str, ...], seen: Tuple[str, ...]) -> Tuple[Set[Tuple[str, ...]], Set[Tuple[str, ...]]]:
        schema, seen = deref(schema, seen)
        fields, required = {path}, {path + (n,) for n in schema.get("required", [])}
        subs = [(v, path + (k,)) for k, v in (schema.get("properties") or {}).items()]
        subs += [(schema["items"], path + ("[]",))] if "items" in schema else []
        for sub, sub_path in subs + [(v, path) for v in schema.get("allOf", [])]:
            sub_fields, sub_required = walk(sub, sub_path, seen)
            fields |= sub_fields
            required |= sub_required
        for key in ("oneOf", "anyOf"):
            branches = [walk(v, path, seen) for v in schema.get(key, [])]
            fields |= set().union(*(f for f, _ in branches))
            required |= set.intersection(*(q for _, q in branches)) if branches else set()
        return fields, required

    bodies: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for path, item in doc["paths"].items():
        for verb, op in item.items():
            if verb.upper() not in HTTP_VERBS or "requestBody" not in op:
                continue
            body, _ = deref(op["requestBody"], ())
            if "application/json" in body["content"]:
                fields, required = walk(body["content"]["application/json"].get("schema") or {}, (), ())
                bodies[(path, verb.upper())] = {"required": body.get("required") == "true", "fields": fields, "required_fields": required}
    return bodies


# ---------------------------------------------------------------------------
# Feature 1: Contract Extractor & URL Resolver
# ---------------------------------------------------------------------------


def _format_method_fields(analysis: Dict[str, Any], params: List[Dict[str, Any]], acl: Any) -> Dict[str, Any]:
    return {
        "enforced_methods": sorted(analysis["enforced_methods"]),
        "rest_enforced_methods": sorted(analysis["rest_enforced_methods"]),
        "conditional_enforced_methods": sorted(analysis["conditional_enforced_methods"]),
        "accepted_methods": sorted(analysis["accepted_methods"]),
        "describe_only_methods": sorted(analysis["describe_only_methods"]),
        "ajax_only": analysis["ajax_only"],
        "parameters": params,
        "acl": acl,
    }


class ContractExtractor:
    """Extract ground-truth MISP API contracts from controllers, routes, ACL, RestResponse, and OpenAPI."""

    def __init__(self, loader: SourceLoader):
        self.loader = loader

    def extract(self) -> Dict[str, Any]:
        routes_info = (
            parse_routes_php(strip_php_comments(self.loader.read_text("app/Config/routes.php")))
            if self.loader.exists("app/Config/routes.php")
            else {"map_resources": [], "custom_routes": []}
        )
        acl_list = (
            parse_acl_list(strip_php_comments(self.loader.read_text("app/Controller/Component/ACLComponent.php")))
            if self.loader.exists("app/Controller/Component/ACLComponent.php")
            else {}
        )
        acl_lower_map = {k.lower(): k for k in acl_list}
        global_acl = acl_list.get("*", {})

        rest_descriptions = (
            parse_rest_response_descriptions(strip_php_comments(self.loader.read_text("app/Controller/Component/RestResponseComponent.php")))
            if self.loader.exists("app/Controller/Component/RestResponseComponent.php")
            else {}
        )
        openapi_ops: List[Dict[str, Any]] = []
        if self.loader.exists("app/webroot/doc/openapi.yaml"):
            yaml_src = self.loader.read_text("app/webroot/doc/openapi.yaml")
            bodies = parse_openapi_request_bodies(yaml_src)
            openapi_ops = [{**op, "request_body": bodies.get((op["path"], op["method"]))} for op in parse_openapi_paths(yaml_src)]

        raw_controllers = {
            Path(p).stem: extract_php_methods(strip_php_comments(self.loader.read_text(p)))
            for p in self.loader.list_files("app/Controller")
            if p.count("/") == 2 and p.endswith("Controller.php")
        }

        def _is_action(name: str, m: PhpMethod) -> bool:
            return m.visibility == "public" and name not in IGNORED_LIFECYCLE_METHODS and not name.startswith("_")

        app_methods = raw_controllers.get("AppController", {})
        inherited_actions = {
            mname: {"controller": "AppController", "action": mname, **_format_method_fields(_analyze_method_body(m.body, app_methods), m.params, global_acl.get(mname, []))}
            for mname, m in sorted(app_methods.items())
            if _is_action(mname, m)
        }

        alias_to_controller: Dict[str, str] = {}
        concrete_controllers = sorted(c for c in raw_controllers if c != "AppController")
        endpoints: Dict[str, Dict[str, Any]] = {}
        action_index: Dict[Tuple[str, str], str] = {}

        for cname in concrete_controllers:
            snake, aliases = controller_aliases(cname)
            for al in aliases:
                alias_to_controller[al.lower()] = cname
            ms = raw_controllers[cname]
            acl_key = acl_lower_map.get(aliases[-1].lower()) or acl_lower_map.get(snake.lower())
            ctrl_acl = acl_list.get(acl_key, {}) if acl_key else {}
            ctrl_acl_lower = {k.lower(): k for k in ctrl_acl}

            for mname, method in sorted(ms.items()):
                if not _is_action(mname, method):
                    continue
                if mname.startswith("admin_"):
                    unprefixed = mname[6:]
                    canonical = f"/admin/{snake}/{unprefixed}"
                    routes = {f"/admin/{al}/{unprefixed}" for al in aliases} | {f"/{al}/{mname}" for al in aliases}
                    if mname == "admin_index":
                        routes |= {f"/admin/{al}" for al in aliases}
                elif mname == "index":
                    canonical = f"/{snake}/index"
                    routes = {f"/{al}/index" for al in aliases} | {f"/{al}" for al in aliases}
                else:
                    canonical = f"/{snake}/{mname}"
                    routes = {f"/{al}/{mname}" for al in aliases}

                if mname in ctrl_acl:
                    acl_val, acl_def = ctrl_acl[mname], True
                elif mname.lower() in ctrl_acl_lower:
                    acl_val, acl_def = ctrl_acl[ctrl_acl_lower[mname.lower()]], True
                elif mname in global_acl:
                    acl_val, acl_def = global_acl[mname], True
                else:
                    acl_val, acl_def = [], False

                endpoints[canonical] = {
                    "controller": cname, "action": mname, "routes": sorted(routes),
                    **_format_method_fields(_analyze_method_body(method.body, ms), method.params, acl_val),
                    "acl_defined": acl_def, "openapi": [], "rest_response": None,
                }
                action_index[(cname, mname.lower())] = canonical

        for cr in routes_info["custom_routes"]:
            cname = alias_to_controller.get(cr["controller"].lower())
            ep_key = action_index.get((cname, cr["action"].lower())) if cname else None
            if ep_key:
                rnorm = cr["path"].rstrip("*")
                rnorm = rnorm.rstrip("/") if rnorm != "/" else rnorm
                endpoints[ep_key]["routes"] = sorted(set(endpoints[ep_key]["routes"]) | {rnorm})

        openapi_bindings: List[Dict[str, Any]] = []
        oa_grouped: Dict[Tuple[str, str], Dict[str, Dict[str, Any]]] = {}
        for op in openapi_ops:
            target = resolve_url_to_action(op["path"], op["method"], alias_to_controller, action_index, inherited_actions, routes_info["map_resources"])
            openapi_bindings.append({
                **op,
                "resolved_controller": target[0] if target else None,
                "resolved_action": target[1] if target else None,
                "endpoint_key": target[2] if target else None,
                "inherited": target[3] if target else False,
            })
            if target and not target[3]:
                oa_grouped.setdefault((target[2], op["path"]), {})[op["method"]] = op

        for (ep_key, oa_path), by_method in sorted(oa_grouped.items()):
            methods = sorted(by_method)
            endpoints[ep_key]["openapi"].append({
                "path": oa_path,
                "methods": methods,
                "operation_ids": [by_method[m]["operation_id"] for m in methods if by_method[m].get("operation_id")],
            })

        rest_response_bindings: List[Dict[str, Any]] = []
        inh_lower = {k.lower(): k for k in inherited_actions}
        for scope, actions in sorted(rest_descriptions.items()):
            cname = resolve_rest_scope_to_controller(scope, alias_to_controller, concrete_controllers)
            for rr_action, meta in sorted(actions.items()):
                ep_key = action_index.get((cname, rr_action.lower())) if cname else None
                inherited, resolved_action = False, rr_action
                if ep_key:
                    resolved_action = endpoints[ep_key]["action"]
                elif cname and rr_action.lower() in inh_lower:
                    inherited = True
                    resolved_action = inh_lower[rr_action.lower()]
                    ep_key = f"/{controller_aliases(cname)[0]}/{resolved_action}"

                rr_meta = {
                    "scope": scope, "action": rr_action,
                    "method": str(meta["method"]).upper() if meta.get("method") else None,
                    "http_method": str(meta["http_method"]).upper() if meta.get("http_method") else None,
                    "operation_id": meta.get("operationId"),
                    "mandatory": meta.get("mandatory", []),
                    "optional": meta.get("optional", []),
                    "params": meta.get("params", []),
                }
                rest_response_bindings.append({
                    **rr_meta, "resolved_controller": cname,
                    "resolved_action": resolved_action if (ep_key or inherited) else None,
                    "endpoint_key": ep_key, "inherited": inherited,
                })
                if ep_key and ep_key in endpoints:
                    endpoints[ep_key]["rest_response"] = rr_meta

        return {
            "controllers": concrete_controllers, "alias_to_controller": alias_to_controller,
            "action_index": action_index, "inherited_actions": inherited_actions,
            "endpoints": endpoints, "routes": routes_info, "acl_list": acl_list,
            "openapi_bindings": openapi_bindings, "rest_response_bindings": rest_response_bindings,
        }


def resolve_rest_scope_to_controller(scope: str, alias_to_controller: Dict[str, str], concrete_controllers: Sequence[str]) -> Optional[str]:
    ctrl_set = set(concrete_controllers)
    cands = [f"{scope}Controller", f"{scope}sController"] + ([f"{scope[:-1]}iesController"] if scope.endswith("y") else [])
    for c in cands:
        if c in ctrl_set:
            return c
    snake = camel_to_snake(scope)
    for p in (snake, f"{snake}s", f"{snake[:-1]}ies" if snake.endswith("y") else ""):
        if p and p in alias_to_controller:
            return alias_to_controller[p]
    return None


def resolve_url_to_action(
    path: str, http_method: str, alias_to_controller: Dict[str, str],
    action_index: Dict[Tuple[str, str], str], inherited_actions: Dict[str, Any], rest_resources: Sequence[str],
) -> Optional[Tuple[str, str, str, bool]]:
    cleaned = path.split("?")[0].strip("/")
    if not cleaned:
        ep_key = action_index.get(("EventsController", "index"))
        return ("EventsController", "index", ep_key, False) if ep_key else None
    segs = [s for s in cleaned.split("/") if s]
    admin = segs[0].lower() == "admin"
    if admin:
        segs = segs[1:]
    if not segs:
        return None
    while len(segs) > 1 and re.match(r"^[A-Za-z0-9_]+:", segs[-1]):
        segs = segs[:-1]
    if "." in segs[-1] and segs[-1].lower() != "gpg.asc":
        stem, ext = segs[-1].rsplit(".", 1)
        if ext.lower() in ("json", "xml", "csv") and stem:
            segs[-1] = stem
    ctrl_seg = segs[0].lower()
    if ctrl_seg == "gpg.asc":
        ep_key = action_index.get(("UsersController", "getgpgpublickey"))
        return ("UsersController", "getGpgPublicKey", ep_key, False) if ep_key else None
    cname = alias_to_controller.get(ctrl_seg)
    if not cname:
        return None

    method_u = http_method.upper()
    if len(segs) == 1:
        action_cand = "add" if (ctrl_seg in rest_resources and method_u == "POST") else ("admin_index" if admin else "index")
    elif len(segs) == 2 and segs[1].startswith("{") and ctrl_seg in rest_resources:
        action_cand = {"GET": "view", "PUT": "edit", "POST": "edit", "DELETE": "delete"}.get(method_u)
    else:
        raw = segs[1]
        action_cand = ("admin_index" if admin else "index") if raw.startswith("{") else (f"admin_{raw}" if admin and not raw.lower().startswith("admin_") else raw)
    if not action_cand:
        return None

    if ep_key := action_index.get((cname, action_cand.lower())):
        return cname, action_cand, ep_key, False
    if admin and action_cand.lower().startswith("admin_"):
        plain = action_cand[6:]
        if ep_key := action_index.get((cname, plain.lower())):
            return cname, plain, ep_key, False
    inh_lower = {k.lower(): k for k in inherited_actions}
    if action_cand.lower() in inh_lower:
        inh_name = inh_lower[action_cand.lower()]
        return cname, inh_name, f"/{controller_aliases(cname)[0]}/{inh_name}", True
    return None


# ---------------------------------------------------------------------------
# Feature 2: Manifest Builder & PyMISP AST Verifier
# ---------------------------------------------------------------------------


_MANIFEST_FIELDS = (
    "controller", "action", "routes", "enforced_methods", "rest_enforced_methods",
    "conditional_enforced_methods", "accepted_methods", "describe_only_methods",
    "ajax_only", "parameters", "acl", "openapi", "rest_response",
)


def build_manifest(contract: Dict[str, Any]) -> Dict[str, Any]:
    eps_in = contract["endpoints"]
    eps_out = {k: {f: eps_in[k][f] for f in _MANIFEST_FIELDS} for k in sorted(eps_in)}
    return {
        "schema_version": 1,
        "summary": {
            "total_controllers": len(contract["controllers"]),
            "total_endpoints": len(eps_out),
            "strictly_enforced_endpoints": sum(1 for e in eps_out.values() if e["enforced_methods"] or e["rest_enforced_methods"]),
            "openapi_mapped_endpoints": sum(len(e["openapi"]) for e in eps_out.values()),
            "rest_response_described_endpoints": sum(1 for e in eps_out.values() if e["rest_response"] is not None),
        },
        "inherited_actions": contract["inherited_actions"],
        "endpoints": eps_out,
    }


def serialize_manifest(manifest: Dict[str, Any]) -> str:
    return json.dumps(manifest, indent=2, sort_keys=True) + "\n"


class PyMispVerifier:
    """Static AST verifier checking PyMISP `_prepare_request` calls against the contract."""

    def __init__(self, manifest: Dict[str, Any], rest_resources: Sequence[str] = ("events", "attributes")):
        self.rest_resources = list(rest_resources)
        self.endpoints = manifest.get("endpoints", {})
        self.inherited_actions = manifest.get("inherited_actions", {})
        self.alias_to_controller: Dict[str, str] = {}
        self.action_index: Dict[Tuple[str, str], str] = {}
        for ep_key, ep in self.endpoints.items():
            for al in controller_aliases(ep["controller"])[1]:
                self.alias_to_controller[al.lower()] = ep["controller"]
            self.action_index[(ep["controller"], ep["action"].lower())] = ep_key

    def verify_path(self, pymisp_path: Path) -> Dict[str, Any]:
        target = Path(pymisp_path)
        if not target.exists():
            return {"skipped": True, "reason": f"Path not found: {target}", "checked": 0, "findings": []}
        if target.is_file():
            py_files = [target]
        else:
            root = target / "pymisp" if (target / "pymisp").is_dir() else target
            py_files = sorted(root.glob("*.py") if (root / "api.py").is_file() else root.rglob("*.py"))
            if not py_files:
                return {"skipped": True, "reason": f"No Python files found under {target} (uninitialized submodule?)", "checked": 0, "findings": []}

        findings, checked = [], 0
        for pf in py_files:
            res = self.verify_source(pf.read_text(encoding="utf-8", errors="replace"), filename=str(pf))
            checked += res["checked"]
            findings.extend(res["findings"])
        return {"skipped": False, "checked": checked, "findings": findings}

    def verify_source(self, source: str, filename: str = "<snippet>") -> Dict[str, Any]:
        tree = ast.parse(source, filename=filename)
        findings: List[Dict[str, Any]] = []
        checked = 0
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for call in self._extract_prepare_requests(node):
                checked += 1
                target = resolve_url_to_action(
                    call["url"], call["method"], self.alias_to_controller,
                    self.action_index, self.inherited_actions, self.rest_resources,
                )
                if not target:
                    continue
                cname, action, ep_key, is_inh = target
                meta = self.inherited_actions.get(action) if is_inh else self.endpoints.get(ep_key)
                if not meta:
                    continue
                enforced = set(meta.get("enforced_methods", [])) | set(meta.get("rest_enforced_methods", []))
                if enforced and call["method"] not in enforced:
                    reason = f"PyMISP uses {call['method']} on {call['url']}, but {cname}::{action} enforces {sorted(enforced)}"
                elif call["method"] in set(meta.get("describe_only_methods", [])):
                    reason = f"PyMISP uses {call['method']} on {call['url']}, but {cname}::{action} only returns RestResponse->describe() on {call['method']}"
                else:
                    continue
                findings.append({"file": filename, "line": call["line"], "function": node.name, "method": call["method"], "url": call["url"], "controller": cname, "action": action, "reason": reason})
        return {"checked": checked, "findings": findings}

    def _extract_prepare_requests(self, func_node: ast.AST) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []

        def _attr_name(n: ast.AST) -> str:
            if isinstance(n, ast.Name):
                return n.id
            return f"{_attr_name(n.value)}.{n.attr}" if isinstance(n, ast.Attribute) else ""

        def eval_expr(expr: Optional[ast.AST], env: Dict[str, Set[str]]) -> Set[str]:
            if expr is None:
                return set()
            if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
                return {expr.value}
            if isinstance(expr, ast.Name):
                return set(env.get(expr.id, set()))
            if isinstance(expr, ast.JoinedStr):
                acc: Set[str] = {""}
                for v in expr.values:
                    if isinstance(v, ast.Constant) and isinstance(v.value, str):
                        acc = {a + v.value for a in acc}
                    elif isinstance(v, ast.FormattedValue):
                        if isinstance(v.value, ast.Attribute) and v.value.attr in ("root_url", "baseurl"):
                            continue
                        sub = eval_expr(v.value, env)
                        acc = {a + s for a in acc for s in sub} if (sub and all("/" in s for s in sub)) else {a + "{param}" for a in acc}
                return acc
            if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
                l, r = eval_expr(expr.left, env), eval_expr(expr.right, env)
                return {lv + rv for lv in l for rv in r} if (l and r) else (l or set())
            if isinstance(expr, ast.Call) and _attr_name(expr.func) in ("urljoin", "posixpath.join", "os.path.join") and expr.args:
                parts = [
                    eval_expr(a, env) or {"{param}"}
                    for a in expr.args
                    if not (isinstance(a, ast.Attribute) and a.attr in ("root_url", "baseurl"))
                ]
                if not parts:
                    return set()
                acc = set(parts[0])
                for pset in parts[1:]:
                    acc = {f"{a.rstrip('/')}/{b.lstrip('/')}" for a in acc for b in pset}
                return acc
            return set()

        def visit_calls(node: Optional[ast.AST], env: Dict[str, Set[str]]) -> None:
            if node is None:
                return
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and _attr_name(sub.func) == "self._prepare_request":
                    kw = {k.arg: k.value for k in sub.keywords}
                    m_arg = kw.get("method", sub.args[0] if len(sub.args) >= 1 else None)
                    u_arg = kw.get("url", sub.args[1] if len(sub.args) >= 2 else None)
                    for m in sorted(x.upper() for x in eval_expr(m_arg, env) if x.upper() in HTTP_VERBS):
                        for u in sorted(eval_expr(u_arg, env)):
                            if norm := _normalize_pymisp_url(u):
                                results.append({"line": sub.lineno, "method": m, "url": norm})

        def walk(stmts: Sequence[ast.stmt], env: Dict[str, Set[str]]) -> Dict[str, Set[str]]:
            for st in stmts:
                for _, field_val in ast.iter_fields(st):
                    if isinstance(field_val, ast.expr):
                        visit_calls(field_val, env)
                    elif isinstance(field_val, list):
                        for item in field_val:
                            if isinstance(item, ast.withitem):
                                visit_calls(item.context_expr, env)
                if isinstance(st, (ast.Assign, ast.AnnAssign)):
                    vals = eval_expr(st.value, env)
                    targets = st.targets if isinstance(st, ast.Assign) else [st.target]
                    for t in targets:
                        if isinstance(t, ast.Name):
                            if vals:
                                env[t.id] = vals
                            else:
                                env.pop(t.id, None)
                elif isinstance(st, ast.AugAssign) and isinstance(st.op, ast.Add) and isinstance(st.target, ast.Name):
                    cur, rhs = env.get(st.target.id, set()), eval_expr(st.value, env)
                    if cur and rhs:
                        env[st.target.id] = {c + r for c in cur for r in rhs}
                elif isinstance(st, ast.If):
                    pre = {k: set(v) for k, v in env.items()}
                    e_then = walk(st.body, {k: set(v) for k, v in pre.items()})
                    e_else = walk(st.orelse, {k: set(v) for k, v in pre.items()}) if st.orelse else pre
                    env = {k: e_then.get(k, set()) | e_else.get(k, set()) for k in set(e_then) | set(e_else)}
                elif isinstance(st, (ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try)):
                    pre = {k: set(v) for k, v in env.items()}
                    for attr in ("body", "orelse", "finalbody"):
                        if sub := getattr(st, attr, None):
                            env = walk(sub, env)
                    for h in getattr(st, "handlers", []):
                        h_env = walk(h.body, {k: set(v) for k, v in pre.items()})
                        for k, v in h_env.items():
                            env[k] = env.get(k, set()) | v
            return env

        walk(getattr(func_node, "body", []), {})
        return results


def _normalize_pymisp_url(url: str) -> str:
    s = re.sub(r"^https?://[^/]+", "", url.strip()).split("?", 1)[0].strip("/")
    s = re.sub(r"\{[^}]+\}", "{param}", s)
    return f"/{s}" if s else ""


# ---------------------------------------------------------------------------
# Feature 3: Multi-Layer Contract Validator
# ---------------------------------------------------------------------------


class ContractValidator:
    def __init__(self, loader: SourceLoader):
        self.loader = loader

    def validate(self, check_manifest: bool = False) -> Dict[str, Any]:
        contract = ContractExtractor(self.loader).extract()
        errors: List[Dict[str, str]] = []

        def add_err(layer: str, loc: str, msg: str) -> None:
            errors.append({"layer": layer, "location": loc, "message": msg})

        def _meta_for(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            return contract["inherited_actions"].get(entry["resolved_action"]) if entry["inherited"] else contract["endpoints"].get(entry["endpoint_key"])

        oa_opids: Dict[str, List[Dict[str, Any]]] = {}
        for op in contract["openapi_bindings"]:
            loc = f"app/webroot/doc/openapi.yaml:{op['line']}"
            if op.get("operation_id"):
                oa_opids.setdefault(op["operation_id"], []).append(op)
            if not op["resolved_controller"] or not op["resolved_action"]:
                add_err("openapi", loc, f"Unresolved OpenAPI operation {op['method']} {op['path']}")
                continue
            meta = _meta_for(op)
            if not meta:
                add_err("openapi", loc, f"Missing endpoint metadata for {op['method']} {op['path']}")
                continue
            eff = set(meta["enforced_methods"]) | set(meta["rest_enforced_methods"])
            if eff and op["method"] not in eff:
                add_err("openapi", loc, f"{op['method']} {op['path']} -> {op['resolved_controller']}::{op['resolved_action']} enforces {sorted(eff)}")
            if op["method"] in set(meta["describe_only_methods"]):
                add_err("openapi", loc, f"{op['method']} {op['path']} -> {op['resolved_controller']}::{op['resolved_action']} only returns RestResponse->describe() on {op['method']}")

        for opid, owners in sorted(oa_opids.items()):
            if len(owners) > 1:
                add_err("openapi", "app/webroot/doc/openapi.yaml", f"Duplicate OpenAPI operationId '{opid}': " + ", ".join(f"{o['method']} {o['path']} (L{o['line']})" for o in owners))

        rr_opids: Dict[str, List[Dict[str, Any]]] = {}
        for rr in contract["rest_response_bindings"]:
            loc = f"app/Controller/Component/RestResponseComponent.php ({rr['scope']}::{rr['action']})"
            if not rr["resolved_controller"] or not rr["resolved_action"]:
                add_err("rest_response", loc, f"Unresolved RestResponse entry {rr['scope']}::{rr['action']}")
                continue
            if rr["method"] and rr["http_method"] and rr["method"] != rr["http_method"]:
                add_err("rest_response", loc, f"method '{rr['method']}' != http_method '{rr['http_method']}'")
            meta = _meta_for(rr)
            if meta and rr["method"]:
                eff = set(meta["enforced_methods"]) | set(meta["rest_enforced_methods"])
                if eff and rr["method"] not in eff:
                    add_err("rest_response", loc, f"Declares method {rr['method']}, but {rr['resolved_controller']}::{rr['resolved_action']} enforces {sorted(eff)}")
                if rr["method"] in set(meta["describe_only_methods"]):
                    add_err("rest_response", loc, f"Declares method {rr['method']}, which only triggers RestResponse->describe()")
            if rr.get("operation_id"):
                rr_opids.setdefault(rr["operation_id"], []).append(rr)

        for opid, owners in sorted(rr_opids.items()):
            if len(owners) > 1:
                add_err("rest_response", "app/Controller/Component/RestResponseComponent.php", f"Duplicate RestResponse operationId '{opid}': " + ", ".join(f"{o['scope']}::{o['action']}" for o in owners))
            for rr in owners:
                rr_t = (rr["resolved_controller"], rr["resolved_action"])
                for oa in oa_opids.get(opid, []):
                    oa_t = (oa["resolved_controller"], oa["resolved_action"])
                    if rr_t != oa_t:
                        add_err("operation_id", f"RestResponse ({rr['scope']}::{rr['action']}) vs openapi.yaml:{oa['line']}", f"Cross-source operationId collision '{opid}': RestResponse maps to {rr_t[0]}::{rr_t[1]}, OpenAPI {oa['method']} {oa['path']} maps to {oa_t[0]}::{oa_t[1]}")

        for ep_key, ep in sorted(contract["endpoints"].items()):
            if not ep["acl_defined"]:
                add_err("acl", "app/Controller/Component/ACLComponent.php", f"Missing ACL_LIST entry for {ep['controller']}::{ep['action']} ({ep_key})")

        manifest = build_manifest(contract)
        if check_manifest:
            if not self.loader.exists("api_endpoints_manifest.json"):
                add_err("manifest", "api_endpoints_manifest.json", "api_endpoints_manifest.json does not exist. Run: python3 tools/api_contract/contract_tool.py generate-manifest")
            elif self.loader.read_text("api_endpoints_manifest.json") != serialize_manifest(manifest):
                add_err("manifest", "api_endpoints_manifest.json", "api_endpoints_manifest.json is stale or differs from extracted contract. Run: python3 tools/api_contract/contract_tool.py generate-manifest (or app/Console/cake API genManifest)")

        return {"valid": not errors, "error_count": len(errors), "errors": errors, "summary": manifest["summary"]}


# ---------------------------------------------------------------------------
# Feature 4: Git Revision Contract Differ & Release Notes Formatter
# ---------------------------------------------------------------------------


def _acl_tier(acl: Any) -> Tuple[str, Set[str]]:
    if acl in (["*"], "*"):
        return "wildcard", {"*"}
    if not acl:
        return "site_admin", set()
    if isinstance(acl, dict):
        if isinstance(acl.get("AND"), list):
            return "and", {str(x) for x in acl["AND"]}
        if isinstance(acl.get("OR"), list):
            return "or", {str(x) for x in acl["OR"]}
    if isinstance(acl, list):
        return ("single" if len(acl) == 1 else "or"), {str(x) for x in acl}
    return "other", {str(acl)}


def _is_acl_tightened(old_acl: Any, new_acl: Any) -> bool:
    if old_acl == new_acl:
        return False
    ok, os_ = _acl_tier(old_acl)
    nk, ns_ = _acl_tier(new_acl)
    return (
        (ok == "wildcard" and nk != "wildcard")
        or (ok != "site_admin" and nk == "site_admin")
        or (ok == "or" and nk in ("or", "single") and ns_ < os_)
        or (ok in ("single", "and") and nk == "and" and os_ < ns_)
    )


def _format_methods(enforced: Sequence[str], rest_enforced: Sequence[str], describe_only: Sequence[str]) -> str:
    eff = sorted(set(enforced) | set(rest_enforced))
    if eff:
        return " / ".join(eff) + " only" + (" (GET describe-only)" if "GET" in describe_only else "")
    return f"Unrestricted (describe-only: {', '.join(sorted(describe_only))})" if describe_only else "Unrestricted (GET/POST)"


def _allowed_methods(ep: Dict[str, Any]) -> Set[str]:
    return (set(ep["enforced_methods"]) | set(ep["rest_enforced_methods"]) or HTTP_VERBS) - set(ep["describe_only_methods"])


def _min_args(params: Sequence[Dict[str, Any]]) -> int:
    return max((i for i, p in enumerate(params, 1) if p["required"]), default=0)


def _format_params(params: Sequence[Dict[str, Any]]) -> str:
    return ", ".join(p["name"] + ("" if p["required"] else "?") for p in params) or "none"


def _payload_fields(spec: Any) -> Set[str]:
    """Flatten a RestResponse mandatory/optional list, nested field groups included, to dotted names."""
    if isinstance(spec, list):
        return {str(x) for x in spec}
    out: Set[str] = set()
    for k, v in (spec or {}).items():
        if isinstance(v, (list, dict)):
            out |= _payload_fields(v) if k == "OR" else {k} | {f"{k}.{f}" for f in _payload_fields(v)}
        else:
            out.add(str(v))
    return out


def _required_groups(mandatory: Any) -> List[Set[str]]:
    """Each group is satisfied by sending any one of its fields."""
    any_of = _payload_fields(mandatory["OR"]) if isinstance(mandatory, dict) and "OR" in mandatory else set()
    return [{f} for f in _payload_fields(mandatory) - any_of] + ([any_of] if any_of else [])


def _openapi_ops(contract: Dict[str, Any]) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Map each OpenAPI path, ignoring the names of its placeholders, to its operations by verb."""
    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for op in contract["openapi_bindings"]:
        out.setdefault(re.sub(r"\{[^}]*\}", "{}", op["path"]), {})[op["method"]] = op
    return out


def _outermost(paths: Set[Tuple[str, ...]]) -> Set[Tuple[str, ...]]:
    return {p for p in paths if not any(p[:i] in paths for i in range(len(p)))}


def _format_body_fields(paths: Set[Tuple[str, ...]]) -> str:
    return ", ".join(sorted(".".join(p).replace(".[]", "[]") or "entire body" for p in paths))


class ContractDiffer:
    def diff(self, base_contract: Dict[str, Any], head_contract: Dict[str, Any], base_label: str = "base", head_label: str = "head") -> Dict[str, Any]:
        b_eps, h_eps = base_contract["endpoints"], head_contract["endpoints"]
        breaking: List[Dict[str, str]] = []
        non_breaking: List[Dict[str, str]] = []

        def rec(bucket: List[Dict[str, str]], ep: str, ca: str, ctype: str, prev: str, curr: str) -> None:
            bucket.append({"endpoint": ep, "controller_action": ca, "change_type": ctype, "previous": prev, "current": curr})

        def inherited(contract: Dict[str, Any], ep: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
            if ep is None or ep["controller"] not in contract["controllers"] or ep["action"] not in contract["inherited_actions"]:
                return None
            return {**contract["inherited_actions"][ep["action"]], "controller": ep["controller"], "acl_defined": False}

        pairs = []
        for key in sorted(set(b_eps) | set(h_eps)):
            b, h = b_eps.get(key), h_eps.get(key)
            pairs.append((key, b or inherited(base_contract, h), h or inherited(head_contract, b)))
        b_inh, h_inh = base_contract["inherited_actions"], head_contract["inherited_actions"]
        pairs += [(f"/{{controller}}/{name}", b_inh.get(name), h_inh.get(name)) for name in sorted(set(b_inh) | set(h_inh))]
        unpaired: Set[str] = set()

        for key, b, h in pairs:
            if b is None or h is None:
                unpaired.add(key)
            if b is not None and h is None:
                rec(breaking, key, f"{b['controller']}::{b['action']}", "Endpoint Removed", "Present", "Removed")
                continue
            if b is None and h is not None:
                rec(non_breaking, key, f"{h['controller']}::{h['action']}", "New Endpoint Added", "Absent", _format_methods(h["enforced_methods"], h["rest_enforced_methods"], h["describe_only_methods"]))
                continue
            assert b is not None and h is not None
            ca = f"{h['controller']}::{h['action']}"

            b_allowed, h_allowed = _allowed_methods(b), _allowed_methods(h)
            prev_m = _format_methods(b["enforced_methods"], b["rest_enforced_methods"], b["describe_only_methods"])
            curr_m = _format_methods(h["enforced_methods"], h["rest_enforced_methods"], h["describe_only_methods"])
            if b_allowed - h_allowed:
                rec(breaking, key, ca, "HTTP Method Restricted", prev_m, curr_m)
            elif h_allowed - b_allowed:
                rec(non_breaking, key, ca, "HTTP Method Relaxed", prev_m, curr_m)

            b_par, h_par = b["parameters"], h["parameters"]
            b_pos, h_pos = ({p["name"]: i for i, p in enumerate(ps)} for ps in (b_par, h_par))
            prev_p, curr_p = _format_params(b_par), _format_params(h_par)
            if _min_args(h_par) > _min_args(b_par):
                rec(breaking, key, ca, "Required Parameter Added", prev_p, curr_p)
            if len(h_par) < len(b_par):
                rec(breaking, key, ca, "Parameter Removed", prev_p, curr_p)
            elif any(h_pos[n] != b_pos[n] for n in b_pos.keys() & h_pos.keys()):
                rec(breaking, key, ca, "Parameter Reordered", prev_p, curr_p)
            elif _min_args(h_par) < _min_args(b_par) or (len(h_par) > len(b_par) and _min_args(h_par) == _min_args(b_par)):
                rec(non_breaking, key, ca, "Optional Parameter / Metadata Updated", prev_p, curr_p)

            b_routes, h_routes = set(b.get("routes", [])), set(h.get("routes", []))
            if b_routes and h_routes and b_routes - h_routes:
                rec(breaking, key, ca, "Endpoint Removed", f"Routes: {', '.join(sorted(b_routes))}", f"Routes: {', '.join(sorted(h_routes))}")

            if b.get("acl_defined", True) and h.get("acl_defined", True) and _is_acl_tightened(b["acl"], h["acl"]):
                rec(breaking, key, ca, "ACL Permission Tightened", json.dumps(b["acl"]), json.dumps(h["acl"]))

        def ca_of(binding: Dict[str, Any]) -> str:
            return f"{binding['resolved_controller']}::{binding['resolved_action']}"

        b_rrs, h_rrs = ({r["endpoint_key"]: r for r in c["rest_response_bindings"] if r["endpoint_key"] not in unpaired | {None}} for c in (base_contract, head_contract))
        for key in sorted(set(b_rrs) | set(h_rrs)):
            if key not in b_rrs:
                rec(non_breaking, key, ca_of(h_rrs[key]), "Optional Parameter / Metadata Updated", "RestResponse: none", f"RestResponse documented ({h_rrs[key]['method'] or 'n/a'})")
                continue
            b_rr, h_rr = b_rrs[key], h_rrs.get(key, {})
            ca = ca_of(b_rr)
            b_req, h_req = _required_groups(b_rr["mandatory"]), _required_groups(h_rr.get("mandatory"))
            b_fields = _payload_fields(b_rr["mandatory"]) | _payload_fields(b_rr["optional"])
            h_fields = _payload_fields(h_rr.get("mandatory")) | _payload_fields(h_rr.get("optional"))
            prev, curr = (f"mandatory={json.dumps(rr['mandatory'])}, optional={json.dumps(rr['optional'])}" if rr else "removed" for rr in (b_rr, h_rr))
            if not all(any(bg <= g for bg in b_req) for g in h_req):
                rec(breaking, key, ca, "Required Parameter Added", prev, curr)
            if b_fields - h_fields:
                rec(breaking, key, ca, "Parameter Removed", f"RestResponse fields: {', '.join(sorted(b_fields - h_fields))}", "removed")
            relaxed = any(g <= h_fields and not any(hg <= g for hg in h_req) for g in b_req)
            if relaxed or h_fields - b_fields - set().union(*h_req):
                rec(non_breaking, key, ca, "Optional Parameter / Metadata Updated", prev, curr)

        def worked(op: Dict[str, Any]) -> bool:
            ep = b_eps.get(op["endpoint_key"]) or b_inh.get(op["resolved_action"])
            return ep is None or op["method"] in _allowed_methods(ep)

        b_ops, h_ops = _openapi_ops(base_contract), _openapi_ops(head_contract)
        for path in sorted(set(b_ops) | set(h_ops)):
            b_by, h_by = b_ops.get(path, {}), h_ops.get(path, {})
            lost, gained = ([op for m, op in sorted(x.items()) if m not in y and op["endpoint_key"] not in unpaired] for x, y in ((b_by, h_by), (h_by, b_by)))
            prev, curr = (f"OpenAPI: {', '.join(sorted(x))} {next(iter(x.values()))['path']}" if x else "OpenAPI: none" for x in (b_by, h_by))
            for m in sorted(b_by.keys() & h_by.keys()):
                op, no_body = h_by[m], {"required": False, "fields": set(), "required_fields": set()}
                if op["endpoint_key"] in unpaired:
                    continue
                key, ca, label = op["endpoint_key"] or path, ca_of(op), f"OpenAPI {m} {op['path']} body"
                b_body, h_body = b_by[m]["request_body"] or no_body, h_by[m]["request_body"] or no_body
                if h_body["required"] and not b_body["required"]:
                    rec(breaking, key, ca, "Required Parameter Added", f"{label}: {'optional' if b_body['fields'] else 'none'}", "required")
                removed = _outermost(b_body["fields"] - h_body["fields"])
                if removed:
                    rec(breaking, key, ca, "Parameter Removed", f"{label}: {_format_body_fields(removed)}", "removed")
                newly_required = {f for f in h_body["required_fields"] - b_body["required_fields"] if f[:-1] in b_body["fields"]}
                if newly_required:
                    rec(breaking, key, ca, "Required Parameter Added", f"{label}: not required", _format_body_fields(newly_required))
                added = _outermost(h_body["fields"] - b_body["fields"]) - newly_required
                if added:
                    rec(non_breaking, key, ca, "Optional Parameter / Metadata Updated", f"{label}: undocumented", _format_body_fields(added))
                relaxed = (b_body["required_fields"] - h_body["required_fields"]) & h_body["fields"]
                if relaxed or (b_body["required"] and not h_body["required"] and h_body["fields"]):
                    rec(non_breaking, key, ca, "Optional Parameter / Metadata Updated", f"{label}: required", f"optional: {_format_body_fields(relaxed or {()})}")
            if not lost and not gained:
                continue
            op = (lost or gained)[0]
            if lost and not h_by:
                bucket, ctype = breaking, "Endpoint Removed"
            elif any(worked(o) for o in lost):
                bucket, ctype = breaking, "HTTP Method Restricted"
            else:
                bucket, ctype = non_breaking, "Optional Parameter / Metadata Updated"
            rec(bucket, op["endpoint_key"] or path, ca_of(op), ctype, prev, curr)

        breaking.sort(key=lambda c: c["endpoint"])
        non_breaking.sort(key=lambda c: c["endpoint"])
        return {"base": base_label, "head": head_label, "breaking_changes": breaking, "non_breaking_changes": non_breaking}


def format_diff_markdown(diff_res: Dict[str, Any], collapsible: bool = False) -> str:
    lines = [f"## API Contract Changes (`{diff_res['base']}..{diff_res['head']}`)", ""]
    breaking, non_breaking = diff_res["breaking_changes"], diff_res["non_breaking_changes"]
    if not breaking and not non_breaking:
        return "\n".join(lines + ["No API contract changes detected.", ""])

    def render_table(rows: Sequence[Dict[str, str]]) -> List[str]:
        return [
            "| Endpoint | Controller::Action | Change Type | Previous | Current |",
            "| --- | --- | --- | --- | --- |",
            *[f"| `{r['endpoint']}` | `{r['controller_action']}` | {r['change_type']} | {r['previous']} | {r['current']} |" for r in rows],
        ]

    if breaking:
        lines += [f"### Breaking Changes (Action Required for SDKs & Automation) ({len(breaking)})", "", *render_table(breaking), ""]
    if non_breaking:
        hdr = f"<details><summary>Non-Breaking Changes ({len(non_breaking)})</summary>" if collapsible else f"### Non-Breaking Changes ({len(non_breaking)})"
        lines += [hdr, "", *render_table(non_breaking), "", *(["</details>", ""] if collapsible else [])]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="contract_tool.py", description="MISP API contract extractor, manifest generator, drift validator, and revision differ.")
    p.add_argument("--repo-root", type=Path, default=DEFAULT_REPO_ROOT)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("extract").add_argument("--output", type=Path, default=None)
    sub.add_parser("generate-manifest").add_argument("--output", type=Path, default=None)

    p_val = sub.add_parser("validate")
    p_val.add_argument("--check-manifest", action="store_true")
    p_val.add_argument("--format", choices=("text", "json", "github"), default="text")

    p_py = sub.add_parser("verify-pymisp")
    p_py.add_argument("--pymisp-path", type=Path, default=None)
    p_py.add_argument("--require-pymisp", action="store_true")
    p_py.add_argument("--advisory", action="store_true")
    p_py.add_argument("--format", choices=("text", "json", "github"), default="text")

    p_diff = sub.add_parser("diff")
    p_diff.add_argument("--base", required=True)
    p_diff.add_argument("--head", default="WORKTREE")
    p_diff.add_argument("--format", choices=("markdown", "json", "github"), default="markdown")
    p_diff.add_argument("--summary-file", type=Path, default=None)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    repo_root = args.repo_root.resolve()
    loader = WorktreeLoader(repo_root)

    if args.command in ("extract", "generate-manifest"):
        manifest = build_manifest(ContractExtractor(loader).extract())
        out_text = serialize_manifest(manifest)
        out_path = args.output or (repo_root / "api_endpoints_manifest.json" if args.command == "generate-manifest" else None)
        if out_path is not None:
            resolved = out_path if out_path.is_absolute() else repo_root / out_path
            resolved.write_text(out_text, encoding="utf-8")
            if args.command == "generate-manifest":
                s = manifest["summary"]
                print(f"Generated {resolved} ({s['total_controllers']} controllers, {s['total_endpoints']} endpoints, {s['strictly_enforced_endpoints']} enforced).")
        else:
            sys.stdout.write(out_text)
        return 0

    if args.command == "validate":
        res = ContractValidator(loader).validate(check_manifest=args.check_manifest)
        s = res["summary"]
        if args.format == "json":
            print(json.dumps(res, indent=2, sort_keys=True))
        elif args.format == "github":
            for err in res["errors"]:
                print(f"::error title=API Contract Drift ({err['layer']})::{err['location']}: {err['message']}")
            print(f"API Contract Validation: {res['error_count']} error(s) across {s['total_controllers']} controllers, {s['total_endpoints']} endpoints.")
        elif res["valid"]:
            print(f"OK: 0 contract errors across {s['total_controllers']} controllers, {s['total_endpoints']} endpoints, {s['openapi_mapped_endpoints']} OpenAPI mappings, {s['rest_response_described_endpoints']} RestResponse entries.")
        else:
            for err in res["errors"]:
                print(f"[{err['layer']}] {err['location']}: {err['message']}")
            print(f"FAILED: {res['error_count']} contract error(s) detected.")
        return 0 if res["valid"] else 1

    if args.command == "verify-pymisp":
        contract = ContractExtractor(loader).extract()
        pymisp_path = args.pymisp_path or (repo_root / "PyMISP")
        if not pymisp_path.is_absolute():
            pymisp_path = repo_root / pymisp_path
        res = PyMispVerifier(build_manifest(contract), rest_resources=contract["routes"]["map_resources"]).verify_path(pymisp_path)
        if args.format == "json":
            print(json.dumps(res, indent=2, sort_keys=True))
        elif res.get("skipped"):
            print(f"SKIPPED PyMISP verification: {res['reason']}")
        else:
            for f in res["findings"]:
                print(f"::warning file={f['file']},line={f['line']}::{f['reason']}" if args.format == "github" else f"{f['file']}:{f['line']} ({f['function']}): {f['reason']}")
            print(f"PyMISP verification checked {res['checked']} request call(s): {len(res['findings'])} violation(s).")
        if res.get("skipped"):
            return 1 if args.require_pymisp else 0
        return 1 if (res["findings"] and not args.advisory) else 0

    if args.command == "diff":
        try:
            base_loader: SourceLoader = GitRevisionLoader(repo_root, args.base)
            head_loader: SourceLoader = loader if args.head.upper() == "WORKTREE" else GitRevisionLoader(repo_root, args.head)
            base_contract, head_contract = ContractExtractor(base_loader).extract(), ContractExtractor(head_loader).extract()
        except (RuntimeError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        diff_res = ContractDiffer().diff(base_contract, head_contract, args.base, args.head)
        if args.format == "json":
            print(json.dumps(diff_res, indent=2, sort_keys=True))
        elif args.format == "github":
            for b in diff_res["breaking_changes"]:
                print(f"::warning title=Breaking API Contract Change::{b['endpoint']} ({b['controller_action']}): {b['change_type']} ({b['previous']} -> {b['current']})")
            md = format_diff_markdown(diff_res, collapsible=True)
            if args.summary_file:
                args.summary_file.parent.mkdir(parents=True, exist_ok=True)
                args.summary_file.write_text(md, encoding="utf-8")
            else:
                sys.stdout.write(md)
        else:
            sys.stdout.write(format_diff_markdown(diff_res, collapsible=False))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
