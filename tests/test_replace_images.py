"""replace_images: one edit, one commit, edit discarded on failure."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from googleapiclient.errors import HttpError

if TYPE_CHECKING:
    from play_store_mcp.client import PlayStoreClient


def _files(tmp_path: Any, n: int) -> list[str]:
    out = []
    for i in range(n):
        p = tmp_path / f"{i + 1}.png"
        p.write_bytes(b"\x89PNG fake")
        out.append(str(p))
    return out


def _setup(svc: MagicMock, listed: int) -> MagicMock:
    edits = svc.edits.return_value
    edits.insert.return_value.execute.return_value = {"id": "E1"}
    imgs = edits.images.return_value
    imgs.upload.return_value.execute.side_effect = [{"image": {"id": f"img{i}"}} for i in range(20)]
    imgs.list.return_value.execute.return_value = {"images": [{}] * listed}
    return edits


@patch("play_store_mcp.client.MediaFileUpload")
def test_replace_single_commit(_mfu: MagicMock, client: PlayStoreClient, _mock_service: MagicMock, tmp_path: Any) -> None:
    edits = _setup(_mock_service, 3)
    r = client.replace_images("pkg", "pt-BR", "phoneScreenshots", _files(tmp_path, 3))
    imgs = edits.images.return_value
    assert r.success and r.count == 3 and r.image_ids == ["img0", "img1", "img2"]
    imgs.deleteall.assert_called_once()
    assert imgs.upload.call_count == 3
    edits.commit.assert_called_once()
    edits.delete.assert_not_called()


@patch("play_store_mcp.client.MediaFileUpload")
def test_append_skips_deleteall(_mfu: MagicMock, client: PlayStoreClient, _mock_service: MagicMock, tmp_path: Any) -> None:
    edits = _setup(_mock_service, 5)
    r = client.replace_images("pkg", "pt-BR", "phoneScreenshots", _files(tmp_path, 2), replace=False)
    assert r.success and r.count == 5
    edits.images.return_value.deleteall.assert_not_called()
    edits.commit.assert_called_once()


@patch("play_store_mcp.client.MediaFileUpload")
def test_count_mismatch_discards_edit(_mfu: MagicMock, client: PlayStoreClient, _mock_service: MagicMock, tmp_path: Any) -> None:
    edits = _setup(_mock_service, 2)
    r = client.replace_images("pkg", "pt-BR", "phoneScreenshots", _files(tmp_path, 3))
    assert not r.success
    edits.commit.assert_not_called()
    edits.delete.assert_called_once()


@patch("play_store_mcp.client.MediaFileUpload")
def test_commit_error_discards_edit(_mfu: MagicMock, client: PlayStoreClient, _mock_service: MagicMock, tmp_path: Any) -> None:
    edits = _setup(_mock_service, 1)
    edits.commit.return_value.execute.side_effect = HttpError(MagicMock(status=403, reason="too few"), b"too few")
    r = client.replace_images("pkg", "pt-BR", "phoneScreenshots", _files(tmp_path, 1))
    assert not r.success
    edits.delete.assert_called_once()


def test_missing_file_fails_before_edit(client: PlayStoreClient, _mock_service: MagicMock, tmp_path: Any) -> None:
    with pytest.raises(ValueError):
        client.replace_images("pkg", "pt-BR", "phoneScreenshots", [str(tmp_path / "nope.png")])
    _mock_service.edits.return_value.insert.assert_not_called()


def test_cli_dry_run_lists_files(tmp_path: Any, capsys: Any) -> None:
    from play_store_mcp.cli import main

    files = _files(tmp_path, 2)
    code = main(["--package", "pkg", "image", "replace", "--language", "pt-BR",
                 "--image-type", "phoneScreenshots", "--files", ",".join(files), "--confirm", "pkg"])
    out = capsys.readouterr().out
    assert code == 0, out
    assert '"dry_run": true' in out and "2.png" in out
