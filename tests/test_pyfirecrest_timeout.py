"""Tests of pyfirecrest itself, for behaviour that the tools depend on."""

import httpx
import pytest
from firecrest.FirecrestException import UnexpectedStatusException
from firecrest.v2 import Firecrest

TRANSFER_JOB = {"transferJob": {"jobId": 1, "system": "lumi"}}


class Token:
    def get_access_token(self):
        return "token"


@pytest.mark.xfail(
    strict=True,
    raises=UnexpectedStatusException,
    reason="pyfirecrest 3.10.0 falls back to a transfer job only on a 408. When this"
    " test passes, raise the pyfirecrest minimum and remove this marker and the"
    " comments at the client calls of rm, compress and extract.",
)
@pytest.mark.parametrize(
    ("method", "arguments"),
    [
        ("rm", {"path": "/scratch/f"}),
        ("compress", {"source_path": "/scratch/d", "target_path": "/scratch/d.tar"}),
        ("extract", {"source_path": "/scratch/d.tar", "target_path": "/scratch/d"}),
    ],
)
def test_direct_timeout_falls_back_to_transfer_job(method, arguments):
    """pyfirecrest starts a transfer job when FirecREST answers the direct operation
    with a 504, as FirecREST 2.6.0 and later do for a command over the time limit."""
    requested_paths = []

    def answer(request):
        """Answer the direct operation with a 504 and the request for a transfer job
        with the new job. rm creates its transfer job with DELETE, which returns 200,
        and the others with POST, which returns 201."""
        requested_paths.append(request.url.path)
        if "/ops/" in request.url.path:
            return httpx.Response(504, json={"message": "timeout limit exceeded"})
        if request.method == "DELETE":
            return httpx.Response(200, json=TRANSFER_JOB)
        return httpx.Response(201, json=TRANSFER_JOB)

    client = Firecrest("https://firecrest.example.org", authorization=Token())
    # pyfirecrest sends every request through this httpx client.
    client._session = httpx.Client(transport=httpx.MockTransport(answer))
    getattr(client, method)("lumi", **arguments, blocking=False)
    assert requested_paths[-1] == f"/filesystem/lumi/transfer/{method}"
