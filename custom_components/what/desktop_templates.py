"""Render widget expressions using only state and attributes shared with this PC."""
from functools import lru_cache
import hashlib
import json
import math
import re

from jinja2 import Environment, TemplateError, nodes
from homeassistant.helpers.template import Template

from .desktop_controls import DesktopError

ENTITY = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")
HELPERS = {"states": 1, "is_state": 2, "state_attr": 2, "is_state_attr": 3, "has_value": 1,
           "what_is_number": 1}
FILTERS = {"float", "int", "round", "abs", "lower", "upper", "title", "trim", "default", "bool", "string"}
ARITHMETIC = (nodes.Add, nodes.Sub, nodes.Mul, nodes.Div, nodes.Mod, nodes.Neg, nodes.Pos)
ALLOWED = (nodes.Template, nodes.Output, nodes.TemplateData, nodes.Const, nodes.Call, nodes.Filter,
           nodes.If, nodes.CondExpr, nodes.And, nodes.Or, nodes.Not, nodes.Compare, nodes.Operand,
           nodes.Concat, *ARITHMETIC)


def is_template(value):
    return isinstance(value, str) and any(marker in value for marker in ("{{", "{%", "{#"))


def template_key(source):
    return "template:" + hashlib.sha256(source.encode("utf-8", errors="replace")).hexdigest()


def numeric_expression(node):
    return (isinstance(node, nodes.Const) and type(node.value) in (int, float)
            or isinstance(node, nodes.Filter) and node.name in {"float", "int"}
            or isinstance(node, ARITHMETIC))


def numeric_literal(node):
    """Jinja parses a signed number as a unary operator over a constant."""
    negative = isinstance(node, nodes.Neg)
    if isinstance(node, (nodes.Neg, nodes.Pos)):
        node = node.node
    if isinstance(node, nodes.Const) and type(node.value) in (int, float):
        return -node.value if negative else node.value
    return None


def validate_filter(node):
    if node.name not in FILTERS or node.kwargs or node.dyn_args or node.dyn_kwargs:
        raise DesktopError("Unsupported template filter or filter arguments.")
    args = node.args
    if args and node.name in ("round", "float", "int"):
        value = numeric_literal(args[0])
        if node.name == "round":
            if type(value) is not int or abs(value) > 12:
                raise DesktopError("Round precision must be between -12 and 12.")
        elif len(args) != 1 or value is None:
            raise DesktopError("Use a numeric default for float and int.")
        args = args[1:]
    if any(not isinstance(arg, nodes.Const) for arg in args):
        raise DesktopError("Unsupported template filter or filter arguments.")


@lru_cache(maxsize=256)
def dependencies(source):
    """Check the entire expression, including branches that are currently inactive."""
    if not is_template(source) or len(source) > 1024:
        raise DesktopError("Use a widget template of at most 1024 characters.")
    entities = set()
    try:
        tree = Environment().parse(source)
        descendants = list(tree.find_all(nodes.Node))
        if len(descendants) > 128:
            raise DesktopError("The widget template is too complex.")
        callees = {id(n.node) for n in descendants if isinstance(n, nodes.Call)}
        for node in descendants:
            if isinstance(node, nodes.Name):
                if id(node) not in callees or node.name not in HELPERS:
                    raise DesktopError("Use states(), is_state(), state_attr(), is_state_attr(), has_value() or what_is_number().")
            elif not isinstance(node, ALLOWED):
                raise DesktopError("This Jinja operation is unavailable in widget templates.")
            if isinstance(node, nodes.Call):
                if (not isinstance(node.node, nodes.Name) or node.node.name not in HELPERS
                        or len(node.args) != HELPERS[node.node.name] or node.kwargs or node.dyn_args or node.dyn_kwargs
                        or not isinstance(node.args[0], nodes.Const) or not isinstance(node.args[0].value, str)
                        or not ENTITY.fullmatch(node.args[0].value)):
                    raise DesktopError("Use a literal shared entity ID in each state lookup.")
                entities.add(node.args[0].value)
            if isinstance(node, nodes.Filter):
                validate_filter(node)
            if isinstance(node, ARITHMETIC) and not all(numeric_expression(arg) for arg in node.iter_child_nodes()):
                raise DesktopError("Convert sensor values with float or int before doing arithmetic.")
        if len(entities) > 16:
            raise DesktopError("Use at most 16 entities in one widget template.")
    except (TemplateError, RecursionError, ValueError) as err:
        if isinstance(err, DesktopError):
            raise
        raise DesktopError("Invalid Jinja syntax in widget template.") from err
    return tuple(sorted(entities))


def render(catalog, source):
    rows = {entity: catalog.row({"entity_id": entity}) for entity in dependencies(source)}

    def state_attr(entity, attribute):
        row = rows[entity]
        if attribute == "friendly_name":
            return row["name"]
        if attribute == "unit_of_measurement":
            return row["unit"] or None
        if attribute == "icon":
            return row["icon"] or None
        return row["attributes"].get(attribute)

    def numeric_state(entity):
        # Equivalent to is_number(states('...')) for a literal, shared entity.
        # Never resolve an entity outside the rows authorised above.
        try:
            return math.isfinite(float(rows[entity]["state"]))
        except (TypeError, ValueError, OverflowError):
            return False

    variables = {
        "what_is_number": numeric_state,
        "states": lambda entity: rows[entity]["state"],
        "is_state": lambda entity, value: rows[entity]["state"] == value,
        "has_value": lambda entity: rows[entity]["state"] not in ("unknown", "unavailable"),
        "state_attr": state_attr,
        "is_state_attr": lambda entity, attr, value: state_attr(entity, attr) == value,
    }
    try:
        result = Template(source, catalog.hass).async_render(variables, parse_result=False, limited=True)
    except Exception as err:
        raise DesktopError("Cannot render widget template. Check its values and filters.") from err
    if len(result) > 1024:
        raise DesktopError("Rendered widget text exceeds 1024 characters.")
    return result


def action_values(catalog, fields, data, expressions):
    if not isinstance(expressions, dict) or not isinstance(data, dict):
        raise DesktopError("Invalid action templates.")
    if len(expressions) > 16:
        raise DesktopError("Use at most 16 action templates.")
    specs = {field["name"]: field for field in fields}
    resolved = dict(data)
    for key, source in expressions.items():
        spec = specs.get(key)
        if (key in data or not spec or spec.get("secret") or spec.get("sensitive") or not is_template(source)
                or re.search(r"password|passcode|token|secret|(?:^|_)(?:pin|code)(?:$|_)", key, re.I)):
            raise DesktopError("Choose a non-secret action value for this template.")
        value = render(catalog, source)
        try:
            if spec["type"] == "number":
                value = float(value)
                if not math.isfinite(value):
                    raise ValueError
                if value.is_integer():
                    value = int(value)
            elif spec["type"] == "boolean":
                value = {"true": True, "false": False}[value.lower()]
            elif spec["type"] == "color":
                value = json.loads(value)
        except (ValueError, KeyError) as err:
            raise DesktopError("Invalid rendered action value for " + key + ".") from err
        resolved[key] = value
    return resolved
