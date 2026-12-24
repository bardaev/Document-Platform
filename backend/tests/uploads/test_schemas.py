"""tusd hook protocol models parse the exact JSON tusd v2 sends."""

from __future__ import annotations

import json

from app.uploads.schemas import TusHookRequest, TusHookResponse, TusHTTPResponse

_TUSD_PRE_CREATE = {
    "Type": "pre-create",
    "Event": {
        "Upload": {
            "ID": "",
            "Size": 1048576,
            "SizeIsDeferred": False,
            "Offset": 0,
            "MetaData": {"filename": "report.pdf", "folder_id": "", "filetype": "pdf"},
            "IsPartial": False,
            "IsFinal": False,
            "PartialUploads": None,
            "Storage": None,
        },
        "HTTPRequest": {
            "Method": "POST",
            "URI": "/files/tus/",
            "RemoteAddr": "172.18.0.1:54321",
            "Header": {
                "Authorization": ["Bearer token-abc"],
                "Upload-Length": ["1048576"],
                "X-Internal-Token": ["tok"],
            },
        },
    },
}


def test_pre_create_request_parses() -> None:
    req = TusHookRequest.model_validate(_TUSD_PRE_CREATE)
    assert req.Type == "pre-create"
    assert req.Event.Upload.Size == 1048576
    assert req.Event.Upload.MetaData["filename"] == "report.pdf"
    assert req.Event.HTTPRequest.header("authorization") == "Bearer token-abc"
    assert req.Event.HTTPRequest.header("X-Internal-Token") == "tok"
    assert req.Event.HTTPRequest.header("missing") is None


def test_deferred_length_and_progress_event_parse() -> None:
    req = TusHookRequest.model_validate(
        {
            "Type": "post-receive",
            "Event": {
                "Upload": {"ID": "abc", "Size": None, "SizeIsDeferred": True, "Offset": 8388608},
                "HTTPRequest": {"Method": "PATCH", "URI": "/files/tus/abc", "Header": {}},
            },
        }
    )
    assert req.Event.Upload.SizeIsDeferred
    assert req.Event.Upload.Offset == 8388608


def test_response_serialization_omits_none() -> None:
    resp = TusHookResponse(
        RejectUpload=True,
        HTTPResponse=TusHTTPResponse(
            StatusCode=413, Body=json.dumps({"error": {"code": "payload_too_large"}})
        ),
    )
    dumped = resp.model_dump(exclude_none=True)
    assert dumped["RejectUpload"] is True
    assert dumped["HTTPResponse"]["StatusCode"] == 413
    assert "ChangeFileInfo" not in dumped
    assert "StopUpload" in dumped  # bool False is kept (tusd zero value)


def test_minimal_hook_request_defaults() -> None:
    req = TusHookRequest.model_validate(
        {"Type": "post-terminate", "Event": {"Upload": {"ID": "x"}}}
    )
    assert req.Event.Upload.Offset == 0
    assert req.Event.HTTPRequest.Header == {}
