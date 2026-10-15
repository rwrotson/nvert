import hashlib
from collections.abc import Callable
from pathlib import Path

import pytest

from nvert.services.pdf_v2.errors import RejectionCode, VerificationError
from nvert.services.pdf_v2.inspect import inspect_document
from nvert.services.pdf_v2.types import InspectionPolicy
from nvert.services.pdf_v2.verify import verify_comment_candidate
from nvert.services.pdf_v2.writer import append_comment_revision


@pytest.mark.parametrize(
    "limits",
    [
        {"max_pages": 0},
        {"max_page_content_bytes": -1},
        {"decode_work_factor": True},
        {"max_output_bytes": 1.5},
    ],
)
def test_policy_rejects_invalid_limits(limits: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        InspectionPolicy(**limits)  # type: ignore[arg-type]  # invalid limits are under test


def test_policy_derives_decode_work_budget() -> None:
    policy = InspectionPolicy(max_page_content_bytes=10, decode_work_factor=3)

    assert policy.decode_work_bytes == 30


def test_verifier_applies_caller_policy(make_pdf: Callable[..., Path]) -> None:
    source_path = make_pdf(b"0 0 10 10 re f\n")
    source = source_path.read_bytes()
    ref = inspect_document(source_path).page_contents[0].streams[0]
    candidate = append_comment_revision(source, ref, hashlib.sha256(source).hexdigest())
    verify_comment_candidate(source, candidate, ref)
    tight = InspectionPolicy(max_page_content_bytes=len(b"0 0 10 10 re f\n"))

    with pytest.raises(VerificationError) as caught:
        verify_comment_candidate(source, candidate, ref, policy=tight)
    assert caught.value.code == RejectionCode.RESOURCE_LIMIT
