import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from pypdf.generic import ArrayObject, DictionaryObject, NumberObject, PdfObject, StreamObject

from nvert.services.pdf.entries import resolved_get

# Bounds on untrusted function definitions and their evaluation.
MAX_INPUTS: Final[int] = 4
MAX_OUTPUTS: Final[int] = 32
MAX_SAMPLES: Final[int] = 1 << 20
MAX_STITCHED: Final[int] = 64
MAX_DEPTH: Final[int] = 8
MAX_PROGRAM_BYTES: Final[int] = 64 * 1024
MAX_PROCEDURE_DEPTH: Final[int] = 64
MAX_STACK: Final[int] = 100
MIN_INTEGER: Final[int] = -(1 << 31)
MAX_INTEGER: Final[int] = (1 << 31) - 1
_BITS: Final[frozenset[int]] = frozenset({1, 2, 4, 8, 12, 16, 24, 32})
_TOKEN: Final[re.Pattern[bytes]] = re.compile(rb"[{}]|[^\s{}()<>\[\]/%]+")
_NUMBER: Final[re.Pattern[bytes]] = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)")

type Number = float | int | bool
type Program = list[Program | float | int | bool | str]
type StreamReader = Callable[[StreamObject], bytes]


class FunctionError(ValueError):
    """Report a function definition or evaluation that is not supported."""


def _finite_number(value: object, name: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise FunctionError(f"function {name} is invalid")
    try:
        number = float(value)
    except (OverflowError, ValueError) as error:
        raise FunctionError(f"function {name} is invalid") from error
    if not math.isfinite(number):
        raise FunctionError(f"function {name} is invalid")
    return number


def _function_kind(value: object) -> int:
    if not isinstance(value, NumberObject):
        raise FunctionError("function type is invalid")
    return int(value)


def _numbers(value: object, name: str, count: int | None = None) -> list[float]:
    resolved = value.get_object() if isinstance(value, PdfObject) else value
    if not isinstance(resolved, ArrayObject) or (count is not None and len(resolved) != count):
        raise FunctionError(f"function {name} is invalid")
    return [_finite_number(item.get_object(), name) for item in resolved]


def _integers(value: object, name: str, count: int) -> list[int]:
    resolved = value.get_object() if isinstance(value, PdfObject) else value
    if not isinstance(resolved, ArrayObject) or len(resolved) != count:
        raise FunctionError(f"function {name} is invalid")
    numbers = [item.get_object() for item in resolved]
    if any(not isinstance(item, int) or isinstance(item, bool) for item in numbers):
        raise FunctionError(f"function {name} must contain integers")
    return [int(item) for item in numbers]


def _pairs(values: list[float], name: str) -> list[tuple[float, float]]:
    if len(values) % 2 or not values:
        raise FunctionError(f"function {name} is invalid")
    pairs = [(values[index], values[index + 1]) for index in range(0, len(values), 2)]
    if any(low > high for low, high in pairs):
        raise FunctionError(f"function {name} is invalid")
    return pairs


def _mapping(
    function: DictionaryObject, key: str, default: list[tuple[float, float]]
) -> list[tuple[float, float]]:
    """Read an optional array of value pairs; a pair may run downward."""
    if key not in function:
        return default
    values = _numbers(function[key], key[1:], 2 * len(default))
    return [(values[index], values[index + 1]) for index in range(0, len(values), 2)]


def _clip(value: float, bounds: tuple[float, float]) -> float:
    return min(max(value, bounds[0]), bounds[1])


def _interpolate(value: float, source: tuple[float, float], target: tuple[float, float]) -> float:
    span = source[1] - source[0]
    if span == 0:
        return target[0]
    if not math.isfinite(span):
        raise FunctionError("function interpolation span is not finite")
    return target[0] + (value - source[0]) * (target[1] - target[0]) / span


@dataclass(frozen=True, slots=True)
class PdfFunction:
    """A parsed PDF function with clipped inputs and optional clipped outputs."""

    domain: tuple[tuple[float, float], ...]
    range: tuple[tuple[float, float], ...] | None
    outputs: int
    _evaluate: Callable[[list[float]], list[float]]

    @property
    def inputs(self) -> int:
        """Return the number of input values."""
        return len(self.domain)

    def __call__(self, values: Sequence[float]) -> tuple[float, ...]:
        """Evaluate the function at clipped inputs."""
        if len(values) != self.inputs:
            raise FunctionError("function input count differs")
        clipped = [
            _clip(_finite_number(value, "input"), bounds)
            for value, bounds in zip(values, self.domain, strict=True)
        ]
        result = self._evaluate(clipped)
        if len(result) != self.outputs or not all(math.isfinite(item) for item in result):
            raise FunctionError("function output is invalid")
        if self.range is not None:
            result = [
                _clip(value, bounds) for value, bounds in zip(result, self.range, strict=True)
            ]
        return tuple(result)


def parse_function(value: PdfObject, read: StreamReader, depth: int = 0) -> PdfFunction:
    """Parse a function dictionary or stream of type 0, 2, 3, or 4."""
    if depth > MAX_DEPTH:
        raise FunctionError("function nesting is too deep")
    function = value.get_object()
    if not isinstance(function, DictionaryObject):
        raise FunctionError("function is not a dictionary or stream")
    kind = _function_kind(resolved_get(function, "/FunctionType"))
    domain = tuple(_pairs(_numbers(resolved_get(function, "/Domain"), "Domain"), "Domain"))
    bounds = (
        tuple(_pairs(_numbers(resolved_get(function, "/Range"), "Range"), "Range"))
        if "/Range" in function
        else None
    )
    if not 1 <= len(domain) <= MAX_INPUTS:
        raise FunctionError("function input count is unsupported")
    if kind == 0:
        return _sampled(function, domain, bounds, read)
    if kind == 2:  # noqa: PLR2004 - exponential function type
        return _exponential(function, domain, bounds)
    if kind == 3:  # noqa: PLR2004 - stitching function type
        return _stitching(function, domain, bounds, read, depth)
    if kind == 4:  # noqa: PLR2004 - PostScript calculator function type
        return _calculator(function, domain, bounds, read)
    raise FunctionError("function type is unsupported")


def _require_range(
    bounds: tuple[tuple[float, float], ...] | None,
) -> tuple[tuple[float, float], ...]:
    if bounds is None or not 1 <= len(bounds) <= MAX_OUTPUTS:
        raise FunctionError("function Range is required")
    return bounds


def _sampled(
    function: DictionaryObject,
    domain: tuple[tuple[float, float], ...],
    bounds: tuple[tuple[float, float], ...] | None,
    read: StreamReader,
) -> PdfFunction:
    if not isinstance(function, StreamObject):
        raise FunctionError("sampled function is not a stream")
    outputs = _require_range(bounds)
    sizes = _integers(resolved_get(function, "/Size"), "Size", len(domain))
    bits = resolved_get(function, "/BitsPerSample")
    order = resolved_get(function, "/Order", 1)
    if (
        not isinstance(bits, int)
        or isinstance(bits, bool)
        or bits not in _BITS
        or any(size < 1 for size in sizes)
        or not isinstance(order, int)
        or isinstance(order, bool)
        or order != 1
    ):
        raise FunctionError("sampled function is unsupported")
    count = math.prod(sizes) * len(outputs)
    if count > MAX_SAMPLES:
        raise FunctionError("sampled function is too large")
    encode = _mapping(function, "/Encode", [(0.0, float(size - 1)) for size in sizes])
    decode = _mapping(function, "/Decode", list(outputs))
    samples = _unpack(read(function), int(bits), count)
    maximum = float((1 << int(bits)) - 1)

    def evaluate(values: list[float]) -> list[float]:
        positions = [
            _clip(_interpolate(value, bounds_in, code), (0.0, float(size - 1)))
            for value, bounds_in, code, size in zip(values, domain, encode, sizes, strict=True)
        ]
        result = []
        for output in range(len(outputs)):
            sample = _multilinear(samples, sizes, positions, output, len(outputs))
            result.append(_interpolate(sample, (0.0, maximum), decode[output]))
        return result

    return PdfFunction(domain, outputs, len(outputs), evaluate)


def _unpack(data: bytes, bits: int, count: int) -> list[int]:
    if len(data) * 8 < count * bits:
        raise FunctionError("sampled function data is too short")
    if bits % 8 == 0:
        width = bits // 8
        return [int.from_bytes(data[i * width : (i + 1) * width], "big") for i in range(count)]
    mask = (1 << bits) - 1
    samples = []
    for index in range(count):
        start_bit = index * bits
        end_bit = start_bit + bits
        start_byte = start_bit // 8
        end_byte = (end_bit + 7) // 8
        word = int.from_bytes(data[start_byte:end_byte], "big")
        samples.append((word >> (8 * end_byte - end_bit)) & mask)
    return samples


def _multilinear(
    samples: list[int], sizes: list[int], positions: list[float], output: int, outputs: int
) -> float:
    """Interpolate one output linearly in every input dimension."""
    lower = [
        min(math.floor(position), size - 1) for position, size in zip(positions, sizes, strict=True)
    ]
    total = 0.0
    for corner in range(1 << len(sizes)):
        weight = 1.0
        index = 0
        stride = 1
        for dimension, (position, size) in enumerate(zip(positions, sizes, strict=True)):
            upper = corner >> dimension & 1
            base = lower[dimension]
            fraction = position - base
            coordinate = min(base + upper, size - 1)
            weight *= fraction if upper else 1 - fraction
            index += coordinate * stride
            stride *= size
        if weight:
            total += weight * samples[index * outputs + output]
    return total


def _exponential(
    function: DictionaryObject,
    domain: tuple[tuple[float, float], ...],
    bounds: tuple[tuple[float, float], ...] | None,
) -> PdfFunction:
    if len(domain) != 1:
        raise FunctionError("exponential function must have one input")
    first = _numbers(function["/C0"], "C0") if "/C0" in function else [0.0]
    last = _numbers(function["/C1"], "C1") if "/C1" in function else [1.0]
    exponent = resolved_get(function, "/N")
    if len(first) != len(last) or not 1 <= len(first) <= MAX_OUTPUTS:
        raise FunctionError("exponential function is invalid")
    power = _finite_number(exponent, "exponent")
    low, high = domain[0]
    if (not power.is_integer() and low < 0) or (power < 0 and low <= 0 <= high):
        raise FunctionError("exponential function domain is invalid")

    def evaluate(values: list[float]) -> list[float]:
        try:
            factor = values[0] ** power
        except OverflowError as error:
            raise FunctionError("exponential function result is not finite") from error
        return [start + factor * (end - start) for start, end in zip(first, last, strict=True)]

    return PdfFunction(domain, bounds, len(first), evaluate)


def _stitching(
    function: DictionaryObject,
    domain: tuple[tuple[float, float], ...],
    bounds: tuple[tuple[float, float], ...] | None,
    read: StreamReader,
    depth: int,
) -> PdfFunction:
    parts = resolved_get(function, "/Functions")
    if (
        len(domain) != 1
        or not isinstance(parts, ArrayObject)
        or not 1 <= len(parts) <= MAX_STITCHED
    ):
        raise FunctionError("stitching function is invalid")
    functions = [parse_function(part, read, depth + 1) for part in parts]
    limits = _numbers(resolved_get(function, "/Bounds"), "Bounds", len(functions) - 1)
    encode = _numbers(resolved_get(function, "/Encode"), "Encode", 2 * len(functions))
    low, high = domain[0]
    edges = [low, *limits, high]
    if any(edges[index] > edges[index + 1] for index in range(len(edges) - 1)):
        raise FunctionError("stitching function Bounds are invalid")
    outputs = functions[0].outputs
    if any(part.inputs != 1 or part.outputs != outputs for part in functions):
        raise FunctionError("stitching function parts differ")

    def evaluate(values: list[float]) -> list[float]:
        value = values[0]
        index = next((i for i, limit in enumerate(limits) if value < limit), len(functions) - 1)
        start, end = edges[index], edges[index + 1]
        encoded = _interpolate(value, (start, end), (encode[2 * index], encode[2 * index + 1]))
        return list(functions[index]([encoded]))

    return PdfFunction(domain, bounds, outputs, evaluate)


def _calculator(
    function: DictionaryObject,
    domain: tuple[tuple[float, float], ...],
    bounds: tuple[tuple[float, float], ...] | None,
    read: StreamReader,
) -> PdfFunction:
    if not isinstance(function, StreamObject):
        raise FunctionError("calculator function is not a stream")
    outputs = _require_range(bounds)
    program = parse_program(read(function))

    def evaluate(values: list[float]) -> list[float]:
        stack: list[Number] = list(values)
        try:
            _run(program, stack)
        except (OverflowError, RecursionError) as error:
            raise FunctionError("calculator numeric or nesting limit exceeded") from error
        if len(stack) != len(outputs) or any(isinstance(item, bool) for item in stack):
            raise FunctionError("calculator result is invalid")
        return [float(item) for item in stack]

    return PdfFunction(domain, outputs, len(outputs), evaluate)


def _atom(token: bytes) -> float | int | bool | str:
    """Return a number, boolean, or operator name of one program token."""
    if _NUMBER.fullmatch(token):
        text = token.decode("ascii")
        try:
            number = float(text) if "." in text else int(text)
        except (OverflowError, ValueError) as error:
            raise FunctionError("calculator number is out of range") from error
        return _bounded_integer(number) if isinstance(number, int) else number
    if token in (b"true", b"false"):
        return token == b"true"
    name = token.decode("ascii", "replace")
    if name not in _OPERATORS and name not in _CONDITIONALS:
        raise FunctionError("calculator operator is unsupported")
    return name


def parse_program(data: bytes) -> Program:
    """Parse a PostScript calculator program into nested procedures."""
    if len(data) > MAX_PROGRAM_BYTES:
        raise FunctionError("calculator program is too large")
    tokens = _TOKEN.findall(data)
    if b"".join(tokens) != re.sub(rb"\s+", b"", data):
        raise FunctionError("calculator program has unsupported syntax")
    stack: list[Program] = [[]]
    for token in tokens:
        if token == b"{":
            _start_procedure(stack)
        elif token == b"}" and len(stack) > 1:
            done = stack.pop()
            stack[-1].append(done)
        elif token == b"}":
            raise FunctionError("calculator program is unbalanced")
        else:
            stack[-1].append(_atom(token))
    if len(stack) != 1 or len(stack[0]) != 1 or not isinstance(stack[0][0], list):
        raise FunctionError("calculator program must be one procedure")
    return stack[0][0]


def _start_procedure(stack: list[Program]) -> None:
    if len(stack) >= MAX_PROCEDURE_DEPTH:
        raise FunctionError("calculator procedure nesting is too deep")
    stack.append([])


def _pop(stack: list[Number], count: int) -> list[Number]:
    if len(stack) < count:
        raise FunctionError("calculator stack underflow")
    values = stack[-count:] if count else []
    del stack[len(stack) - count :]
    return values


def _real(value: Number) -> float:
    if isinstance(value, bool):
        raise FunctionError("calculator operand is not a number")
    return float(value)


def _integer(value: Number) -> int:
    if isinstance(value, float) and value.is_integer():
        # floor, ceiling, round, and truncate return integral reals that viewers use as integers.
        return _bounded_integer(int(value))
    if isinstance(value, bool) or not isinstance(value, int):
        raise FunctionError("calculator operand is not an integer")
    return _bounded_integer(value)


def _bounded_integer(value: int) -> int:
    if not MIN_INTEGER <= value <= MAX_INTEGER:
        raise FunctionError("calculator integer is out of range")
    return value


def _boolean(value: Number) -> bool:
    if not isinstance(value, bool):
        raise FunctionError("calculator operand is not a boolean")
    return value


def _number_result(value: float) -> float:
    if not math.isfinite(value):
        raise FunctionError("calculator result is not finite")
    return value


def _div(a: Number, b: Number) -> float:
    if _real(b) == 0:
        raise FunctionError("calculator division by zero")
    return _number_result(_real(a) / _real(b))


def _idiv(a: Number, b: Number) -> int:
    dividend, divisor = _integer(a), _integer(b)
    if divisor == 0:
        raise FunctionError("calculator division by zero")
    quotient = abs(dividend) // abs(divisor)
    return _bounded_integer(-quotient if (dividend < 0) != (divisor < 0) else quotient)


def _mod(a: Number, b: Number) -> int:
    dividend, divisor = _integer(a), _integer(b)
    if divisor == 0:
        raise FunctionError("calculator division by zero")
    remainder = abs(dividend) % abs(divisor)
    return -remainder if dividend < 0 else remainder


def _log(value: Number, base: float | None) -> float:
    if _real(value) <= 0:
        raise FunctionError("calculator logarithm of a nonpositive number")
    return math.log(_real(value)) if base is None else math.log(_real(value), base)


def _arithmetic(
    a: Number,
    b: Number,
    operation: Callable[[float, float], float],
    integer_operation: Callable[[int, int], int],
) -> Number:
    if (
        not isinstance(a, bool)
        and not isinstance(b, bool)
        and isinstance(a, int)
        and isinstance(b, int)
    ):
        return _bounded_integer(integer_operation(a, b))
    return _number_result(operation(_real(a), _real(b)))


def _logical(a: Number, b: Number, operation: Callable[[int, int], int]) -> Number:
    if isinstance(a, bool) and isinstance(b, bool):
        return bool(operation(a, b))
    return _bounded_integer(operation(_integer(a), _integer(b)))


def _bitshift(value: Number, amount: Number) -> int:
    integer, shift = _integer(value), _integer(amount)
    if shift >= 0:
        if integer != 0 and shift > MAX_INTEGER.bit_length():
            raise FunctionError("calculator integer is out of range")
        return _bounded_integer(integer << shift)
    return integer >> -shift


def _compare(a: Number, b: Number, operation: Callable[[float, float], bool]) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        if not (isinstance(a, bool) and isinstance(b, bool)) or operation not in (_EQ, _NE):
            raise FunctionError("calculator comparison operands differ")
        return operation(float(a), float(b))
    return operation(_real(a), _real(b))


def _EQ(a: float, b: float) -> bool:  # noqa: N802 - identity is compared for boolean operands
    return a == b


def _NE(a: float, b: float) -> bool:  # noqa: N802 - identity is compared for boolean operands
    return a != b


def _round(value: Number) -> Number:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return float(math.floor(_real(value) + 0.5))


def _cvi(value: Number) -> int:
    return _bounded_integer(math.trunc(_real(value)))


def _power(base: Number, exponent: Number) -> float:
    if _real(base) == 0 and _real(exponent) < 0:
        raise FunctionError("calculator power of zero")
    try:
        result = _real(base) ** _real(exponent)
    except OverflowError as error:
        raise FunctionError("calculator result is not finite") from error
    if isinstance(result, complex):
        raise FunctionError("calculator power is not real")
    return _number_result(result)


_UNARY: Final[Mapping[str, Callable[[Number], Number]]] = {
    "abs": lambda a: abs(a) if isinstance(a, int) and not isinstance(a, bool) else abs(_real(a)),
    "neg": lambda a: -a if isinstance(a, int) and not isinstance(a, bool) else -_real(a),
    "ceiling": lambda a: (
        a if isinstance(a, int) and not isinstance(a, bool) else float(math.ceil(_real(a)))
    ),
    "floor": lambda a: (
        a if isinstance(a, int) and not isinstance(a, bool) else float(math.floor(_real(a)))
    ),
    "round": _round,
    "truncate": lambda a: (
        a if isinstance(a, int) and not isinstance(a, bool) else float(math.trunc(_real(a)))
    ),
    "sqrt": lambda a: (
        math.sqrt(_real(a))
        if _real(a) >= 0
        else _fail_value("calculator square root of a negative number")
    ),
    "sin": lambda a: math.sin(math.radians(_real(a))),
    "cos": lambda a: math.cos(math.radians(_real(a))),
    "ln": lambda a: _log(a, None),
    "log": lambda a: _log(a, 10.0),
    "cvi": _cvi,
    "cvr": _real,
    "not": lambda a: (not a) if isinstance(a, bool) else ~_integer(a),
}
_BINARY: Final[Mapping[str, Callable[[Number, Number], Number]]] = {
    "add": lambda a, b: _arithmetic(a, b, lambda x, y: x + y, lambda x, y: x + y),
    "sub": lambda a, b: _arithmetic(a, b, lambda x, y: x - y, lambda x, y: x - y),
    "mul": lambda a, b: _arithmetic(a, b, lambda x, y: x * y, lambda x, y: x * y),
    "div": _div,
    "idiv": _idiv,
    "mod": _mod,
    "exp": _power,
    "atan": lambda a, b: math.degrees(math.atan2(_real(a), _real(b))) % 360,
    "and": lambda a, b: _logical(a, b, lambda x, y: x & y),
    "or": lambda a, b: _logical(a, b, lambda x, y: x | y),
    "xor": lambda a, b: _logical(a, b, lambda x, y: x ^ y),
    "bitshift": _bitshift,
    "eq": lambda a, b: _compare(a, b, _EQ),
    "ne": lambda a, b: _compare(a, b, _NE),
    "gt": lambda a, b: _compare(a, b, lambda x, y: x > y),
    "ge": lambda a, b: _compare(a, b, lambda x, y: x >= y),
    "lt": lambda a, b: _compare(a, b, lambda x, y: x < y),
    "le": lambda a, b: _compare(a, b, lambda x, y: x <= y),
}
_CONDITIONALS: Final[frozenset[str]] = frozenset({"if", "ifelse"})
_OPERATORS: Final[frozenset[str]] = frozenset(
    {*_UNARY, *_BINARY, "dup", "exch", "pop", "copy", "index", "roll"}
)


def _fail_value(message: str) -> float:
    raise FunctionError(message)


def _dup(stack: list[Number]) -> None:
    stack.extend(_pop(stack, 1) * 2)


def _exch(stack: list[Number]) -> None:
    first, second = _pop(stack, 2)
    stack.extend((second, first))


def _discard(stack: list[Number]) -> None:
    _pop(stack, 1)


def _copy(stack: list[Number]) -> None:
    count = _integer(_pop(stack, 1)[0])
    if count < 0 or count > len(stack):
        raise FunctionError("calculator copy is out of range")
    if count:
        stack.extend(stack[-count:])


def _index(stack: list[Number]) -> None:
    position = _integer(_pop(stack, 1)[0])
    if not 0 <= position < len(stack):
        raise FunctionError("calculator index is out of range")
    stack.append(stack[-1 - position])


def _roll(stack: list[Number]) -> None:
    count, shift = (_integer(item) for item in _pop(stack, 2))
    if count < 0 or count > len(stack):
        raise FunctionError("calculator roll is out of range")
    items = _pop(stack, count)
    shift = shift % count if count else 0
    stack.extend(items[len(items) - shift :] + items[: len(items) - shift])


_STACK: Final[Mapping[str, Callable[[list[Number]], None]]] = {
    "dup": _dup,
    "exch": _exch,
    "pop": _discard,
    "copy": _copy,
    "index": _index,
    "roll": _roll,
}


def _operator(name: str, stack: list[Number]) -> None:
    if name in _STACK:
        _STACK[name](stack)
    elif name in _UNARY:
        stack.append(_UNARY[name](_pop(stack, 1)[0]))
    elif name in _BINARY:
        first, second = _pop(stack, 2)
        stack.append(_BINARY[name](first, second))
    else:
        raise FunctionError("calculator conditional has no procedure")


def _conditional(program: Program, index: int, procedure: Program, stack: list[Number]) -> int:
    """Run `proc if` or `proc proc ifelse` and return the index after the conditional."""
    if index < len(program) and program[index] == "if":
        if _boolean(_pop(stack, 1)[0]):
            _run(procedure, stack)
        return index + 1
    other = program[index] if index + 1 < len(program) else None
    if isinstance(other, list) and program[index + 1] == "ifelse":
        _run(procedure if _boolean(_pop(stack, 1)[0]) else other, stack)
        return index + 2
    raise FunctionError("calculator procedure has no conditional")


def _run(program: Program, stack: list[Number]) -> None:
    # Programs have no loops, so the program size bounds the work.
    index = 0
    while index < len(program):
        item = program[index]
        index += 1
        if isinstance(item, list):
            index = _conditional(program, index, item, stack)
        elif isinstance(item, str):
            _operator(item, stack)
        else:
            stack.append(item)
        if stack and isinstance(stack[-1], int) and not isinstance(stack[-1], bool):
            _bounded_integer(stack[-1])
        if len(stack) > MAX_STACK:
            raise FunctionError("calculator stack overflow")
