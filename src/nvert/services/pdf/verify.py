import hashlib
import re
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from io import BytesIO
from typing import Final, final

import pikepdf
from pyhanko.pdf_utils.misc import PdfReadError as PyHankoReadError
from pypdf import PdfReader
from pypdf.errors import PdfReadError as PyPdfReadError
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    IndirectObject,
    PdfObject,
    StreamObject,
    read_object,
)

from nvert.services.pdf.decode import (
    IndependentContentDecoder,
    check_decoded_page_output,
    check_page_content_output,
    decode_with_reader,
    open_decoding_reader,
)
from nvert.services.pdf.entries import resolved_get
from nvert.services.pdf.errors import (
    InspectionError,
    RejectionCode,
    VerificationError,
    parser_errors_as,
)
from nvert.services.pdf.inspect import inspect_bytes
from nvert.services.pdf.layout import (
    OBJECT_HEADER,
    PDF_WHITESPACE,
    STARTXREF_TAIL,
    body_end,
    final_startxref,
)
from nvert.services.pdf.readers import strict_pyhanko_reader, strict_pypdf_reader
from nvert.services.pdf.types import (
    DIAGNOSTIC_COMMENT,
    ContentPatch,
    ContentRevision,
    DocumentInventory,
    InspectionPolicy,
    ObjectRef,
    ObjectRevision,
    PageCanvas,
    ResourceCopy,
    ResourceIsolation,
    StreamClone,
    VerificationReport,
)

_DOCUMENT_ID_PARTS: Final[int] = 2
_EXPONENTIAL_FUNCTION: Final[int] = 2
_STITCHING_FUNCTION: Final[int] = 3
_CALCULATOR_FUNCTION: Final[int] = 4
_SHADING_PATTERN: Final[int] = 2
# The entries a revision may change in each function type.
_FUNCTION_ENTRIES: Final[Mapping[int, tuple[str, ...]]] = {
    0: ("/Decode", "/Range"),
    _EXPONENTIAL_FUNCTION: ("/C0", "/C1", "/Range"),
    _STITCHING_FUNCTION: ("/Range", "/Functions"),
    _CALCULATOR_FUNCTION: ("/Range",),
}
# pikepdf reports unmapped qpdf C++ exceptions, such as std::bad_cast, as RuntimeError.
_QPDF_ERRORS: Final[tuple[type[Exception], ...]] = (RuntimeError,)
_OBJECT_ZERO_ENTRY: Final[re.Pattern[bytes]] = re.compile(
    rb"xref\n0 [1-9][0-9]*\n0000000000 65535 f \n"
)
_CLASSIC_XREF_TABLE: Final[re.Pattern[bytes]] = re.compile(
    rb"xref\n(?:[0-9]+ [1-9][0-9]*\n(?:[0-9]{10} [0-9]{5} [nf] \n)+)+\Z"
)


@final
@dataclass(frozen=True, slots=True)
class _DecoderSnapshot:
    reader: PdfReader
    policy: InspectionPolicy


# Printable ASCII except PDF delimiters and the "#" escape character.
_NAME_REGULAR: Final[frozenset[int]] = frozenset(range(0x21, 0x7F)) - frozenset(b"()<>[]{}/%#")


def _name_token(key: str) -> bytes:
    """Serialize a dictionary key as PDF name syntax, escaping bytes that are not regular."""
    # pikepdf decodes name bytes as UTF-8 with surrogateescape; reverse it to recover the bytes.
    raw = key.encode("utf-8", "surrogateescape")
    return b"/" + b"".join(
        bytes((byte,)) if byte in _NAME_REGULAR else b"#%02x" % byte for byte in raw[1:]
    )


def _protected_stream_dictionary(obj: pikepdf.Object, *, excluded: tuple[str, ...] = ()) -> bytes:
    # Rebuilding a pikepdf.Dictionary from non-UTF-8 keys fails in qpdf, so serialize directly.
    dictionary = obj.stream_dict
    entries = (
        _name_token(key) + b" " + _unparsed_value(dictionary[key])
        for key in sorted(dictionary.keys())
        if key not in ("/Length", "/Filter", "/DecodeParms", *excluded)
    )
    return b"<< " + b" ".join(entries) + b" >>"


def _check_edited_stream(
    objects: tuple[object, object],
    expected_content: bytes,
    snapshot: _DecoderSnapshot,
    ref: ObjectRef,
    revised: tuple[str, ...] = (),
) -> None:
    original, updated = objects
    if not isinstance(original, pikepdf.Stream) or not isinstance(updated, pikepdf.Stream):
        raise VerificationError("edited object is not a stream", check="edited_stream")
    if _protected_stream_dictionary(original, excluded=revised) != _protected_stream_dictionary(
        updated, excluded=revised
    ) or any(
        name not in original.stream_dict or name not in updated.stream_dict for name in revised
    ):
        raise VerificationError("edited stream dictionary changed", check="edited_stream")
    try:
        independently_decoded = decode_with_reader(snapshot.reader, ref, snapshot.policy)
    except InspectionError as error:
        raise VerificationError(str(error), check="edited_stream", code=error.code) from error
    if independently_decoded != expected_content:
        raise VerificationError("edited stream has unexpected content", check="edited_stream")
    try:
        qpdf_decoded = updated.read_bytes()
    except pikepdf.PdfError as error:
        raise VerificationError(
            "cannot decode edited stream with qpdf", check="edited_stream"
        ) from error
    if qpdf_decoded != independently_decoded:
        raise VerificationError("edited stream decoders disagree", check="edited_stream")


def _scalar_identity(value: object) -> tuple[str, str]:
    # pikepdf returns indirect numbers, booleans, and nulls as Python values; str keeps "0.10".
    return type(value).__name__, str(value)


type _ObjGen = tuple[int, int]


def _canonical(value: object, known: frozenset[_ObjGen], ancestors: tuple[_ObjGen, ...]) -> bytes:
    """Serialize a nested value, keeping xref references and inlining qpdf's temporary objects."""
    if isinstance(value, pikepdf.Object) and value.is_indirect:
        objgen: _ObjGen = value.objgen
        if objgen in known:
            return b"%d %d R" % objgen
        # qpdf numbers objects it creates in memory, such as pushed-down inherited page
        # attributes, after the file's last object, so their numbers differ between revisions.
        if objgen in ancestors:
            return b"<cycle>"
        ancestors = (*ancestors, objgen)
    return _canonical_body(value, known, ancestors)


def _canonical_body(
    value: object, known: frozenset[_ObjGen], ancestors: tuple[_ObjGen, ...]
) -> bytes:
    if not isinstance(value, pikepdf.Object):
        return repr(_scalar_identity(value)).encode()
    if isinstance(value, pikepdf.Stream):
        digest = hashlib.sha256(value.read_raw_bytes()).hexdigest().encode()
        return b"stream " + _canonical_body(value.stream_dict, known, ancestors) + b" " + digest
    if isinstance(value, pikepdf.Dictionary):
        entries = (
            _name_token(key) + b" " + _canonical(value[key], known, ancestors)
            for key in sorted(value.keys())
        )
        return b"<< " + b" ".join(entries) + b" >>"
    if isinstance(value, pikepdf.Array):
        return b"[ " + b" ".join(_canonical(item, known, ancestors) for item in value) + b" ]"
    return value.unparse()


@final
@dataclass(frozen=True, slots=True)
class _KnownObjects:
    original: frozenset[_ObjGen]
    updated: frozenset[_ObjGen]


def _same_value(original: object, updated: object, known: _KnownObjects) -> bool:
    if isinstance(original, pikepdf.Object) and isinstance(updated, pikepdf.Object):
        # The compared objects themselves are expanded; only their children stay references.
        return _canonical_body(original, known.original, ()) == _canonical_body(
            updated, known.updated, ()
        )
    if isinstance(original, pikepdf.Object) or isinstance(updated, pikepdf.Object):
        return False
    return _scalar_identity(original) == _scalar_identity(updated)


def _xref_objgen(value: object, known: frozenset[_ObjGen]) -> _ObjGen | None:
    if isinstance(value, pikepdf.Object) and value.is_indirect and value.objgen in known:
        objgen: _ObjGen = value.objgen
        return objgen
    return None


def _same_entry(original: object, updated: object, known: _KnownObjects) -> bool:
    """Compare a dictionary entry, keeping an xref entry a reference to the same object."""
    original_ref = _xref_objgen(original, known.original)
    updated_ref = _xref_objgen(updated, known.updated)
    if original_ref is not None or updated_ref is not None:
        return original_ref == updated_ref
    # qpdf's temporary objects, such as pushed-down inherited attributes, compare by value.
    return _same_value(original, updated, known)


def _check_untouched_object(
    original: object, updated: object, ref: ObjectRef, known: _KnownObjects
) -> None:
    if isinstance(original, pikepdf.Stream):
        if not isinstance(updated, pikepdf.Stream):
            raise VerificationError(f"stream type changed: {ref}", check="existing_objects")
        if not _same_value(original.stream_dict, updated.stream_dict, known):
            raise VerificationError(f"stream dictionary changed: {ref}", check="existing_objects")
        if original.read_raw_bytes() != updated.read_raw_bytes():
            raise VerificationError(f"stream bytes changed: {ref}", check="existing_objects")
    elif not _same_value(original, updated, known):
        raise VerificationError(f"object changed: {ref}", check="existing_objects")


def _is_reference(value: object, ref: ObjectRef) -> bool:
    return (
        isinstance(value, pikepdf.Object)
        and value.is_indirect
        and value.objgen == (ref.number, ref.generation)
    )


@final
@dataclass(frozen=True, slots=True)
class _PageChange:
    """The page entries a plan replaces: a resource copy and a canvas stream."""

    resources: ObjectRef | None = None
    canvas: ObjectRef | None = None


def _original_streams(contents: object, ref: ObjectRef) -> list[ObjectRef]:
    items = contents if isinstance(contents, pikepdf.Array) else [contents]
    refs = []
    for item in items:
        if not isinstance(item, pikepdf.Object) or not item.is_indirect:
            raise VerificationError(f"page contents are not indirect: {ref}", check="canvas")
        refs.append(ObjectRef(*item.objgen))
    return refs


def _check_contents_refs(
    original: pikepdf.Dictionary, updated: pikepdf.Dictionary, ref: ObjectRef
) -> None:
    """Require a resource update to keep the page's content stream references."""
    before = original.get("/Contents")
    after = updated.get("/Contents")
    if (before is None) != (after is None) or (
        before is not None and _original_streams(before, ref) != _original_streams(after, ref)
    ):
        raise VerificationError(
            f"page Contents references changed: {ref}", check="existing_objects"
        )


def _allowed_page_entries(change: _PageChange) -> set[str]:
    allowed = {"/Resources"} if change.resources is not None else set()
    if change.resources is not None or change.canvas is not None:
        allowed.add("/Contents")
    return allowed


def _check_canvas_contents(
    original: object, updated: object, ref: ObjectRef, canvas: ObjectRef
) -> None:
    """Require the canvas to run first, followed by the original streams in order."""
    if original is None:
        if not _is_reference(updated, canvas):
            raise VerificationError(f"page does not run its canvas: {ref}", check="canvas")
        return
    expected = [canvas, *_original_streams(original, ref)]
    if (
        not isinstance(updated, pikepdf.Array)
        or len(updated) != len(expected)
        or not all(
            _is_reference(item, target) for item, target in zip(updated, expected, strict=True)
        )
    ):
        raise VerificationError(f"page contents differ from the canvas plan: {ref}", check="canvas")


def _check_updated_page(
    original: object, updated: object, ref: ObjectRef, change: _PageChange, known: _KnownObjects
) -> None:
    """Require a page to differ only by its planned /Resources and /Contents references."""
    if not isinstance(original, pikepdf.Dictionary) or not isinstance(updated, pikepdf.Dictionary):
        raise VerificationError(
            f"updated page is not a dictionary: {ref}", check="existing_objects"
        )
    allowed = _allowed_page_entries(change)
    if set(original.keys()) - allowed != set(updated.keys()) - allowed:
        raise VerificationError(f"updated page entries changed: {ref}", check="existing_objects")
    for key in sorted(original.keys()):
        if key not in allowed and not _same_entry(original[key], updated[key], known):
            raise VerificationError(f"updated page entry changed: {ref}", check="existing_objects")
    if change.resources is not None and not _is_reference(
        updated.get("/Resources"), change.resources
    ):
        raise VerificationError(
            f"page does not reference its planned resources: {ref}", check="existing_objects"
        )
    if change.canvas is None:
        _check_contents_refs(original, updated, ref)
    if change.canvas is not None:
        _check_canvas_contents(
            original.get("/Contents"), updated.get("/Contents"), ref, change.canvas
        )


def _check_existing_objects(
    original: pikepdf.Pdf,
    candidate: pikepdf.Pdf,
    snapshot: _DecoderSnapshot,
    expected_content: dict[ObjectRef, bytes],
    changes: tuple[dict[ObjectRef, _PageChange], dict[ObjectRef, ObjectRevision]],
) -> None:
    # qpdf lists only in-use entries, so every key names an object to compare.
    known = _KnownObjects(
        frozenset(original.get_xref_table()), frozenset(candidate.get_xref_table())
    )
    for objgen in known.original:
        ref = ObjectRef(*objgen)
        item = original.get_object(objgen)
        try:
            updated = candidate.get_object(objgen)
        except (KeyError, RuntimeError) as error:
            raise VerificationError(
                f"original object disappeared: {ref}", check="existing_objects"
            ) from error
        if ref in expected_content:
            revision = changes[1].get(ref)
            excluded = tuple(name for name, _ in revision.entries) if revision else ()
            _check_edited_stream((item, updated), expected_content[ref], snapshot, ref, excluded)
        elif ref in changes[0]:
            _check_updated_page(item, updated, ref, changes[0][ref], known)
        elif ref in changes[1]:
            _check_revised_object(item, updated, ref, changes[1][ref], known)
        else:
            _check_untouched_object(item, updated, ref, known)


def _allowed_annotation_entries(original: pikepdf.Dictionary | pikepdf.Stream) -> set[str]:
    annotation_subtype = original.get("/Subtype")
    if isinstance(original, pikepdf.Stream):
        return set()
    keys = set(original.keys())
    if annotation_subtype == "/Widget":
        # A default appearance or default style may be written onto a widget that inherits it.
        return ({"/MK", "/RV"} & keys) | {"/DA", "/DS"}
    # Typed colors accompany a recolored appearance stream of any other subtype.
    allowed = {"/C", "/IC"} if "/AP" in original else set()
    if annotation_subtype == "/Link":
        allowed.add("/C")
    elif annotation_subtype in {"/Square", "/Circle"}:
        allowed.update(("/C", "/IC"))
    elif annotation_subtype == "/FreeText":
        allowed.update(("/DA", "/RC"))
        return (allowed & keys) | ({"/DS"} if "/RC" in keys or "/DS" in keys else set())
    return allowed & keys


def _allowed_form_entries(original: pikepdf.Dictionary | pikepdf.Stream) -> set[str] | None:
    """Return the entries an XFA removal may change in the catalog or its AcroForm."""
    if isinstance(original, pikepdf.Stream):
        return None
    if original.get("/Type") == "/Catalog" and "/AcroForm" in original:
        return {"/AcroForm"}
    if "/XFA" in original and "/Fields" in original:
        return {"/XFA"}
    return None


def _allowed_image_entries(original: pikepdf.Dictionary | pikepdf.Stream) -> set[str]:
    if not isinstance(original, pikepdf.Stream) or original.get("/Subtype") != "/Image":
        return set()
    if original.get("/ColorSpace") == "/DeviceRGB" and _rgb_dct_filter(original.get("/Filter")):
        return {"/Decode"}
    if original.get("/ColorSpace") == "/DeviceGray" and _bilevel_filter(original.get("/Filter")):
        return {"/Decode"}
    if original.get("/ColorSpace") in ("/DeviceGray", "/DeviceRGB") and isinstance(
        original.get("/Mask"), pikepdf.Array
    ):
        return {"/Mask"}
    space = original.get("/ColorSpace")
    if space == "/DeviceCMYK" or (
        isinstance(space, pikepdf.Array)
        and len(space) > 0
        and space[0] in ("/ICCBased", "/CalGray", "/CalRGB", "/Lab")
    ):
        # A CIE image is rewritten as 16-bit screen color; verify_images checks its samples.
        allowed = {"/ColorSpace", "/BitsPerComponent"}
        if isinstance(space, pikepdf.Array) and space[0] == "/Lab" and "/Decode" in original:
            allowed.add("/Decode")
        return allowed
    return set()


def _allowed_revision_entries(original: pikepdf.Dictionary | pikepdf.Stream) -> set[str]:
    annotation_allowed = _allowed_annotation_entries(original)
    if annotation_allowed:
        return annotation_allowed
    resource_allowed = _allowed_resource_entries(original)
    if resource_allowed is None:
        resource_allowed = _allowed_form_entries(original)
    if resource_allowed is not None:
        return resource_allowed
    function_type = original.get("/FunctionType")
    if isinstance(function_type, int) and function_type in _FUNCTION_ENTRIES:
        return set(_FUNCTION_ENTRIES[function_type])
    return _allowed_image_entries(original)


def _allowed_resource_entries(original: pikepdf.Dictionary | pikepdf.Stream) -> set[str] | None:
    """Return the entries a shading, ExtGState, shading pattern, or Form revision may change."""
    if original.get("/ShadingType") is not None:
        return {"/Decode", "/Function", "/Background"}
    if isinstance(original, pikepdf.Stream):
        return {"/Resources"} if original.get("/Subtype") == "/Form" else None
    if "/BM" in original:
        return {"/BM"}
    shading = original.get("/Shading")
    if (
        original.get("/PatternType") == _SHADING_PATTERN
        and isinstance(shading, pikepdf.Dictionary)
        and not shading.is_indirect
    ):
        return {"/Shading"}
    return None


def _rgb_dct_filter(value: object) -> bool:
    names = (
        tuple(str(item) for item in value) if isinstance(value, pikepdf.Array) else (str(value),)
    )
    return (len(names) == 1 and names[0] in ("/DCTDecode", "/DCT")) or (
        len(names) == 2  # noqa: PLR2004 - one outer filter and one DCT filter
        and names[0]
        in ("/ASCII85Decode", "/A85", "/ASCIIHexDecode", "/AHx", "/RunLengthDecode", "/RL")
        and names[1] in ("/DCTDecode", "/DCT")
    )


def _bilevel_filter(value: object) -> bool:
    names = (
        tuple(str(item) for item in value) if isinstance(value, pikepdf.Array) else (str(value),)
    )
    return len(names) == 1 and names[0] in ("/CCITTFaxDecode", "/CCF", "/JBIG2Decode")


def _check_widget_characteristics(
    original: pikepdf.Dictionary | pikepdf.Stream,
    updated: pikepdf.Dictionary | pikepdf.Stream,
    names: set[str],
    known: _KnownObjects,
) -> None:
    if "/MK" not in names:
        return
    source_mk, target_mk = original.get("/MK"), updated.get("/MK")
    if not isinstance(source_mk, pikepdf.Dictionary) or not isinstance(
        target_mk, pikepdf.Dictionary
    ):
        raise VerificationError(
            "widget appearance characteristics differ", check="existing_objects"
        )
    # An icon stream such as /I stays a reference; its revised content is verified separately.
    if set(source_mk.keys()) != set(target_mk.keys()) or any(
        not _same_entry(source_mk[str(key)], target_mk[str(key)], known)
        for key in source_mk
        if key not in ("/BC", "/BG")
    ):
        raise VerificationError(
            "widget appearance characteristics changed", check="existing_objects"
        )


def _check_revision_entries(
    original: pikepdf.Dictionary | pikepdf.Stream,
    updated: pikepdf.Dictionary | pikepdf.Stream,
    ref: ObjectRef,
    revision: ObjectRevision,
    known: _KnownObjects,
) -> None:
    names = {name for name, _ in revision.entries}
    if not names <= _allowed_revision_entries(original):
        raise VerificationError(
            "object revision edits unsupported entries", check="existing_objects"
        )
    _check_widget_characteristics(original, updated, names, known)
    ignored = (
        {"/Length", "/Filter", "/DecodeParms"} if isinstance(original, pikepdf.Stream) else set()
    )
    if set(original.keys()) - names - ignored != set(updated.keys()) - names - ignored:
        raise VerificationError(f"revised object entries differ: {ref}", check="existing_objects")
    for name in set(original.keys()) - names - ignored:
        source_value = original[name]
        target_value = updated[name]
        same_ref = (
            isinstance(source_value, pikepdf.Object)
            and source_value.is_indirect
            and _is_reference(target_value, ObjectRef(*source_value.objgen))
        )
        if not same_ref and not _same_value(source_value, target_value, known):
            raise VerificationError(
                f"revised object changed {name}: {ref}", check="existing_objects"
            )
    _check_revised_values(updated, ref, revision, known)


def _check_revised_values(
    updated: pikepdf.Dictionary | pikepdf.Stream,
    ref: ObjectRef,
    revision: ObjectRevision,
    known: _KnownObjects,
) -> None:
    for name, raw in revision.entries:
        if name in ("/Resources", "/AcroForm", "/MK"):
            # These dictionaries hold references that a detached parse cannot resolve; the
            # transform verifier compares them entry by entry against the source, and
            # _check_widget_characteristics keeps every /MK entry except its colors.
            continue
        if raw == b"null":
            # qpdf drops a dictionary entry whose value is null.
            if name in updated and updated[name] is not None:
                raise VerificationError(
                    f"revised entry differs: {ref} {name}", check="existing_objects"
                )
            continue
        try:
            expected = pikepdf.Object.parse(raw)
        except (ValueError, RuntimeError) as error:
            raise VerificationError(
                f"invalid revised entry: {ref}", check="existing_objects"
            ) from error
        if name not in updated or not _same_value(expected, updated[name], known):
            raise VerificationError(
                f"revised entry differs: {ref} {name}", check="existing_objects"
            )


def _check_revised_stream(
    original: pikepdf.Stream,
    updated: pikepdf.Stream,
    ref: ObjectRef,
    revision: ObjectRevision,
    known: _KnownObjects,
) -> None:
    expected_bytes = revision.decoded
    if (
        expected_bytes is not None
        and {name for name, _ in revision.entries} == {"/Decode"}
        and original.get("/Subtype") == "/Image"
        and _rgb_dct_filter(original.get("/Filter"))
    ):
        raise VerificationError("JPEG encoded bytes changed", check="existing_objects")
    if expected_bytes is None:
        if (
            {name for name, _ in revision.entries} not in ({"/Decode"}, {"/Resources"})
            or original.read_raw_bytes() != updated.read_raw_bytes()
            or not _same_value(original.get("/Filter"), updated.get("/Filter"), known)
            or not _same_value(original.get("/DecodeParms"), updated.get("/DecodeParms"), known)
        ):
            raise VerificationError(f"revised stream data differs: {ref}", check="existing_objects")
        return
    decoded = updated.read_bytes()
    if decoded != expected_bytes:
        raise VerificationError(f"revised stream data differs: {ref}", check="existing_objects")
    if (
        original.get("/FunctionType") != _CALCULATOR_FUNCTION
        and original.get("/Subtype") != "/Image"
        and original.get("/Subtype") != "/Form"
        and decoded != original.read_bytes()
    ):
        raise VerificationError("mesh or sampled data changed", check="existing_objects")


def _check_revised_object(
    original: object,
    updated: object,
    ref: ObjectRef,
    revision: ObjectRevision,
    known: _KnownObjects,
) -> None:
    """Check that an object revision changes only its specified entries and stream data."""
    if not isinstance(original, (pikepdf.Dictionary, pikepdf.Stream)):
        raise VerificationError(
            f"revised object is not a dictionary: {ref}", check="existing_objects"
        )
    if not isinstance(updated, (pikepdf.Dictionary, pikepdf.Stream)):
        raise VerificationError(
            f"revised object is not a dictionary: {ref}", check="existing_objects"
        )
    _check_revision_entries(original, updated, ref, revision, known)
    if isinstance(original, pikepdf.Stream) != isinstance(updated, pikepdf.Stream):
        raise VerificationError(f"revised object type differs: {ref}", check="existing_objects")
    if isinstance(original, pikepdf.Stream) and isinstance(updated, pikepdf.Stream):
        _check_revised_stream(original, updated, ref, revision, known)


def _effective_resources(pdf: pikepdf.Pdf, owner: ObjectRef) -> pikepdf.Dictionary:
    """Resolve a Form's own or a page's possibly inherited resources without qpdf's page cache."""
    node: object = pdf.get_object((owner.number, owner.generation))
    seen: set[_ObjGen] = set()
    while isinstance(node, (pikepdf.Dictionary, pikepdf.Stream)) and node.objgen not in seen:
        seen.add(node.objgen)
        resources = node.get("/Resources")
        if isinstance(resources, pikepdf.Dictionary):
            return resources
        if isinstance(node, pikepdf.Stream) or resources is not None:
            break
        node = node.get("/Parent")
    raise VerificationError(f"resource owner has no resources: {owner}", check="isolation")


def _key_text(key: str) -> str:
    # Binding names carry the name's bytes as Latin-1 text; pikepdf keys use surrogateescape.
    return key.encode("utf-8", "surrogateescape").decode("latin-1")


def _check_copy_names(
    names: object, copied: object, copy: ResourceCopy, known: _KnownObjects
) -> None:
    rebound = dict(copy.bindings)
    if not isinstance(names, pikepdf.Dictionary) or not isinstance(copied, pikepdf.Dictionary):
        raise VerificationError("resource copy has no XObject names", check="isolation")
    if set(names.keys()) != set(copied.keys()) or len(rebound) != len(copy.bindings):
        raise VerificationError("resource copy XObject names differ", check="isolation")
    for key in sorted(names.keys()):
        target = rebound.pop(_key_text(key), None)
        if target is None:
            if not _same_value(names[key], copied[key], known):
                raise VerificationError(f"resource copy changed {key}", check="isolation")
        elif not _is_reference(copied[key], target):
            raise VerificationError(f"resource copy does not rebind {key}", check="isolation")
    if rebound:
        raise VerificationError("resource copy rebinds an unknown name", check="isolation")


def _check_direct_shading_binding(original: object, updated: object) -> None:
    """Require both sides of a rebound shading to remain direct dictionaries."""
    if not isinstance(original, pikepdf.Dictionary) or original.is_indirect:
        raise VerificationError("resource copy shading is not direct", check="isolation")
    if not isinstance(updated, pikepdf.Dictionary) or updated.is_indirect:
        raise VerificationError("resource copy shading became indirect", check="isolation")


def _check_copy_shadings(
    originals: object, updated: object, copy: ResourceCopy, known: _KnownObjects
) -> None:
    """Check changed direct shading names and preserve every other binding."""
    if copy.shadings:
        if (
            not isinstance(originals, pikepdf.Dictionary)
            or not isinstance(updated, pikepdf.Dictionary)
            or set(originals.keys()) != set(updated.keys())
            or len(dict(copy.shadings)) != len(copy.shadings)
        ):
            raise VerificationError("resource copy shading names differ", check="isolation")
        changed = dict(copy.shadings)
        names: set[str] = set(originals.keys())
        for name in names:
            if _key_text(name) in changed:
                _check_direct_shading_binding(originals[name], updated[name])
            elif not _same_value(originals[name], updated[name], known):
                raise VerificationError("resource copy changed another shading", check="isolation")
    elif originals is not None and not _same_value(originals, updated, known):
        raise VerificationError("resource copy changed shading names", check="isolation")


def _check_copy(
    original: pikepdf.Pdf,
    candidate: pikepdf.Pdf,
    copy: ResourceCopy,
    known: _KnownObjects,
    revised_resources: set[ObjectRef] | None = None,
) -> None:
    # A Form's own resources may have a planned blend-mode revision before they are copied.
    source = _effective_resources(
        candidate if copy.owner in (revised_resources or set()) else original, copy.owner
    )
    created = candidate.get_object((copy.new.number, copy.new.generation))
    if not isinstance(created, pikepdf.Dictionary) or isinstance(created, pikepdf.Stream):
        raise VerificationError("resource copy is not a dictionary", check="isolation")
    if set(source.keys()) != set(created.keys()):
        raise VerificationError("resource copy categories differ", check="isolation")
    for key in sorted(source.keys()):
        if key not in ("/XObject", "/Shading") and not _same_value(
            source[key], created[key], known
        ):
            raise VerificationError(f"resource copy changed {key}", check="isolation")
    if copy.bindings:
        _check_copy_names(source.get("/XObject"), created.get("/XObject"), copy, known)
    elif "/XObject" in source and not _same_value(source["/XObject"], created["/XObject"], known):
        raise VerificationError("resource copy changed XObject names", check="isolation")
    _check_copy_shadings(source.get("/Shading"), created.get("/Shading"), copy, known)


_STRUCTURE_PARENT_KEYS: Final[tuple[str, ...]] = ("/StructParent", "/StructParents")
_PROPERTY_OPERATORS: Final[frozenset[str]] = frozenset({"BDC", "DP"})


def _marks_structure(stream: pikepdf.Stream) -> bool:
    """Report whether a stream may carry a marked-content ID, inline or through /Properties."""
    # pikepdf reports malformed tokens as warnings or ValueError; the check fails closed.
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            instructions = pikepdf.parse_content_stream(stream)
    except (pikepdf.PdfError, UserWarning, ValueError) as error:
        raise VerificationError("cannot parse clone content", check="isolation") from error
    for instruction in instructions:
        if str(instruction.operator) not in _PROPERTY_OPERATORS:
            continue
        match list(instruction.operands):
            case [_, pikepdf.Dictionary() as properties] if "/MCID" in properties:
                return True
            # Optional-content property lists are OCG or OCMD dictionaries, never an /MCID.
            case [tag, pikepdf.Name()] if tag != pikepdf.Name.OC:
                return True
    return False


def _check_tagged_clone(source: pikepdf.Stream, created: pikepdf.Stream) -> None:
    """Reject a clone that would duplicate references of the structure tree."""
    if any(key in source.stream_dict for key in _STRUCTURE_PARENT_KEYS) or _marks_structure(
        created
    ):
        raise VerificationError(
            "clone duplicates structure references in a tagged document", check="isolation"
        )


def _check_clone(  # noqa: PLR0913 - one clone, both documents, and its expectations
    original: pikepdf.Pdf,
    candidate: pikepdf.Pdf,
    clone: StreamClone,
    expected: bytes,
    snapshot: _DecoderSnapshot,
    *,
    tagged: bool,
) -> None:
    source = original.get_object((clone.source.number, clone.source.generation))
    created = candidate.get_object((clone.new.number, clone.new.generation))
    if not isinstance(source, pikepdf.Stream) or not isinstance(created, pikepdf.Stream):
        raise VerificationError("clone is not a stream", check="isolation")
    excluded = ("/Resources",) if clone.resources is not None else ()
    if _protected_stream_dictionary(source, excluded=excluded) != _protected_stream_dictionary(
        created, excluded=excluded
    ):
        raise VerificationError("clone dictionary differs from its source", check="isolation")
    if clone.resources is not None and not _is_reference(
        created.get("/Resources"), clone.resources
    ):
        raise VerificationError("clone does not reference its resource copy", check="isolation")
    try:
        decoded = decode_with_reader(snapshot.reader, clone.new, snapshot.policy)
        qpdf_decoded = created.read_bytes()
    except InspectionError as error:
        raise VerificationError(str(error), check="isolation", code=error.code) from error
    except pikepdf.PdfError as error:
        raise VerificationError("cannot decode clone with qpdf", check="isolation") from error
    if decoded != expected or qpdf_decoded != expected:
        raise VerificationError("clone has unexpected content", check="isolation")
    if tagged:
        _check_tagged_clone(source, created)


def _check_canvas(candidate: pikepdf.Pdf, canvas: PageCanvas, snapshot: _DecoderSnapshot) -> None:
    created = candidate.get_object((canvas.stream.number, canvas.stream.generation))
    if not isinstance(created, pikepdf.Stream) or set(created.stream_dict.keys()) != {"/Length"}:
        raise VerificationError("canvas is not a plain stream", check="canvas")
    try:
        decoded = decode_with_reader(snapshot.reader, canvas.stream, snapshot.policy)
        qpdf_decoded = created.read_bytes()
    except InspectionError as error:
        raise VerificationError(str(error), check="canvas", code=error.code) from error
    except pikepdf.PdfError as error:
        raise VerificationError("cannot decode canvas with qpdf", check="canvas") from error
    if decoded != canvas.content or qpdf_decoded != canvas.content:
        raise VerificationError("canvas has unexpected content", check="canvas")


def _page_changes(
    isolation: ResourceIsolation, canvases: Sequence[PageCanvas]
) -> dict[ObjectRef, _PageChange]:
    changes: dict[ObjectRef, _PageChange] = {}
    for update in isolation.updates:
        changes[update.page] = _PageChange(resources=update.resources)
    for canvas in canvases:
        if canvas.page in changes and changes[canvas.page].canvas is not None:
            raise VerificationError("canvas repeats a page", check="plan")
        previous = changes.get(canvas.page, _PageChange())
        changes[canvas.page] = _PageChange(previous.resources, canvas.stream)
    return changes


def _check_isolation(
    original: pikepdf.Pdf,
    candidate: pikepdf.Pdf,
    isolation: ResourceIsolation,
    expected: _Expected,
    snapshot: _DecoderSnapshot,
) -> None:
    known = _KnownObjects(
        frozenset(original.get_xref_table()), frozenset(candidate.get_xref_table())
    )
    tagged = "/StructTreeRoot" in original.Root
    revised_resources = {
        item.ref
        for item in expected.objects
        if any(name == "/Resources" for name, _ in item.entries)
    }
    for clone in isolation.clones:
        _check_clone(
            original, candidate, clone, expected.clones[clone.new], snapshot, tagged=tagged
        )
    copies = {copy.new: copy for copy in isolation.copies}
    for copy in isolation.copies:
        _check_copy(original, candidate, copy, known, revised_resources)
    for update in isolation.updates:
        shared = copies.get(update.resources)
        if shared is None:
            raise VerificationError("page update names no planned copy", check="isolation")
        # A shared copy is valid only for pages whose original resources are equal.
        page_resources = _effective_resources(original, update.page)
        owner_resources = _effective_resources(original, shared.owner)
        if _canonical_body(page_resources, known.original, ()) != _canonical_body(
            owner_resources, known.original, ()
        ):
            raise VerificationError("page shares a copy of other resources", check="isolation")


def _live_refs(reader: PdfReader) -> set[ObjectRef]:
    refs = {
        ObjectRef(number, generation)
        for generation, entries in reader.xref.items()
        for number in entries
        if number != 0
    }
    refs.update(ObjectRef(number, 0) for number in reader.xref_objStm)
    return refs


def _xref_binding(reader: PdfReader, ref: ObjectRef) -> tuple[str, int, int]:
    if ref.generation == 0 and ref.number in reader.xref_objStm:
        stream, index = reader.xref_objStm[ref.number]
        return "compressed", stream, index
    offset = reader.xref.get(ref.generation, {}).get(ref.number)
    if offset is None:
        raise VerificationError(f"original object disappeared: {ref}", check="xref_objects")
    return "direct", offset, 0


def _serialized_object(value: PdfObject | None) -> bytes:
    if value is None:
        raise VerificationError("unresolved indirect object", check="xref_objects")
    output = BytesIO()
    value.write_to_stream(output)
    return output.getvalue()


@final
@dataclass(frozen=True, slots=True)
class _RevisionLayout:
    startxref: int
    xref_stream: ObjectRef | None


def _revision_layout(data: bytes, end: int | None = None) -> _RevisionLayout:
    # Only the final startxref can be followed by nothing but its offset and %%EOF.
    end = len(data) if end is None else end
    offset = final_startxref(data, end)
    if offset is None:
        raise VerificationError("last startxref is missing", check="revision_layout")
    if data.startswith(b"xref", offset):
        return _RevisionLayout(offset, None)
    header = OBJECT_HEADER.match(data, offset)
    if header is None:
        raise VerificationError(
            "last startxref does not identify an xref stream", check="revision_layout"
        )
    return _RevisionLayout(offset, ObjectRef(int(header.group(1)), int(header.group(2))))


def _check_revision_link(
    source: _RevisionLayout, candidate: _RevisionLayout, reader: PdfReader, updated: pikepdf.Pdf
) -> None:
    latest = candidate.xref_stream
    previous: object
    if latest is None:
        previous = resolved_get(reader.trailer, "/Prev")
    else:
        previous = updated.get_object((latest.number, latest.generation)).get("/Prev")
    if not isinstance(previous, int) or int(previous) != source.startxref:
        raise VerificationError(
            "revision chain does not point to the source", check="revision_bookkeeping"
        )


def _unparsed_value(value: object) -> bytes:
    if isinstance(value, pikepdf.Object):
        return value.unparse()
    return str(value).encode("ascii")


def _protected_trailer(pdf: pikepdf.Pdf, has_xref_stream: bool) -> dict[str, bytes]:
    bookkeeping = {"/Prev", "/Size", "/ID", "/XRefStm"}
    if has_xref_stream:
        bookkeeping.update({"/Type", "/W", "/Index", "/Length", "/Filter", "/DecodeParms"})
    return {
        str(key): _unparsed_value(pdf.trailer[str(key)])
        for key in pdf.trailer
        if str(key) not in bookkeeping
    }


def _check_trailer(
    source: _RevisionLayout,
    candidate: _RevisionLayout,
    original: pikepdf.Pdf,
    updated: pikepdf.Pdf,
    added: Sequence[ObjectRef] = (),
) -> None:
    before = _protected_trailer(original, source.xref_stream is not None)
    after = _protected_trailer(updated, candidate.xref_stream is not None)
    if before != after:
        raise VerificationError("protected trailer entry changed", check="revision_bookkeeping")
    original_id = original.trailer.get("/ID")
    updated_id = updated.trailer.get("/ID")
    if updated_id is not None and (
        not isinstance(updated_id, pikepdf.Array) or len(updated_id) != _DOCUMENT_ID_PARTS
    ):
        raise VerificationError("invalid trailer ID", check="revision_bookkeeping")
    if original_id is not None and (
        updated_id is None
        or not isinstance(original_id, pikepdf.Array)
        or len(original_id) != _DOCUMENT_ID_PARTS
        or _unparsed_value(original_id[0]) != _unparsed_value(updated_id[0])
    ):
        raise VerificationError("first trailer ID changed", check="revision_bookkeeping")
    expected_size = max(
        int(original.trailer["/Size"]),
        (candidate.xref_stream or ObjectRef(0, 0)).number + 1,
        *(ref.number + 1 for ref in added),
    )
    if int(updated.trailer["/Size"]) != expected_size:
        raise VerificationError("trailer size changed", check="revision_bookkeeping")


def _check_unexpected_revisions(
    original: PdfReader, candidate: PdfReader, refs: set[ObjectRef]
) -> None:
    for ref in refs:
        old = original.get_object(IndirectObject(ref.number, ref.generation, original))
        new = candidate.get_object(IndirectObject(ref.number, ref.generation, candidate))
        if type(old) is not type(new) or _serialized_object(old) != _serialized_object(new):
            raise VerificationError(f"object changed: {ref}", check="xref_objects")


def _check_xref_objects(
    original: PdfReader,
    candidate: PdfReader,
    edited: set[ObjectRef],
    source_size: int,
    layout: _RevisionLayout,
) -> None:
    prior = _live_refs(original)
    current = _live_refs(candidate)
    for ref in prior - current:
        raise VerificationError(f"original object disappeared: {ref}", check="xref_objects")
    # Planned clones and resource copies are edited objects that the source does not have.
    new_refs = edited - prior
    added = current - prior
    bookkeeping = layout.xref_stream
    allowed = {bookkeeping} if bookkeeping is not None else set()
    if added != allowed | new_refs:
        raise VerificationError(
            f"unexpected new object: {added ^ (allowed | new_refs)}", check="xref_objects"
        )
    for ref in added - new_refs:
        item = candidate.get_object(IndirectObject(ref.number, ref.generation, candidate))
        if not isinstance(item, StreamObject) or resolved_get(item, "/Type") != "/XRef":
            raise VerificationError(f"unexpected new object: {ref}", check="xref_objects")
    revised = {
        ObjectRef(number, generation)
        for generation, entries in candidate.xref.items()
        for number, offset in entries.items()
        if number != 0 and offset >= source_size
    }
    unexpected = revised - edited - allowed
    _check_unexpected_revisions(original, candidate, unexpected & prior)
    if revised != edited | allowed:
        raise VerificationError(
            f"unexpected revised object: {revised ^ (edited | allowed)}", check="xref_objects"
        )
    for ref in prior - edited:
        # Exact source prefix and unchanged xref binding preserve the original object bytes.
        if _xref_binding(original, ref) != _xref_binding(candidate, ref):
            raise VerificationError(f"object changed: {ref}", check="xref_objects")


def _check_new_xref_frees(candidate: bytes, password: str) -> None:
    try:
        reader, _ = strict_pyhanko_reader(BytesIO(candidate), password)
        freed = reader.xrefs.refs_freed_in_revision(reader.total_revisions - 1)
    except (ValueError, KeyError, TypeError, PyHankoReadError) as error:
        raise VerificationError(
            "cannot inspect candidate xref", check="revision_bookkeeping"
        ) from error
    if freed:
        raise VerificationError("unexpected free xref entry", check="revision_bookkeeping")


def _check_object_zero_xref(candidate: bytes, layout: _RevisionLayout, reader: PdfReader) -> None:
    latest = layout.xref_stream
    if latest is None:
        if _OBJECT_ZERO_ENTRY.match(candidate, layout.startxref) is None:
            raise VerificationError("object-zero xref entry changed", check="revision_bookkeeping")
        return
    stream = reader.get_object(IndirectObject(latest.number, latest.generation, reader))
    if not isinstance(stream, StreamObject):
        raise VerificationError("object-zero xref entry changed", check="revision_bookkeeping")
    widths = resolved_get(stream, "/W")
    index = resolved_get(stream, "/Index")
    if (
        not isinstance(widths, ArrayObject)
        or not isinstance(index, ArrayObject)
        or [int(value) for value in widths] != [1, 8, 2]
        or [int(value) for value in index[:2]] != [0, 1]
        or stream.get_data()[:11] != b"\x00" * 9 + b"\xff\xff"
    ):
        raise VerificationError("object-zero xref entry changed", check="revision_bookkeeping")


def _appended_object_end(candidate: bytes, reader: PdfReader, ref: ObjectRef, offset: int) -> int:
    stream = BytesIO(candidate)
    stream.seek(offset)
    try:
        number, generation = reader.read_object_header(stream)
        if (number, generation) != (ref.number, ref.generation):
            raise VerificationError(
                f"xref points to the wrong object: {ref}", check="revision_layout"
            )
        read_object(stream, reader)
    except (ValueError, TypeError, PyPdfReadError) as error:
        raise VerificationError(
            f"cannot parse appended object: {ref}", check="revision_layout"
        ) from error
    cursor = stream.tell()
    while cursor < len(candidate) and candidate[cursor] in PDF_WHITESPACE:
        cursor += 1
    if candidate[cursor : cursor + len(b"endobj")] != b"endobj":
        raise VerificationError(
            f"appended object has no terminator: {ref}", check="revision_layout"
        )
    return cursor + len(b"endobj")


def _check_appended_object_layout(
    source_size: int, candidate: bytes, layout: _RevisionLayout, reader: PdfReader
) -> None:
    objects = sorted(
        (
            (offset, ObjectRef(number, generation))
            for generation, entries in reader.xref.items()
            for number, offset in entries.items()
            if number != 0 and offset >= source_size
        ),
        key=lambda item: item[0],
    )
    cursor = source_size
    for offset, ref in objects:
        if offset < cursor or candidate[cursor:offset].strip(PDF_WHITESPACE):
            raise VerificationError("unreferenced appended bytes", check="revision_layout")
        cursor = _appended_object_end(candidate, reader, ref, offset)
    xref_offset = layout.startxref
    if layout.xref_stream is None:
        if xref_offset < cursor or candidate[cursor:xref_offset].strip(PDF_WHITESPACE):
            raise VerificationError("unreferenced appended bytes", check="revision_layout")
    elif STARTXREF_TAIL.fullmatch(candidate, cursor) is None:
        raise VerificationError("unreferenced appended bytes", check="revision_layout")


def _check_classic_trailer_tail(
    candidate: bytes, layout: _RevisionLayout, reader: PdfReader
) -> None:
    if layout.xref_stream is not None:
        return
    marker = candidate.find(b"trailer\n", layout.startxref)
    if _CLASSIC_XREF_TABLE.fullmatch(candidate, layout.startxref, max(marker, 0)) is None:
        raise VerificationError("unexpected classic trailer bytes", check="revision_layout")
    stream = BytesIO(candidate)
    stream.seek(marker + len(b"trailer\n"))
    try:
        trailer = read_object(stream, reader)
    except (ValueError, TypeError, PyPdfReadError) as error:
        raise VerificationError("cannot parse classic trailer", check="revision_layout") from error
    if (
        not isinstance(trailer, DictionaryObject)
        or STARTXREF_TAIL.fullmatch(candidate, stream.tell()) is None
    ):
        raise VerificationError("unexpected classic trailer bytes", check="revision_layout")


@final
@dataclass(frozen=True, slots=True)
class _Expected:
    """The decoded content of edited streams and clones, and the planned isolation."""

    content: dict[ObjectRef, bytes]
    isolation: ResourceIsolation = field(default_factory=ResourceIsolation)
    clones: dict[ObjectRef, bytes] = field(default_factory=dict)
    canvases: tuple[PageCanvas, ...] = ()
    objects: tuple[ObjectRevision, ...] = ()


def _verify_candidate(
    source: bytes, candidate: bytes, expected: _Expected, policy: InspectionPolicy
) -> VerificationReport:
    expected_content, isolation = expected.content, expected.isolation
    new_refs = (*isolation.new_refs, *(canvas.stream for canvas in expected.canvases))
    object_revisions = {item.ref: item for item in expected.objects}
    if not expected_content and not new_refs and isolation.empty and not object_revisions:
        if candidate != source:
            raise VerificationError("no-op candidate differs from source", check="document")
        digest = hashlib.sha256(source).hexdigest()
        return VerificationReport(
            input_sha256=digest,
            output_sha256=digest,
            changed_objects=(),
            original_prefix=True,
        )
    if not candidate.startswith(source):
        raise VerificationError("original bytes are not an exact prefix", check="document")
    try:
        original_reader = strict_pypdf_reader(source, policy.password)
        candidate_reader = strict_pypdf_reader(candidate, policy.password)
        original_page_count = len(original_reader.pages)
        candidate_page_count = len(candidate_reader.pages)
    except (ValueError, KeyError, TypeError, PyPdfReadError) as error:
        raise VerificationError("cannot read revision page tree", check="document") from error
    if original_page_count != candidate_page_count:
        raise VerificationError("page count changed", check="document")
    source_end = body_end(source, policy.max_trailing_bytes)
    if source_end is None:
        raise VerificationError("unsafe bytes after the final %%EOF", check="revision_layout")
    source_layout = _revision_layout(source, source_end)
    candidate_layout = _revision_layout(candidate)
    with (
        pikepdf.open(BytesIO(source), password=policy.password) as original,
        pikepdf.open(BytesIO(candidate), password=policy.password) as updated,
    ):
        snapshot = _DecoderSnapshot(candidate_reader, policy)
        updates = _page_changes(isolation, expected.canvases)
        _check_existing_objects(
            original, updated, snapshot, expected_content, (updates, object_revisions)
        )
        _check_isolation(original, updated, isolation, expected, snapshot)
        for canvas in expected.canvases:
            _check_canvas(updated, canvas, snapshot)
        _check_xref_objects(
            original_reader,
            candidate_reader,
            {*expected_content, *updates, *new_refs, *object_revisions},
            len(source),
            candidate_layout,
        )
        _check_new_xref_frees(candidate, policy.password)
        _check_object_zero_xref(candidate, candidate_layout, candidate_reader)
        _check_trailer(source_layout, candidate_layout, original, updated, new_refs)
        _check_revision_link(source_layout, candidate_layout, candidate_reader, updated)
        _check_appended_object_layout(len(source), candidate, candidate_layout, candidate_reader)
        _check_classic_trailer_tail(candidate, candidate_layout, candidate_reader)
    return VerificationReport(
        input_sha256=hashlib.sha256(source).hexdigest(),
        output_sha256=hashlib.sha256(candidate).hexdigest(),
        changed_objects=tuple(
            sorted(
                {*expected_content, *updates, *new_refs, *object_revisions},
                key=lambda ref: (ref.number, ref.generation),
            )
        ),
        original_prefix=True,
    )


def _source_reader(source: bytes, policy: InspectionPolicy) -> _DecoderSnapshot:
    """Open the source once for every planned stream, so cost does not grow with the plan."""
    try:
        return _DecoderSnapshot(open_decoding_reader(source, policy), policy)
    except InspectionError as error:
        raise VerificationError(str(error), check="plan", code=error.code) from error


def _original_content(snapshot: _DecoderSnapshot, edited: ObjectRef) -> bytes:
    try:
        return decode_with_reader(snapshot.reader, edited, snapshot.policy)
    except InspectionError as error:
        raise VerificationError(str(error), check="plan", code=error.code) from error


def _finish_expected_content(
    chunks: list[bytes], tail: bytes, output_size: int, limit: int
) -> bytes:
    if output_size > limit:
        raise VerificationError(
            "decoded content output exceeds byte limit",
            check="content_limit",
            code=RejectionCode.RESOURCE_LIMIT,
        )
    chunks.append(tail)
    return b"".join(chunks)


# Deliberately independent of patches.apply_content_patches so a writer defect cannot
# certify itself.
def _expected_patched_content(
    original: bytes,
    edited: ObjectRef,
    expected_decoded_sha256: str,
    patches: Sequence[ContentPatch],
    limit: int,
) -> bytes:
    if hashlib.sha256(original).hexdigest() != expected_decoded_sha256:
        raise VerificationError("decoded stream hash changed", check="plan")
    cursor = 0
    last_offset: int | None = None
    output_size = len(original)
    chunks: list[bytes] = []
    for patch in sorted(patches, key=lambda item: item.source.offset):
        span = patch.source
        end = span.offset + span.length
        if span.stream != edited:
            raise VerificationError("patch belongs to a different stream", check="plan")
        if span.offset < 0 or span.length < 0 or end > len(original):
            raise VerificationError("patch span is outside the decoded stream", check="plan")
        if span.offset < cursor or span.offset == last_offset:
            raise VerificationError("patch spans overlap", check="plan")
        if hashlib.sha256(original[span.offset : end]).hexdigest() != span.sha256:
            raise VerificationError("patch source bytes changed", check="plan")
        output_size += len(patch.replacement) - span.length
        chunks.extend((original[cursor : span.offset], patch.replacement))
        cursor = end
        last_offset = span.offset
    return _finish_expected_content(chunks, original[cursor:], output_size, limit)


def _unreadable_candidate(message: str) -> VerificationError:
    return VerificationError(message, check="document")


def verify_content_patch_candidate(
    source: bytes,
    candidate: bytes,
    edited: ObjectRef,
    expected_decoded_sha256: str,
    patches: Sequence[ContentPatch],
) -> VerificationReport:
    """Check one stream patch revision or byte-identical no-op under the default policy."""
    revision = ContentRevision(edited, expected_decoded_sha256, tuple(patches))
    return verify_content_batch_candidate(source, candidate, (revision,))


def _expected_revisions(
    source: _DecoderSnapshot, revisions: Sequence[ContentRevision]
) -> dict[ObjectRef, bytes]:
    expected: dict[ObjectRef, bytes] = {}
    seen: set[ObjectRef] = set()
    for revision in revisions:
        ref = revision.stream
        if ref in seen:
            raise VerificationError("content revision repeats a stream", check="plan")
        seen.add(ref)
        if not revision.patches:
            raise VerificationError("content revision requires at least one patch", check="plan")
        original = _original_content(source, ref)
        patched = _expected_patched_content(
            original,
            ref,
            revision.decoded_sha256,
            revision.patches,
            source.policy.max_page_content_bytes,
        )
        if patched != original:
            expected[ref] = patched
    return expected


def verify_content_batch_candidate(  # noqa: PLR0913 - plan parts are keyword-only
    source: bytes,
    candidate: bytes,
    revisions: Sequence[ContentRevision],
    *,
    policy: InspectionPolicy | None = None,
    isolation: ResourceIsolation | None = None,
    canvases: Sequence[PageCanvas] = (),
    object_revisions: Sequence[ObjectRevision] = (),
) -> VerificationReport:
    """Check changed streams, planned clones and canvases, untouched objects, and no-ops."""
    return _verify_content_batch_candidate(
        source,
        candidate,
        revisions,
        policy=policy or InspectionPolicy(),
        isolation=isolation,
        canvases=canvases,
        object_revisions=object_revisions,
    )


def _verify_content_batch_candidate(  # noqa: PLR0913 - plan parts are keyword-only
    source: bytes,
    candidate: bytes,
    revisions: Sequence[ContentRevision],
    *,
    policy: InspectionPolicy,
    isolation: ResourceIsolation | None,
    canvases: Sequence[PageCanvas],
    object_revisions: Sequence[ObjectRevision],
    inspect_candidate: Callable[[], DocumentInventory] | None = None,
) -> VerificationReport:
    """Verify a revision, optionally sharing its candidate inspection with semantic checks."""
    isolation = isolation or ResourceIsolation()
    if not revisions and isolation.empty and not canvases and not object_revisions:
        raise VerificationError("content revision requires at least one stream", check="plan")
    source_snapshot = _source_reader(source, policy)
    expected = _expected_revisions(source_snapshot, revisions)
    clone_content = {
        clone.new: _expected_patched_content(
            _original_content(source_snapshot, clone.source),
            clone.source,
            clone.decoded_sha256,
            clone.patches,
            policy.max_page_content_bytes,
        )
        for clone in isolation.clones
    }
    if len({item.ref for item in object_revisions}) != len(object_revisions):
        raise VerificationError("object revision repeats a ref", check="plan")
    planned = _Expected(
        expected, isolation, clone_content, tuple(canvases), tuple(object_revisions)
    )
    with parser_errors_as(_unreadable_candidate, _QPDF_ERRORS):
        report = _verify_candidate(source, candidate, planned, policy)
    if expected:
        try:
            candidate_policy = replace(policy, max_input_bytes=policy.max_output_bytes)
            inventory = (
                inspect_candidate()
                if inspect_candidate is not None
                else inspect_bytes(candidate, candidate_policy)
            )
            decoder = IndependentContentDecoder(candidate, inventory, policy=candidate_policy)
            check_decoded_page_output(inventory, decoder, set(expected), {}, candidate_policy)
        except InspectionError as error:
            raise VerificationError(str(error), check="content_limit", code=error.code) from error
    return report


def verify_comment_candidate(
    source: bytes,
    candidate: bytes,
    edited: ObjectRef,
    *,
    policy: InspectionPolicy | None = None,
) -> VerificationReport:
    """Check that a candidate only adds a comment and revision bookkeeping."""
    policy = policy or InspectionPolicy()
    expected = _original_content(_source_reader(source, policy), edited) + DIAGNOSTIC_COMMENT
    with parser_errors_as(_unreadable_candidate, _QPDF_ERRORS):
        report = _verify_candidate(source, candidate, _Expected({edited: expected}), policy)
    try:
        check_page_content_output(
            candidate,
            {edited},
            policy=replace(policy, max_input_bytes=policy.max_output_bytes),
        )
    except InspectionError as error:
        raise VerificationError(str(error), check="content_limit", code=error.code) from error
    return report
