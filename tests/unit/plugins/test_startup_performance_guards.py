# -*- coding: utf-8 -*-
"""Regression tests for Windows startup & channel catalog performance fixes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import threading
import time
import types
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from qwenpaw.app.channels import catalog as channel_catalog
from qwenpaw.plugins import channel_bootstrap
from qwenpaw.plugins import dependency_context
from qwenpaw.plugins import official_channels
from qwenpaw.plugins import python_backend
from qwenpaw.plugins.dependency_usage import (
    DependencyDeclaration,
    DependencyUsageRegistry,
    HostModuleProgress,
)
from qwenpaw.plugins.ownership import RuntimeOwners


def test_capture_host_module_facts_matches_witness(tmp_path):
    """Dir-cached module fact capture matches direct file witness output."""
    code_root = tmp_path / "plugin"
    code_root.mkdir()
    host_dir = tmp_path / "host_pkg"
    host_dir.mkdir()
    loaded = []
    for idx in range(4):
        file_path = host_dir / f"mod_{idx}.py"
        file_path.write_text(f"VALUE = {idx}\n", encoding="utf-8")
        mod = types.ModuleType(f"_qp_host_mod_{idx}")
        mod.__file__ = str(file_path)
        loaded.append((mod.__name__, (mod, ()), str(file_path)))

    known = {}
    facts = python_backend._capture_host_module_facts(
        code_root,
        tuple(loaded),
        known,
    )
    assert len(facts) == 4
    for fact in facts:
        expected = python_backend._host_file_witness(
            fact.origin,
            fact.locations,
        )
        assert fact.file_witness == expected
    assert python_backend._verify_host_file_witnesses(facts) is True


@pytest.mark.asyncio
async def test_reconcile_host_observations_offloads_witness_verification(
    tmp_path,
    monkeypatch,
):
    """Reconciling deferred host observations runs file stat off-loop."""
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    mod_file = site_dir / "sample.py"
    mod_file.write_text("X = 1\n", encoding="utf-8")

    mod = types.ModuleType("_qp_reconcile_sample")
    mod.__file__ = str(mod_file)
    facts = python_backend._capture_host_module_facts(
        tmp_path / "plugin",
        ((mod.__name__, (mod, ()), str(mod_file)),),
        {},
    )
    usage = DependencyUsageRegistry(RuntimeOwners())
    token = usage.declare(
        DependencyDeclaration("demo-plugin", "rev1", (), None),
    )
    usage.record_host_modules(
        token,
        facts,
        python_backend._host_dependency_state()
        and SimpleNamespace(
            executable=sys.executable,
            sites=(str(site_dir),),
            marker_environment={},
        ),
    )
    paths = python_backend._host_paths(str(Path.cwd()))
    usage.defer_host_observation(
        token,
        HostModuleProgress(paths, (str(site_dir),), facts),
    )

    loop_thread = threading.get_ident()
    worker_threads = []
    real_verify = python_backend._verify_host_file_witnesses

    def _spy_verify(items):
        worker_threads.append(threading.get_ident())
        return real_verify(items)

    monkeypatch.setattr(
        python_backend,
        "_verify_host_file_witnesses",
        _spy_verify,
    )
    await python_backend.PythonBackend.reconcile_host_observations(usage)
    assert worker_threads and all(tid != loop_thread for tid in worker_threads)
    assert not usage.pending_host_observations()


def test_from_runtime_skips_immutable_identity_when_disabled(
    tmp_path,
    monkeypatch,
):
    """Read-only admission skips hashing immutable bundle metadata."""
    bundle_site = tmp_path / "bundle-site"
    bundle_site.mkdir()
    dist_info = bundle_site / "demo-1.0.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: demo\nVersion: 1.0.0\n",
        encoding="utf-8",
    )
    install_target = tmp_path / "user-site"
    install_target.mkdir()
    runtime = SimpleNamespace(
        python_executable=sys.executable,
        support_root=tmp_path,
        dependency_paths=(bundle_site, install_target),
        dependency_install_target=install_target,
        runtime_identity={
            "version": [3, 11],
            "implementation": "cpython",
            "cache_tag": "cpython-311",
            "sys_platform": sys.platform,
            "system": "Windows",
            "machine": "AMD64",
            "supported_tags": ["py3-none-any"],
        },
    )

    called = []
    real_identity = channel_bootstrap.dependency_metadata_identity

    def _spy_identity(sites, label):
        called.append((sites, label))
        return real_identity(sites, label)

    monkeypatch.setattr(
        channel_bootstrap,
        "dependency_metadata_identity",
        _spy_identity,
    )

    read_ctx = dependency_context.DependencyEnvironmentContext.from_runtime(
        runtime,
        include_immutable_identity=False,
    )
    assert read_ctx.immutable_identity is None
    assert read_ctx.runtime_identity is not None
    assert not called

    full_ctx = dependency_context.DependencyEnvironmentContext.from_runtime(
        runtime,
        include_immutable_identity=True,
    )
    assert full_ctx.immutable_identity is not None
    assert len(called) == 1


def test_bundled_channel_description_checks_cache_before_hashing_archive(
    tmp_path,
    monkeypatch,
):
    """Warm cache hits avoid re-reading and hashing official channel ZIPs."""
    plugin_id = "feishu"
    source_root = Path(__file__).resolve().parents[3] / "plugins" / "channel"
    feishu_dir = source_root / plugin_id
    manifest_bytes = (feishu_dir / "plugin.json").read_bytes()
    descriptor_bytes = (feishu_dir / "channel.json").read_bytes()
    manifest_data = json.loads(manifest_bytes.decode("utf-8"))

    archive_path = tmp_path / f"{plugin_id}.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr(f"{plugin_id}/plugin.json", manifest_bytes)
        zf.writestr(f"{plugin_id}/channel.json", descriptor_bytes)

    archive_bytes = archive_path.read_bytes()
    from qwenpaw.__version__ import __version__
    from qwenpaw.plugins.official_channel_catalog import (
        official_channel_owners,
    )

    plugins_rows = []
    for owner_id in sorted(official_channel_owners().values()):
        if owner_id == plugin_id:
            plugins_rows.append(
                {
                    "plugin_id": plugin_id,
                    "version": manifest_data["version"],
                    "filename": archive_path.name,
                    "sha256": hashlib.sha256(archive_bytes).hexdigest(),
                    "descriptor_sha256": hashlib.sha256(
                        descriptor_bytes,
                    ).hexdigest(),
                    "requirements_sha256": hashlib.sha256(
                        manifest_bytes,
                    ).hexdigest(),
                    "qwenpaw_version": manifest_data["qwenpaw_version"],
                },
            )
        else:
            dummy = "0" * 64
            plugins_rows.append(
                {
                    "plugin_id": owner_id,
                    "version": "1.0.0",
                    "filename": f"{owner_id}.zip",
                    "sha256": dummy,
                    "descriptor_sha256": dummy,
                    "requirements_sha256": dummy,
                    "qwenpaw_version": {"min": "0.1.0"},
                },
            )
    index_data = {
        "schema_version": 1,
        "host_version": __version__,
        "plugins": plugins_rows,
    }
    (tmp_path / "index.json").write_text(
        json.dumps(index_data),
        encoding="utf-8",
    )

    monkeypatch.setattr(official_channels, "_resource_root", lambda: tmp_path)
    official_channels._metadata_slot.cache_clear()

    archive_reads = []
    real_read = official_channels._bundled_archive

    def _spy_archive(root, row):
        archive_reads.append(row["plugin_id"])
        return real_read(root, row)

    monkeypatch.setattr(official_channels, "_bundled_archive", _spy_archive)

    first = official_channels.bundled_channel_description(plugin_id)
    second = official_channels.bundled_channel_description(plugin_id)
    assert first.plugin_id == plugin_id
    assert second.plugin_id == plugin_id
    assert archive_reads == [plugin_id]

    # Mutating the archive on disk invalidates the stat-bound cache entry.
    archive_path.write_bytes(archive_bytes + b"tampered")
    with pytest.raises(ValueError, match="digest mismatch"):
        official_channels.bundled_channel_description(plugin_id)
    assert archive_reads == [plugin_id, plugin_id]


@pytest.mark.asyncio
async def test_get_configurable_channel_catalog_async_coalesces_concurrent(
    monkeypatch,
):
    """Concurrent catalog requests share one passive filesystem scan."""
    calls = []

    def _slow_catalog_files():
        calls.append(threading.get_ident())
        time.sleep(0.05)
        return ({}, {}, {}, {})

    monkeypatch.setattr(channel_catalog, "_catalog_files", _slow_catalog_files)
    monkeypatch.setattr(
        channel_catalog,
        "_assemble_channel_catalog",
        lambda saved_keys, descriptions, installed, settings, updates: {
            "saved": list(saved_keys),
            "meta": dict(updates),
        },
    )

    results = await asyncio.gather(
        channel_catalog.get_configurable_channel_catalog_async(["a"]),
        channel_catalog.get_configurable_channel_catalog_async(["b"]),
        channel_catalog.get_configurable_channel_catalog_async(["c"]),
        channel_catalog.get_configurable_channel_catalog_async(["d"]),
    )
    assert len(calls) == 1
    assert [row["saved"] for row in results] == [["a"], ["b"], ["c"], ["d"]]
