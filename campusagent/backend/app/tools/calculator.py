"""Arithmetic evaluator. NOT a Python sandbox, and deliberately not named like one.

What the use case actually needs is arithmetic over numbers the agent has
already retrieved: "is 6.2 >= 6.5", "84 - 85". That is a tiny, closed language,
and a closed language can be made genuinely safe by allow-listing the AST.

Why not the obvious alternatives:

  eval(expr, {"__builtins__": {}})
      Still escapable. With no builtins at all you can reach the interpreter
      through any literal's type:
          ().__class__.__bases__[0].__subclasses__()
      walks to every loaded class, including subprocess.Popen. Emptying
      __builtins__ removes the front door and leaves the window open.

  RestrictedPython
      Better, still escapable, and worse in one specific way: it FEELS safe.
      A half-secure sandbox invites you to widen its inputs.

  Docker / E2B per execution
      The correct answer for general Python. Deferred until a task provably
      needs more than arithmetic — and if that day comes, this tool is not
      extended, a differently-named one is added.

The security here is that the language is closed, not that dangerous things are
blocked. Nothing outside the allow-list can be expressed at all.
"""

from __future__ import annotations

import ast
import math
import operator
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, Field

from app.tools.base import ToolResult
from app.tools.registry import registry

# Node types the grammar permits. Anything absent cannot be expressed:
# no Name (so no variables or attribute walks), no Attribute, no Subscript,
# no comprehension, no lambda, no import, no assignment, no f-string.
_ALLOWED_NODES = (
    ast.Expression,
    ast.BinOp, ast.UnaryOp, ast.Compare, ast.BoolOp, ast.Constant,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow,
    ast.USub, ast.UAdd, ast.Not,
    ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq,
    ast.And, ast.Or,
    ast.Call, ast.Load,
    # Name is permitted ONLY so a call can name its callee (`abs(x)` parses the
    # callee as a Name). Every Name is then checked against _ALLOWED_FUNCTIONS
    # below, so variables (`x + 1`) and namespace access (`globals()`) are
    # still rejected — the identifier simply is not in the allow-list.
    ast.Name,
)

# The only callables reachable. Each takes numbers and returns a number.
_ALLOWED_FUNCTIONS: dict[str, Callable[..., Any]] = {
    "abs": abs, "min": min, "max": max, "round": round, "sum": sum,
    "floor": math.floor, "ceil": math.ceil, "sqrt": math.sqrt,
}

MAX_EXPRESSION_LENGTH = 200
# 2 ** 10_000_000 is a one-line memory exhaustion. The AST cannot see intent,
# so the exponent is bounded structurally.
MAX_EXPONENT = 100
# The literal-exponent bound alone is NOT enough: exponents multiply when
# powers nest, so ((9**99)**99)**99 has three "safe" exponents and a
# 3-million-bit result (M-01 / P0-1). What actually has to be bounded is the
# size of every intermediate integer, and it must be checked BEFORE the
# operation runs: big-int multiplication holds the GIL inside one C call, so
# the executor's timeout cannot pre-empt it once it has started.
# 3322 bits is about 1000 decimal digits. That is far beyond any campus
# arithmetic, and comfortably under CPython's 4300-digit int->str limit, which
# would otherwise raise when the result is rendered or persisted.
MAX_RESULT_BITS = 3322


class CalculatorArgs(BaseModel):
    expression: str = Field(
        max_length=MAX_EXPRESSION_LENGTH,
        description="A single arithmetic or comparison expression, e.g. '7.4 - 6.5' or '7.4 >= 6.5'.",
    )


class UnsafeExpression(ValueError):
    """The expression is outside the permitted grammar."""


def _validate(node: ast.AST) -> None:
    """Walk the tree and reject anything not explicitly permitted.

    Allow-list, never deny-list. A deny-list is a bet that you enumerated every
    dangerous construct; an allow-list is a statement about what the language
    contains. Only one of those survives a construct you did not think of.
    """
    for child in ast.walk(node):
        if not isinstance(child, _ALLOWED_NODES):
            raise UnsafeExpression(f"{type(child).__name__} is not allowed in an expression")

        # The rule that keeps Name safe: an identifier may only ever be one of
        # the allow-listed functions. Nothing else in this grammar has a name,
        # so `x`, `globals`, `__import__` and friends all fail here.
        if isinstance(child, ast.Name) and child.id not in _ALLOWED_FUNCTIONS:
            raise UnsafeExpression(
                f"unknown identifier {child.id!r}; expressions may only reference "
                f"the functions {', '.join(sorted(_ALLOWED_FUNCTIONS))}"
            )

        if isinstance(child, ast.Call):
            # func must be a bare name from the allow-list. This is what blocks
            # `().__class__...` — the callee is an Attribute, not a Name, and
            # ast.Attribute is not in _ALLOWED_NODES anyway.
            if not isinstance(child.func, ast.Name):
                raise UnsafeExpression("only direct calls to allowed functions are permitted")
            if child.func.id not in _ALLOWED_FUNCTIONS:
                raise UnsafeExpression(
                    f"unknown function {child.func.id!r}; allowed: {', '.join(sorted(_ALLOWED_FUNCTIONS))}"
                )
            if child.keywords:
                raise UnsafeExpression("keyword arguments are not permitted")

        if isinstance(child, ast.Constant) and not isinstance(child.value, (int, float, bool)):
            raise UnsafeExpression("only numeric literals are permitted")

        if isinstance(child, ast.BinOp) and isinstance(child.op, ast.Pow):
            exponent = _literal_number(child.right)
            if exponent is None:
                raise UnsafeExpression("exponent must be a numeric literal")
            if abs(exponent) > MAX_EXPONENT:
                raise UnsafeExpression(f"exponent above {MAX_EXPONENT} is not permitted")


def _literal_number(node: ast.AST) -> int | float | None:
    """A numeric literal, optionally negated (`-1` parses as UnaryOp(USub, 1))."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        inner = _literal_number(node.operand)
        if inner is None:
            return None
        return -inner if isinstance(node.op, ast.USub) else inner
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) \
            and not isinstance(node.value, bool):
        return node.value
    return None


Number = int | float | bool

_BINARY: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: operator.pow,
}
_COMPARE: dict[type[ast.cmpop], Callable[[Any, Any], Any]] = {
    ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt,
    ast.GtE: operator.ge, ast.Eq: operator.eq, ast.NotEq: operator.ne,
}


def _too_big() -> UnsafeExpression:
    return UnsafeExpression(
        f"result would exceed {MAX_RESULT_BITS} bits (about 1000 digits); "
        "this tool is for everyday arithmetic"
    )


def _check_binop_size(op: ast.operator, left: Number, right: Number) -> None:
    """Predict the size of an integer result and refuse it before computing.

    Only integer results can grow without bound; float operations overflow to
    inf or raise OverflowError instead, and the finiteness check catches those.
    Upper bounds used (b(x) = bit_length):
      a * b   -> b(a) + b(b)
      a ** n  -> b(a) * n          (n is a literal, already bounded by _validate)
      a + b   -> max(b(a), b(b)) + 1, which only grows if an input is already
                 near the limit, and every input was already checked.
    """
    if isinstance(left, float) or isinstance(right, float):
        return
    if isinstance(op, ast.Mult):
        if int(left).bit_length() + int(right).bit_length() > MAX_RESULT_BITS:
            raise _too_big()
    elif isinstance(op, ast.Pow) and right > 0:
        if int(left).bit_length() * int(right) > MAX_RESULT_BITS:
            raise _too_big()


def _eval(node: ast.AST) -> Number:
    """Evaluate a tree that _validate has already accepted.

    An explicit interpreter instead of eval(): every operation passes through
    here, which is what makes the size checks possible at all. eval() runs the
    whole expression as one opaque call, so nothing can be checked between the
    steps of a nested power.
    """
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant):
        value = node.value  # _validate admits only int/float/bool constants
        if not isinstance(value, (int, float)):
            raise UnsafeExpression("only numeric literals are permitted")
        return value
    if isinstance(node, ast.UnaryOp):
        operand = _eval(node.operand)
        if isinstance(node.op, ast.USub):
            return -operand
        if isinstance(node.op, ast.UAdd):
            return +operand
        return not operand  # ast.Not
    if isinstance(node, ast.BinOp):
        left, right = _eval(node.left), _eval(node.right)
        _check_binop_size(node.op, left, right)
        result: Number = _BINARY[type(node.op)](left, right)
        return result
    if isinstance(node, ast.BoolOp):
        # Python semantics: short-circuit, and return the deciding operand.
        decided: Number = False
        for operand_node in node.values:
            decided = _eval(operand_node)
            if isinstance(node.op, ast.And) and not decided:
                return decided
            if isinstance(node.op, ast.Or) and decided:
                return decided
        return decided
    if isinstance(node, ast.Compare):
        # Chained comparisons: 1 < 2 < 3 means (1 < 2) and (2 < 3).
        left = _eval(node.left)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = _eval(comparator)
            if not _COMPARE[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.Call):
        # _validate guarantees func is an allow-listed Name with no keywords.
        if not isinstance(node.func, ast.Name):
            raise UnsafeExpression("only direct calls to allowed functions are permitted")
        func = _ALLOWED_FUNCTIONS[node.func.id]
        args = [_eval(arg) for arg in node.args]
        called: Number = func(*args)
        return called
    raise UnsafeExpression(f"{type(node).__name__} is not allowed in an expression")


def evaluate(expression: str) -> float | int | bool:
    """Parse, validate, evaluate. Raises UnsafeExpression or ValueError."""
    if len(expression) > MAX_EXPRESSION_LENGTH:
        raise UnsafeExpression(f"expression exceeds {MAX_EXPRESSION_LENGTH} characters")

    try:
        tree = ast.parse(expression.strip(), mode="eval")
    except SyntaxError as e:
        raise ValueError(f"could not parse expression: {e.msg}") from e

    _validate(tree)
    result = _eval(tree)

    # The result is persisted to a JSONB column and rendered to the model.
    # complex ((-8) ** 0.5), inf and nan survive Python arithmetic without
    # raising, but Postgres rejects Infinity/NaN in JSONB and json cannot encode
    # complex, so they would crash the run at persistence time. Fail here instead.
    if isinstance(result, complex):
        raise ValueError("the result is a complex number, which this tool does not support")
    if isinstance(result, float) and not math.isfinite(result):
        raise ValueError("the result is not a finite number (overflow)")
    return result


@registry.register(
    description=(
        "Evaluate one arithmetic or comparison expression and return the result. "
        "Use this whenever a number must be computed or compared: differences, "
        "percentages, thresholds, or eligibility checks. Accepts arithmetic and "
        "comparison operators and the functions abs, min, max, round, sum, floor, "
        "ceil, sqrt. Examples: '7.4 - 6.5', '7.4 >= 6.5'. It cannot look anything "
        "up, so you must already know the numbers."
    ),
    timeout_s=5.0,
)
def calculator(args: CalculatorArgs) -> ToolResult:
    try:
        value = evaluate(args.expression)
    except UnsafeExpression as e:
        return ToolResult.failure(f"Expression rejected: {e}")
    except ZeroDivisionError:
        return ToolResult.failure("Division by zero.")
    except (ValueError, OverflowError, TypeError) as e:
        return ToolResult.failure(f"Could not evaluate {args.expression!r}: {e}")
    return ToolResult.success(value, expression=args.expression)
