import math
from collections.abc import Callable

import pytest
from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    PdfObject,
    StreamObject,
)

from nvert.services.pdf.functions import (
    MAX_DEPTH,
    MAX_PROCEDURE_DEPTH,
    MAX_PROGRAM_BYTES,
    MAX_SAMPLES,
    FunctionError,
    parse_function,
    parse_program,
)


def _array(*values: float) -> ArrayObject:
    return ArrayObject(
        NumberObject(value) if isinstance(value, int) else FloatObject(value) for value in values
    )


def _dictionary(**entries: PdfObject) -> DictionaryObject:
    return DictionaryObject({NameObject(f"/{key}"): value for key, value in entries.items()})


def _stream(data: bytes, **entries: PdfObject) -> StreamObject:
    stream = StreamObject()
    stream.set_data(data)
    stream.update({NameObject(f"/{key}"): value for key, value in entries.items()})
    return stream


def _read(stream: StreamObject) -> bytes:
    return stream.get_data()


def _calculator(program: bytes, inputs: int = 1, outputs: int = 1) -> Callable[..., object]:
    function = parse_function(
        _stream(
            program,
            FunctionType=NumberObject(4),
            Domain=_array(*([-100, 100] * inputs)),
            Range=_array(*([-1000, 1000] * outputs)),
        ),
        _read,
    )
    return lambda *values: function(values)


def test_exponential_functions_interpolate_between_c0_and_c1() -> None:
    function = parse_function(
        _dictionary(
            FunctionType=NumberObject(2),
            Domain=_array(0, 1),
            C0=_array(1, 0),
            C1=_array(0, 1),
            N=NumberObject(2),
        ),
        _read,
    )

    assert function((0.5,)) == (0.75, 0.25)
    assert function((2.0,)) == (0.0, 1.0)
    assert function.inputs == 1
    assert function.outputs == 2


def test_exponential_functions_default_to_black_and_white() -> None:
    function = parse_function(
        _dictionary(FunctionType=NumberObject(2), Domain=_array(0, 1), N=FloatObject(1.0)), _read
    )

    assert function((0.25,)) == (0.25,)


@pytest.mark.parametrize(
    "entries",
    [
        {"Domain": _array(0, 1, 0, 1), "N": NumberObject(1)},
        {"Domain": _array(0, 1), "N": NameObject("/One")},
        {"Domain": _array(0, 1), "N": BooleanObject(value=True)},
        {"Domain": _array(0, 1), "N": FloatObject(math.inf)},
        {"Domain": _array(0, 1), "N": NumberObject(10**400)},
        {"Domain": _array(0, 1), "N": NumberObject(1), "C0": _array(0, 0)},
        {"Domain": _array(-1, 1), "N": FloatObject(0.5)},
        {"Domain": _array(-1, 1), "N": NumberObject(-1)},
    ],
)
def test_invalid_exponential_functions_are_rejected(entries: dict[str, PdfObject]) -> None:
    with pytest.raises(FunctionError):
        parse_function(_dictionary(FunctionType=NumberObject(2), **entries), _read)


def test_stitching_functions_select_and_encode_subdomains() -> None:
    first = _dictionary(
        FunctionType=NumberObject(2),
        Domain=_array(0, 1),
        C0=_array(0),
        C1=_array(1),
        N=NumberObject(1),
    )
    second = _dictionary(
        FunctionType=NumberObject(2),
        Domain=_array(0, 1),
        C0=_array(1),
        C1=_array(0),
        N=NumberObject(1),
    )
    function = parse_function(
        _dictionary(
            FunctionType=NumberObject(3),
            Domain=_array(0, 1),
            Functions=ArrayObject([first, second]),
            Bounds=_array(0.5),
            Encode=_array(0, 1, 0, 1),
            Range=_array(0, 1),
        ),
        _read,
    )

    assert function((0.25,)) == (0.5,)
    assert function((0.75,)) == (0.5,)
    assert function((1.0,)) == (0.0,)


@pytest.mark.parametrize(
    "entries",
    [
        {"Domain": _array(0, 1, 0, 1)},
        {"Functions": NumberObject(1)},
        {"Bounds": _array(2)},
        {"Bounds": _array(0.5), "Encode": _array(0, 1)},
    ],
)
def test_invalid_stitching_functions_are_rejected(entries: dict[str, PdfObject]) -> None:
    part = _dictionary(FunctionType=NumberObject(2), Domain=_array(0, 1), N=NumberObject(1))
    base: dict[str, PdfObject] = {
        "Domain": _array(0, 1),
        "Functions": ArrayObject([part, part]),
        "Bounds": _array(0.5),
        "Encode": _array(0, 1, 0, 1),
    }
    with pytest.raises(FunctionError):
        parse_function(_dictionary(FunctionType=NumberObject(3), **{**base, **entries}), _read)


def test_stitching_parts_must_agree() -> None:
    gray = _dictionary(FunctionType=NumberObject(2), Domain=_array(0, 1), N=NumberObject(1))
    rgb = _dictionary(
        FunctionType=NumberObject(2),
        Domain=_array(0, 1),
        C0=_array(0, 0, 0),
        C1=_array(1, 1, 1),
        N=NumberObject(1),
    )

    with pytest.raises(FunctionError, match="differ"):
        parse_function(
            _dictionary(
                FunctionType=NumberObject(3),
                Domain=_array(0, 1),
                Functions=ArrayObject([gray, rgb]),
                Bounds=_array(0.5),
                Encode=_array(0, 1, 0, 1),
            ),
            _read,
        )


@pytest.mark.parametrize("bits", [1, 2, 4, 8, 12, 16, 24, 32])
def test_sampled_functions_interpolate_samples(bits: int) -> None:
    maximum = (1 << bits) - 1
    samples = [0, maximum]
    size = (2 * bits + 7) // 8
    data = (((samples[0] << bits) | samples[1]) << (8 * size - 2 * bits)).to_bytes(size, "big")
    function = parse_function(
        _stream(
            data,
            FunctionType=NumberObject(0),
            Domain=_array(0, 1),
            Range=_array(0, 1),
            Size=_array(2),
            BitsPerSample=NumberObject(bits),
        ),
        _read,
    )

    assert function((0.5,)) == pytest.approx((0.5,))
    assert function((1.0,)) == pytest.approx((1.0,))


def test_sampled_function_unpacks_maximum_one_bit_stream() -> None:
    function = parse_function(
        _stream(
            b"\xaa" * (MAX_SAMPLES // 8),
            FunctionType=NumberObject(0),
            Domain=_array(0, MAX_SAMPLES - 1),
            Range=_array(0, 1),
            Size=_array(MAX_SAMPLES),
            BitsPerSample=NumberObject(1),
        ),
        _read,
    )

    assert function((0,)) == (1.0,)
    assert function((MAX_SAMPLES // 2,)) == (1.0,)
    assert function((MAX_SAMPLES - 1,)) == (0.0,)


def test_sampled_function_unpacks_twelve_bit_samples_across_bytes() -> None:
    samples = (0x123, 0xABC, 0xDEF)
    packed = ((samples[0] << 24) | (samples[1] << 12) | samples[2]) << 4
    function = parse_function(
        _stream(
            packed.to_bytes(5, "big"),
            FunctionType=NumberObject(0),
            Domain=_array(0, 2),
            Range=_array(0, 1),
            Size=_array(3),
            BitsPerSample=NumberObject(12),
        ),
        _read,
    )

    for index, sample in enumerate(samples):
        assert function((index,)) == pytest.approx((sample / 0xFFF,))


def test_sampled_functions_use_encode_decode_and_two_inputs() -> None:
    # A 2 x 2 grid of one 8-bit output: 0, 255 in the first row and 255, 255 in the second.
    function = parse_function(
        _stream(
            bytes([0, 255, 255, 255]),
            FunctionType=NumberObject(0),
            Domain=_array(0, 1, 0, 1),
            Range=_array(0, 2),
            Size=_array(2, 2),
            BitsPerSample=NumberObject(8),
            Encode=_array(1, 0, 0, 1),
            Decode=_array(0, 2),
        ),
        _read,
    )

    assert function((1.0, 0.0)) == pytest.approx((0.0,))
    assert function((0.5, 0.5)) == pytest.approx((1.5,))


@pytest.mark.parametrize(
    ("data", "entries"),
    [
        (b"\x00\x00", {"Range": None}),
        (b"\x00\x00", {"BitsPerSample": NumberObject(3)}),
        (b"\x00\x00", {"Order": NumberObject(3)}),
        (b"\x00\x00", {"Size": _array(0)}),
        (b"\x00", {}),
        (b"", {"Size": _array(1 << 21)}),
        (b"\xff", {"Size": _array(1.9)}),
        (b"\xff", {"Size": _array(1.0)}),
        (b"\xff\xff", {"BitsPerSample": FloatObject(8.0)}),
        (b"\xff\xff", {"Order": FloatObject(1.0)}),
    ],
)
def test_invalid_sampled_functions_are_rejected(
    data: bytes, entries: dict[str, PdfObject | None]
) -> None:
    base: dict[str, PdfObject | None] = {
        "FunctionType": NumberObject(0),
        "Domain": _array(0, 1),
        "Range": _array(0, 1),
        "Size": _array(2),
        "BitsPerSample": NumberObject(8),
    }
    merged = {key: value for key, value in {**base, **entries}.items() if value is not None}
    with pytest.raises(FunctionError):
        parse_function(_stream(data, **merged), _read)


def test_sampled_functions_must_be_streams() -> None:
    with pytest.raises(FunctionError, match="stream"):
        parse_function(
            _dictionary(
                FunctionType=NumberObject(0),
                Domain=_array(0, 1),
                Range=_array(0, 1),
                Size=_array(2),
                BitsPerSample=NumberObject(8),
            ),
            _read,
        )


@pytest.mark.parametrize(
    ("function", "message"),
    [
        (NumberObject(1), "dictionary"),
        (_dictionary(FunctionType=NumberObject(7), Domain=_array(0, 1)), "type"),
        (_dictionary(FunctionType=FloatObject(2.0), Domain=_array(0, 1)), "type"),
        (_dictionary(FunctionType=NumberObject(2), Domain=_array(1, 0)), "Domain"),
        (_dictionary(FunctionType=NumberObject(2), Domain=_array(0)), "Domain"),
        (_dictionary(FunctionType=NumberObject(2), Domain=NumberObject(1)), "Domain"),
        (
            _dictionary(FunctionType=NumberObject(2), Domain=ArrayObject([NameObject("/A")] * 2)),
            "Domain",
        ),
        (_dictionary(FunctionType=NumberObject(2), Domain=_array(0, math.inf)), "Domain"),
        (_dictionary(FunctionType=NumberObject(2), Domain=_array(0, 10**400)), "Domain"),
        (_dictionary(FunctionType=NumberObject(2), Domain=_array(*[0, 1] * 5)), "input count"),
        (_dictionary(FunctionType=NumberObject(4), Domain=_array(0, 1)), "stream"),
    ],
)
def test_invalid_function_dictionaries_are_rejected(function: PdfObject, message: str) -> None:
    with pytest.raises(FunctionError, match=message):
        parse_function(function, _read)


def test_calculator_functions_require_a_range() -> None:
    with pytest.raises(FunctionError, match="Range"):
        parse_function(_stream(b"{ }", FunctionType=NumberObject(4), Domain=_array(0, 1)), _read)


def test_functions_reject_deep_nesting_and_wrong_inputs() -> None:
    function = _dictionary(FunctionType=NumberObject(2), Domain=_array(0, 1), N=NumberObject(1))
    with pytest.raises(FunctionError, match="deep"):
        parse_function(function, _read, MAX_DEPTH + 1)
    with pytest.raises(FunctionError, match="input count"):
        parse_function(function, _read)((0.1, 0.2))


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, 10**400, True])
def test_functions_reject_nonfinite_or_nonnumeric_inputs(value: float) -> None:
    function = parse_function(
        _dictionary(FunctionType=NumberObject(2), Domain=_array(0, 1), N=NumberObject(1)),
        _read,
    )

    with pytest.raises(FunctionError, match="input"):
        function((value,))


def test_sampled_function_rejects_overflowing_interpolation_span() -> None:
    function = parse_function(
        _stream(
            bytes([0, 255]),
            FunctionType=NumberObject(0),
            Domain=_array(-1e308, 1e308),
            Range=_array(0, 1),
            Size=_array(2),
            BitsPerSample=NumberObject(8),
        ),
        _read,
    )

    with pytest.raises(FunctionError, match="interpolation span"):
        function((0.0,))


@pytest.mark.parametrize(
    ("program", "inputs", "expected"),
    [
        (b"{ 2 mul 1 add }", (3.0,), (7.0,)),
        (b"{ 3 sub 2 div }", (7.0,), (2.0,)),
        (b"{ abs neg }", (-2.5,), (-2.5,)),
        (b"{ ceiling }", (1.2,), (2.0,)),
        (b"{ floor }", (1.8,), (1.0,)),
        (b"{ round }", (2.5,), (3.0,)),
        (b"{ truncate }", (-1.7,), (-1.0,)),
        (b"{ sqrt }", (9.0,), (3.0,)),
        (b"{ sin }", (90.0,), (1.0,)),
        (b"{ cos }", (0.0,), (1.0,)),
        (b"{ ln }", (math.e,), (1.0,)),
        (b"{ log }", (100.0,), (2.0,)),
        (b"{ 2 exp }", (3.0,), (9.0,)),
        (b"{ 1 atan }", (1.0,), (45.0,)),
        (b"{ cvi cvr }", (2.9,), (2.0,)),
        (b"{ 4 mul floor 2 mod }", (0.75,), (1.0,)),
        (b"{ 7 2 idiv 7 3 mod add exch pop }", (0.0,), (4.0,)),
        (b"{ 5 3 and 1 or 6 xor 1 bitshift -1 bitshift add }", (0.0,), (7.0,)),
        (b"{ 1 not 2 3 mul add exch pop }", (0.0,), (4.0,)),
        (b"{ 0.5 gt { 1 } { 0 } ifelse }", (0.75,), (1.0,)),
        (b"{ 0.5 gt { 1 } { 0 } ifelse }", (0.25,), (0.0,)),
        (b"{ dup 0.5 lt { pop 0 } if }", (0.25,), (0.0,)),
        (b"{ dup 0.5 lt { pop 0 } if }", (0.75,), (0.75,)),
        (b"{ dup 2 copy pop pop 1 index add exch pop }", (2.0,), (4.0,)),
        (b"{ pop 7 0 copy }", (0.0,), (7.0,)),
        (b"{ pop 0 2147483647 bitshift }", (0.0,), (0.0,)),
        (b"{ pop -1 31 bitshift }", (0.0,), (-1000.0,)),
        (b"{ pop -1 -2147483648 bitshift }", (0.0,), (-1.0,)),
        (b"{ 1 2 3 3 1 roll pop pop }", (5.0,), (5.0, 3.0)),
        (b"{ 1 eq 2 2 ne or true eq { 1 } { 0 } ifelse }", (1.0,), (1.0,)),
        (b"{ 1 ge 1 2 le and 1 1 lt not and { 1 } { 0 } ifelse }", (1.0,), (1.0,)),
        (b"{ 1 2 add 3 1.5 add pop exch pop }", (0.0,), (3.0,)),
        (b"{ 3 2 sub 2 2.5 mul 3 -2 bitshift add add exch pop }", (0.0,), (6.0,)),
        (
            b"{ 3 neg abs 4 ceiling 4 floor 2 round 3 truncate add add add add exch pop }",
            (0.0,),
            (16.0,),
        ),
    ],
)
def test_calculator_programs(
    program: bytes, inputs: tuple[float, ...], expected: tuple[float, ...]
) -> None:
    function = _calculator(program, len(inputs), len(expected))

    assert function(*inputs) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("program", "message"),
    [
        (b"{ pop pop }", "underflow"),
        (b"{ 0 div }", "division"),
        (b"{ cvi 0 idiv }", "division"),
        (b"{ cvi 0 mod }", "division"),
        (b"{ neg 1 sub ln }", "logarithm"),
        (b"{ neg 1 sub sqrt }", "square root"),
        (b"{ 0 mul -1 exp }", "power"),
        (b"{ 1.5 idiv }", "integer"),
        (b"{ 2.5 mod }", "integer"),
        (b"{ true add }", "number"),
        (b"{ { 2 } if }", "boolean"),
        (b"{ { 1 } }", "conditional"),
        (b"{ { 1 } 2 ifelse }", "conditional"),
        (b"{ true 1 eq }", "differ"),
        (b"{ true false gt }", "differ"),
        (b"{ 5 copy }", "copy"),
        (b"{ 5 index }", "index"),
        (b"{ 5 1 roll }", "roll"),
        (b"{ 10 400 exp mul }", "finite"),
        (b"{ 10 200 exp dup mul }", "finite"),
        (b"{ true if }", "conditional"),
        (b"{ neg 0.5 exp }", "real"),
        (b"{ true }", "result"),
        (b"{ 1 2 }", "result"),
    ],
)
def test_calculator_errors(program: bytes, message: str) -> None:
    function = _calculator(program)

    with pytest.raises(FunctionError, match=message):
        function(1.0)


def test_calculator_rejects_infinite_results() -> None:
    function = parse_function(
        _stream(
            b"{ 10 exch exp }",
            FunctionType=NumberObject(4),
            Domain=_array(0, 1000),
            Range=_array(0, 1),
        ),
        _read,
    )

    with pytest.raises(FunctionError, match="finite"):
        function((1000.0,))


def test_calculator_bounds_its_stack() -> None:
    deep = b"{ " + b"1 " * 101 + b"}"
    with pytest.raises(FunctionError, match="overflow"):
        _calculator(deep)(1.0)


def test_calculator_rejects_large_bitshift_before_allocating_result() -> None:
    with pytest.raises(FunctionError, match="integer is out of range"):
        _calculator(b"{ pop 1 2147483647 bitshift }")(0.0)


def test_calculator_runs_many_sequential_conditionals() -> None:
    program = b"{ " + b"true { } if " * 1000 + b"}"
    assert _calculator(program)(0.5) == (0.5,)


def test_calculator_rejects_deep_procedures() -> None:
    program = b"{" + b"true {" * MAX_PROCEDURE_DEPTH + b"1" + b"} if" * MAX_PROCEDURE_DEPTH + b"}"

    with pytest.raises(FunctionError, match="nesting"):
        _calculator(program)(0.0)


def test_calculator_rejects_numeric_overflow() -> None:
    program = b"{" + b"9" * 400 + b" 2 mod}"

    with pytest.raises(FunctionError, match="out of range"):
        _calculator(program)(0.0)


@pytest.mark.parametrize(
    ("program", "expected"),
    [
        (b"{ 2147483647 2147483646 sub exch pop }", (1.0,)),
        (b"{ -2147483648 3 mod exch pop }", (-2.0,)),
        (b"{ -2147483648 -1 idiv exch pop }", None),
        (b"{ 2147483647 1 add exch pop }", None),
        (b"{ -2147483648 neg exch pop }", None),
    ],
)
def test_calculator_integer_bounds(program: bytes, expected: tuple[float, ...] | None) -> None:
    function = _calculator(program)
    if expected is None:
        with pytest.raises(FunctionError, match="integer is out of range"):
            function(0.0)
    else:
        assert function(0.0) == expected


def test_calculator_rejects_integer_literal_outside_supported_range() -> None:
    with pytest.raises(FunctionError, match="integer is out of range"):
        parse_program(b"{ 2147483648 }")


@pytest.mark.parametrize(
    ("program", "message"),
    [
        (b"{ 1 add", "one procedure"),
        (b"{ 1 } }", "unbalanced"),
        (b"{ 1 } { 2 }", "one procedure"),
        (b"1 add", "one procedure"),
        (b"{ (text) }", "syntax"),
        (b"{ 1 foo }", "unsupported"),
        (b"{ " + b" " * MAX_PROGRAM_BYTES + b"}", "too large"),
    ],
)
def test_calculator_programs_are_parsed_strictly(program: bytes, message: str) -> None:
    with pytest.raises(FunctionError, match=message):
        parse_program(program)


def test_calculator_reads_booleans_and_reals() -> None:
    assert parse_program(b"{ true false 1.5 -2 }") == [True, False, 1.5, -2]


def test_functions_reject_results_that_are_not_finite() -> None:
    product = parse_function(
        _dictionary(
            FunctionType=NumberObject(2),
            Domain=_array(0, 1e200),
            C1=_array(1e200),
            N=NumberObject(1),
        ),
        _read,
    )
    power = parse_function(
        _dictionary(FunctionType=NumberObject(2), Domain=_array(0, 1e200), N=NumberObject(9)),
        _read,
    )

    with pytest.raises(FunctionError, match="output is invalid"):
        product((1e200,))
    with pytest.raises(FunctionError, match="not finite"):
        power((1e200,))


def test_sampled_functions_accept_a_single_point_domain() -> None:
    function = parse_function(
        _stream(
            bytes([0, 255]),
            FunctionType=NumberObject(0),
            Domain=_array(0.5, 0.5),
            Range=_array(0, 1),
            Size=_array(2),
            BitsPerSample=NumberObject(8),
        ),
        _read,
    )

    assert function((0.9,)) == (0.0,)
