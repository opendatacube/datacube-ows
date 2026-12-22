# This file is part of datacube-ows, part of the Open Data Cube project.
# See https://opendatacube.org for more information.
#
# Copyright (c) 2017-2024 OWS Contributors
# SPDX-License-Identifier: Apache-2.0

"""Test update ranges on DB using Click testing
https://click.palletsprojects.com/en/7.x/testing/
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from datacube_ows.index.api import LayerSignature
from datacube_ows.index.postgis.product_ranges import (
    create_range_entry as postgis_create_range_entry,
)
from datacube_ows.index.postgis.product_ranges import extent_for_layer
from datacube_ows.index.postgres.product_ranges import (
    create_range_entry as postgres_create_range_entry,
)
from datacube_ows.index.sql import run_sql
from datacube_ows.update_ranges import main

if TYPE_CHECKING:
    from collections.abc import Generator


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def role_name() -> str:
    return "role1"


@pytest.fixture
def layer_name() -> str:
    return "a_layer"


def test_update_ranges_misuse_cases(runner, role_name: str, layer_name: str) -> None:
    result = runner.invoke(main, ["--schema", layer_name])
    assert "Sorry" in result.output
    assert result.exit_code == 1, f"Output: {result.output}"

    result = runner.invoke(main, ["--cleanup", layer_name])
    assert "Sorry" in result.output
    assert result.exit_code == 1, f"Output: {result.output}"

    result = runner.invoke(main, ["--read-role", role_name])
    assert "Use `datacube user`" in result.output
    assert result.exit_code == 1, f"Output: {result.output}"

    result = runner.invoke(main, ["--write-role", role_name])
    assert "Use `datacube user`" in result.output
    assert result.exit_code == 1, f"Output: {result.output}"

    result = runner.invoke(main, ["--views", "--cleanup"])
    assert "Sorry" in result.output
    assert result.exit_code == 1, f"Output: {result.output}"

    result = runner.invoke(main, ["--views", layer_name])
    assert "Sorry" in result.output
    assert result.exit_code == 1, f"Output: {result.output}"

    result = runner.invoke(main, ["--views", "--schema"])
    assert "Sorry" in result.output
    assert result.exit_code == 1, f"Output: {result.output}"


def test_run_sql(minimal_dc) -> None:
    minimal_dc.index.environment.index_driver = "postgres"
    assert not run_sql(minimal_dc, "no_such_directory")

    assert not run_sql(minimal_dc, "templates")

    assert not run_sql(minimal_dc, "ows_schema/grants/read_only")


def _make_mock_layer(dataset_count: int) -> MagicMock:
    layer = MagicMock()
    layer.name = "empty_layer"
    layer.time_resolution.value = "day"
    layer.time_resolution.is_solar.return_value = False
    layer.time_resolution.is_subday.return_value = False
    layer.product_names = ["empty_product"]
    layer.local_env._name = "default"
    product = MagicMock()
    product.id = 1
    layer.products = [product]
    layer.dc.index.datasets.count.return_value = dataset_count
    return layer


@contextmanager
def _fake_sqlconn(conn: MagicMock) -> Generator[MagicMock]:
    yield conn


def test_postgis_create_range_entry_empty_product() -> None:
    layer = _make_mock_layer(dataset_count=0)
    conn = MagicMock()
    txn = MagicMock()
    conn.begin.return_value = txn
    cache: dict[LayerSignature, list[str]] = {}

    with (
        patch(
            "datacube_ows.index.postgis.product_ranges.get_sqlconn",
            return_value=_fake_sqlconn(conn),
        ),
        patch(
            "datacube_ows.index.postgis.product_ranges.get_driver_name",
            return_value="psycopg2",
        ),
        patch("datacube_ows.index.postgis.product_ranges.build_bboxes") as build_bboxes,
    ):
        postgis_create_range_entry(layer, cache)

    build_bboxes.assert_not_called()
    executed_sqls = [str(call.args[0]) for call in conn.execute.call_args_list]
    assert not any("array_agg" in sql for sql in executed_sqls)
    compiled = conn.execute.call_args_list[-1].args[0].compile()
    assert "UPDATE ows.layer_ranges" in str(compiled)
    assert compiled.params["dates"] == []
    assert compiled.params["bboxes"] == {}
    assert compiled.params["lat_min"] == 0
    txn.commit.assert_called_once()
    expected_meta = LayerSignature(
        time_res="day",
        products=("empty_product",),
        env="default",
        datasets=0,
    )
    assert cache == {expected_meta: ["empty_layer"]}


def test_postgis_create_range_entry_null_array_agg_and_no_bboxes() -> None:
    layer = _make_mock_layer(dataset_count=1)
    conn = MagicMock()
    txn = MagicMock()
    conn.begin.return_value = txn

    def execute_side_effect(stmt, params=None):
        if "array_agg" in str(stmt):
            return [(None,), ([None],)]
        return []

    conn.execute.side_effect = execute_side_effect
    cache: dict[LayerSignature, list[str]] = {}

    with (
        patch(
            "datacube_ows.index.postgis.product_ranges.get_sqlconn",
            return_value=_fake_sqlconn(conn),
        ),
        patch(
            "datacube_ows.index.postgis.product_ranges.get_driver_name",
            return_value="psycopg2",
        ),
        patch(
            "datacube_ows.index.postgis.product_ranges.build_bboxes",
            return_value={},
        ),
    ):
        postgis_create_range_entry(layer, cache)

    compiled = conn.execute.call_args_list[-1].args[0].compile()
    assert "UPDATE ows.layer_ranges" in str(compiled)
    assert compiled.params["dates"] == []
    assert compiled.params["bboxes"] == {}
    assert compiled.params["lat_min"] == 0
    txn.commit.assert_called_once()
    assert cache == {}


def test_postgis_extent_for_layer_with_empty_product() -> None:
    prod1 = MagicMock()
    prod2 = MagicMock()
    geom = MagicMock()
    crs = MagicMock()

    layer = MagicMock()
    layer.products = [prod1, prod2]
    layer.dc.index.products.spatial_extent.side_effect = [geom, None]
    assert extent_for_layer(layer, crs) is geom

    layer.products = [prod2, prod1]
    layer.dc.index.products.spatial_extent.side_effect = [None, geom]
    assert extent_for_layer(layer, crs) is geom

    layer.products = [prod2]
    layer.dc.index.products.spatial_extent.side_effect = [None]
    assert extent_for_layer(layer, crs) is None


def test_postgres_create_range_entry_empty_product() -> None:
    layer = _make_mock_layer(dataset_count=0)
    conn = MagicMock()
    txn = MagicMock()
    conn.begin.return_value = txn
    cache: dict[LayerSignature, list[str]] = {}

    with (
        patch(
            "datacube_ows.index.postgres.product_ranges.get_sqlconn",
            return_value=_fake_sqlconn(conn),
        ),
        patch(
            "datacube_ows.index.postgres.product_ranges.get_driver_name",
            return_value="psycopg2",
        ),
        patch("datacube_ows.index.postgres.product_ranges.mv_search") as mv_search,
    ):
        postgres_create_range_entry(layer, cache)

    mv_search.assert_not_called()
    executed_sqls = [str(call.args[0]) for call in conn.execute.call_args_list]
    assert not any("st_extent" in sql for sql in executed_sqls)
    assert not any("array_agg" in sql for sql in executed_sqls)
    compiled = conn.execute.call_args_list[-1].args[0].compile()
    assert "UPDATE ows.layer_ranges" in str(compiled)
    assert compiled.params["dates"] == []
    assert compiled.params["bboxes"] == {}
    assert compiled.params["lat_min"] == 0
    txn.commit.assert_called_once()
    expected_meta = LayerSignature(
        time_res="day",
        products=("empty_product",),
        env="default",
        datasets=0,
    )
    assert cache == {expected_meta: ["empty_layer"]}


def test_postgres_create_range_entry_null_array_agg() -> None:
    layer = _make_mock_layer(dataset_count=1)
    conn = MagicMock()
    txn = MagicMock()
    conn.begin.return_value = txn

    def execute_side_effect(stmt, params=None):
        if "array_agg" in str(stmt):
            return [(None,), ([None],)]
        return []

    conn.execute.side_effect = execute_side_effect
    cache: dict[LayerSignature, list[str]] = {}

    with (
        patch(
            "datacube_ows.index.postgres.product_ranges.get_sqlconn",
            return_value=_fake_sqlconn(conn),
        ),
        patch(
            "datacube_ows.index.postgres.product_ranges.get_driver_name",
            return_value="psycopg2",
        ),
        patch(
            "datacube_ows.index.postgres.product_ranges.mv_search",
            return_value=None,
        ),
    ):
        postgres_create_range_entry(layer, cache)

    txn.commit.assert_called_once()
    assert len(cache) == 1
