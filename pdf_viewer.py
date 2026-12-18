"""Recognize the pinch producer and the unmodified PDF viewport send in JS."""
from dataclasses import dataclass
from functools import lru_cache

import tree_sitter_javascript
from tree_sitter import Language, Node, Parser, Query, QueryCursor


JS = Language(tree_sitter_javascript.language())
PHASES = {b"NONE", b"START", b"UPDATE_ZOOM_OUT", b"UPDATE_ZOOM_IN", b"END"}


@lru_cache
def _query(kind):
    return Query(JS, f"({kind}) @node")


def _nodes(root, kind):
    return QueryCursor(_query(kind)).captures(root).get("node", [])


def _children(node):
    return [child for child in node.named_children if child.type != "comment"]


def _field(node, key):
    return node.child_by_field_name(key) if node else None


def _key(node):
    return node.text.strip(b"'\"") if node else None


def _member(node):
    """Return a simple dotted path, ignoring whitespace and comments."""
    if node is None:
        return ()
    if node.type in ("identifier", "this"):
        return (node.text,)
    if node.type == "member_expression":
        head = _member(_field(node, "object"))
        if head:
            return (*head, _field(node, "property").text)
    return ()


def _properties(obj):
    # Do not assume a spread or computed property cannot override a field.
    props = {}
    for pair in _children(obj):
        if pair.type == "shorthand_property_identifier":
            key, value = pair.text, pair
        elif pair.type == "pair" and _field(pair, "key").type in ("property_identifier", "string"):
            key, value = _key(_field(pair, "key")), _field(pair, "value")
        else:
            return {}
        if key in props:
            return {}
        props[key] = value
    return props


def _enum_binding(block, local):
    # TypeScript can emit (function(e){...})(PinchPhase || (PinchPhase = {})).
    fn = block.parent
    params = _field(fn, "parameters")
    if not params or [p.text for p in _children(params)] != [local]:
        return local
    outer = fn.parent
    while outer and outer.type == "parenthesized_expression":
        outer = outer.parent
    if outer and outer.type == "call_expression":
        args = _children(_field(outer, "arguments"))
        if len(args) == 1:
            arg = args[0]
            if arg.type == "binary_expression":
                arg = _field(arg, "left")
            return arg.text
    return local


def _phase_codes(root):
    """Read the actual emitted TypeScript enum or a numeric constant object."""
    groups = {}
    for assign in _nodes(root, "assignment_expression"):
        left, value = _field(assign, "left"), _field(assign, "right")
        # E[E["UPDATE_ZOOM_IN"] = 3] = "UPDATE_ZOOM_IN" or E.UPDATE_ZOOM_IN = 3
        if left.type not in ("subscript_expression", "member_expression"):
            continue
        key = _key(_field(left, "index") or _field(left, "property"))
        if key not in PHASES:
            continue
        block = assign.parent
        while block.type not in ("statement_block", "program"):
            block = block.parent
        enum = _enum_binding(block, _field(left, "object").text)
        groups.setdefault((block.id, enum), []).append((key, value))
    for decl in _nodes(root, "variable_declarator"):
        obj = _field(decl, "value")
        if obj and obj.type == "object" and b"UPDATE_ZOOM_IN" in obj.text:
            groups[decl.id, _field(decl, "name").text] = list(_properties(obj).items())
    for (_, enum), entries in groups.items():
        fields = [(k, v) for k, v in entries if k in PHASES]
        if {k for k, _ in fields} != PHASES:
            continue
        if len(fields) != len(PHASES) or not all(v.type == "number" and v.text.isdigit()
                                                for _, v in fields):
            raise ValueError("Ambiguous PDF pinch phase definitions")
        codes = {k: int(v.text) for k, v in fields}
        if len(set(codes.values())) != len(codes) or max(codes.values()) > 2**31 - 1:
            raise ValueError("Invalid PDF pinch phase values")
        yield enum, codes


def _producer_enums(body):
    """The viewport must still expose the live update phase, including zoom-in."""
    getters = [m for m in _children(body) if m.type == "method_definition"
               and _key(_field(m, "name")) == b"pinchPhase"]
    if len(getters) != 1 or not any(c.type == "get" for c in getters[0].children):
        return
    statements = _children(_field(getters[0], "body"))
    if len(statements) != 1 or statements[0].type != "return_statement":
        return
    values = _children(statements[0])
    source = _member(values[0]) if values else ()
    if len(source) != 2 or source[0] != b"this":
        return
    writes = set()
    for assign in _nodes(body, "assignment_expression"):
        if _member(_field(assign, "left")) != source:
            continue
        rhs = _field(assign, "right")
        if rhs.type == "ternary_expression":
            writes.update(_member(_field(rhs, arm)) for arm in ("consequence", "alternative"))
        else:
            writes.add(_member(rhs))
    for enum in {p[0] for p in writes if len(p) == 2}:
        if all((enum, name) in writes for name in (b"UPDATE_ZOOM_IN", b"UPDATE_ZOOM_OUT", b"END")):
            yield enum


def _plugin_send(path):
    return path in ((b"this", b"plugin_", b"postMessage"), (b"this", b"plugin", b"postMessage"))


def _plain_sender(body, name):
    """Accept an unmodified relay, with or without Chromium's assert()."""
    methods = [m for m in _children(body) if m.type == "method_definition"
               and _key(_field(m, "name")) == name]
    if len(methods) != 1:
        return False
    method = methods[0]
    params = _children(_field(method, "parameters"))
    if len(params) != 1 or params[0].type != "identifier":
        return False
    steps = _children(_field(method, "body"))
    if not steps or len(steps) > 2:
        return False
    for i, step in enumerate(steps):
        if step.type not in ("expression_statement", "return_statement"):
            return False
        calls = _children(step)
        if len(calls) != 1 or calls[0].type != "call_expression":
            return False
        fn = _member(_field(calls[0], "function"))
        args = _children(_field(calls[0], "arguments"))
        if len(args) != 1:
            return False
        if i == len(steps) - 1:
            return _plugin_send(fn) and args[0].text == params[0].text
        if (step.type != "expression_statement" or fn != (b"assert",) or
                _member(args[0]) not in ((b"this", b"plugin_"), (b"this", b"plugin"))):
            return False


def _live_phase(value, method):
    if value.type in ("identifier", "shorthand_property_identifier"):
        bindings = [d for d in _nodes(method, "variable_declarator")
                    if _field(d, "name").text == value.text]
        if (len(bindings) != 1 or bindings[0].parent.child(0).type != "const"
                or bindings[0].end_byte >= value.start_byte
                or bindings[0].parent.parent != _field(method, "body")):
            return False
        value = _field(bindings[0], "value")
    path = _member(value)
    return len(path) == 3 and path[0] == b"this" and path[2] == b"pinchPhase"


def _viewport_fields(root):
    for call in _nodes(root, "call_expression"):
        args = _field(call, "arguments")
        if args.type != "arguments":
            continue
        fields = _children(args)
        if len(fields) != 1 or fields[0].type != "object" or b"pinchVectorX" not in fields[0].text:
            continue
        props = _properties(fields[0])
        required = {b"type", b"zoom", b"pinchPhase", b"pinchVectorX", b"pinchVectorY"}
        if not required <= props.keys() or props[b"type"].text not in (b'"viewport"', b"'viewport'"):
            continue
        method = call.parent
        while method and method.type != "method_definition":
            method = method.parent
        if not method or method.parent.type != "class_body":
            continue
        fn = _member(_field(call, "function"))
        relay = len(fn) == 2 and fn[0] == b"this" and _plain_sender(method.parent, fn[1])
        if not relay and not _plugin_send(fn):
            raise ValueError("PDF message relay changed or already patched")
        phase = props[b"pinchPhase"]
        if not _live_phase(phase, method):
            raise ValueError("Viewport pinchPhase is already mapped or no longer forwarded as-is")
        yield phase


@dataclass(frozen=True)
class Viewer:
    resource_id: int
    script: bytes
    phase: Node
    zoom_in: int
    end: int

    def rewrite(self):
        # Rewrite the outgoing field only. Read a direct getter just once.
        field = self.phase
        prefix = b"pinchPhase:" if field.type == "shorthand_property_identifier" else b""
        mapping = f"(p=>p==={self.zoom_in}?{self.end}:p)".encode()
        replacement = prefix + mapping + b"(" + field.text + b")"
        result = self.script[:field.start_byte] + replacement + self.script[field.end_byte:]
        if Parser(JS).parse(result).root_node.has_error:
            raise ValueError("Patched viewer failed JavaScript syntax validation")
        return result


def find_viewer(scripts):
    """Scan all candidate resources, including split controller/viewport modules."""
    definitions, producers, fields = [], [], []
    parser = Parser(JS)
    for rid, raw in scripts:
        if b"UPDATE_ZOOM_IN" not in raw and b"pinchVectorX" not in raw:
            continue
        root = parser.parse(raw).root_node
        if root.has_error:
            raise ValueError(f"Cannot parse candidate JavaScript resource {rid}")
        if b"UPDATE_ZOOM_IN" in raw:
            definitions.extend(_phase_codes(root))
            for body in _nodes(root, "class_body"):
                producers.extend(_producer_enums(body))
        if b"pinchVectorX" in raw:
            fields.extend((rid, raw, phase) for phase in _viewport_fields(root))
    if len(fields) != 1 or len(producers) != 1 or len(definitions) != 1:
        raise ValueError("Expected exactly one PDF zoom path. Found "
                         f"{len(fields)} sends, {len(producers)} producers, "
                         f"{len(definitions)} phase definitions. No changes made.")
    enum, codes = definitions[0]
    if producers[0] != enum:
        raise ValueError("Viewport uses a different pinch phase enum")
    return Viewer(*fields[0], codes[b"UPDATE_ZOOM_IN"], codes[b"END"])
