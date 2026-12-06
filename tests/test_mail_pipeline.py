import anyio
import httpx
import pytest
import respx

from tests.fake_jmap import DOWNLOAD_RE
from tests.mail_helpers import RAW_1, backup, make_profile, object_files

pytestmark = pytest.mark.anyio


async def test_a_slow_blob_does_not_hold_back_the_next_pages(server, destination):
    server.max_objects_in_get = 2
    for _ in range(6):
        server.add_email("A1", RAW_1 + bytes([len(server.accounts["A1"].emails)]))
    first_blob = server.accounts["A1"].emails[0].blob_id
    last_blob = server.accounts["A1"].emails[-1].blob_id
    last_started = anyio.Event()

    async def download(request: httpx.Request, **groups: str) -> httpx.Response:
        match = DOWNLOAD_RE.match(str(request.url))
        assert match
        blob_id = match["blob"]
        if blob_id == last_blob:
            last_started.set()
        if blob_id == first_blob:
            with anyio.fail_after(5):
                await last_started.wait()
        return server._download_response(request, **groups)

    respx.get(url__regex=DOWNLOAD_RE).mock(side_effect=download)

    report = await backup(make_profile(destination, concurrency=3))

    assert report.exit_code == 0
    assert report.stats["A1/mail"].new == 6
    assert len(object_files(destination)) == 6
