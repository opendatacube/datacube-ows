# See https://opendatacube.org for more information.
#
# Copyright (c) 2017-2024 OWS Contributors
# SPDX-License-Identifier: Apache-2.0


#
#  Note this is NOT the configuration file!
#
#  This is a Python module containing the classes and functions used to load and parse configuration files.
#
#  Refer to the documentation for information on how to configure datacube_ows.
#
from __future__ import annotations

import contextlib
import datetime
import enum
import json
import logging
import math
import os
from collections.abc import Mapping
from enum import Enum
from threading import Lock
from typing import Any, cast, override

import numpy
from datacube import Datacube
from datacube.cfg import ODCConfig
from odc.geo import CRS, CRSError
from ows import Version
from slugify import slugify
from sqlalchemy.exc import OperationalError

from datacube_ows.config_utils import (
    ConfigException,
    FlagProductBands,
    FunctionWrapper,
    ODCInitException,
    OWSConfigEntry,
    OWSEntryNotFound,
    OWSExtensibleConfigEntry,
    OWSFlagBand,
    OWSMetadataConfig,
    cfg_expand,
    get_file_loc,
    import_python_obj,
    load_json_obj,
)
from datacube_ows.index.api import ows_index
from datacube_ows.ogc_utils import create_geobox
from datacube_ows.resource_limits import OWSResourceManagementRules, parse_cache_age
from datacube_ows.styles import StyleDef
from datacube_ows.tile_matrix_sets import TileMatrixSet
from datacube_ows.time_utils import local_solar_date_range
from datacube_ows.utils import (
    group_by_begin_datetime,
    group_by_mosaic,
    group_by_solar,
    group_by_utc_day,
)

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable

    from babel.messages.catalog import Catalog
    from datacube.api.query import GroupBy
    from datacube.cfg import ODCEnvironment
    from datacube.model import Measurement, Product
    from odc.geo.geobox import GeoBox

    from datacube_ows.config_utils import CFG_DICT, RAW_CFG, F
    from datacube_ows.index.api import LayerExtent, OWSAbstractIndex

_LOG: logging.Logger = logging.getLogger(__name__)


class Sources(enum.Enum):
    READ_JSON_FILE = 0
    LOAD_PYTHON_OBJECT = 1
    READ_RAW_JSON = 2


def read_config(path: str | None = None) -> CFG_DICT:
    """
    Read the OWS configuration and perform expansions.

    Returns either a CFG_DICT suitable for passing to the OWSConfig constructor,
    or raises a ConfigException.

    :param path: A str path descriptor.  If None or not set, reads path
                 from the $DATACUBE_OWS_CFG environment variable.
    """
    cwd = None
    if path:
        cfg_env: str | None = path
    else:
        cfg_env = os.environ.get("DATACUBE_OWS_CFG")

    if not cfg_env:
        raise ConfigException("DATACUBE_OWS_CFG environment variable not set. ")
    if "/" in cfg_env or cfg_env.endswith(".json"):
        # Looks like a URL or file path
        src = Sources.READ_JSON_FILE
    elif "." in cfg_env:
        # Looks like a python object
        src = Sources.LOAD_PYTHON_OBJECT
    elif cfg_env.startswith("{"):
        # Looks like raw JSON
        src = Sources.READ_RAW_JSON
    else:
        # ?? - Default to parsing as a json file.
        src = Sources.READ_JSON_FILE

    if src == Sources.READ_JSON_FILE:
        # Attempt to load as JSON file from file system or S3
        try:
            cfg = load_json_obj(cfg_env)
            cwd = get_file_loc(cfg_env)
        except (FileNotFoundError, PermissionError) as e:
            raise ConfigException(
                f"Could not open json config file {cfg_env}: {e}"
            ) from None
        except json.JSONDecodeError as e:
            raise ConfigException(
                f"Could not parse json config file {cfg_env}: {e}"
            ) from None
    elif src == Sources.LOAD_PYTHON_OBJECT:
        # Attempt to import a python object.
        cfg = import_python_obj(cfg_env)
    else:
        # Attempt to read raw JSON config
        try:
            cfg = json.loads(cfg_env)
        except json.JSONDecodeError as e:
            raise ConfigException(f"Could not parse raw json config: {e}") from None

    if not isinstance(cfg, dict):
        raise ConfigException(
            f"Unexpended top level config must be a dict: {cfg!r} ({cfg.__class__.__name__})"
        )
    expansion = cfg_expand(cfg, cwd=cwd)
    if not isinstance(expansion, dict):
        raise ConfigException(
            f"Top level config must be a dict: {expansion!r} ({expansion.__class__.__name__})"
        )
    return expansion


class BandIndex(OWSMetadataConfig):
    METADATA_DEFAULT_BANDS = True
    METADATA_TITLE = False
    METADATA_ABSTRACT = False

    def __init__(self, layer: OWSNamedLayer, band_cfg: CFG_DICT | None) -> None:
        if band_cfg is None:
            band_cfg = {}
        super().__init__(band_cfg)
        self.band_cfg = cast("dict[str, list[str]]", band_cfg)
        self.layer = layer
        self.layer_name = layer.name
        self.parse_metadata(band_cfg)
        self._idx: dict[str, str] = {}
        self.add_aliases(self.band_cfg)
        self.declare_unready("_nodata_vals")
        self.declare_unready("measurements")
        self.declare_unready("_dtypes")

    @override
    def global_config(self) -> OWSConfig:
        return self.layer.global_config()

    @override
    def get_obj_label(self) -> str:
        return self.layer.get_obj_label() + ".bands"

    def add_aliases(self, cfg: dict[str, list[str]]) -> None:
        for b, aliases in cfg.items():
            if b in self._idx:
                raise ConfigException(
                    f"Duplicate band name/alias: {b} in layer {self.layer_name}"
                )
            self._idx[b] = b
            for a in aliases:
                if a != b and a in self._idx:
                    raise ConfigException(
                        f"Duplicate band name/alias: {a} in layer {self.layer_name}"
                    )
                self._idx[a] = b

    @override
    def make_ready(self, *args: Any, **kwargs: Any) -> None:
        def floatify_nans(inp: float | int | str) -> float | int:
            if isinstance(inp, str) and inp == "nan":
                return float(inp)
            if isinstance(inp, str):
                raise ValueError("Invalid nodata value: {inp}")
            return inp

        default_to_all = not bool(self._raw_cfg)
        # pylint: disable=attribute-defined-outside-init
        self.measurements: dict[str, Measurement] = {}
        self._nodata_vals: dict[str, int | float] = {}
        self._dtypes: dict[str, numpy.dtype] = {}
        first_product = True
        for product in self.layer.products:
            if first_product and default_to_all:
                native_bands = self.layer.dc.list_measurements().loc[product.name]
                for b in native_bands.index:
                    self.band_cfg[b] = [b]
                self.add_aliases(self.band_cfg)
            try:
                prod_measurements = cast(
                    "dict[str, Measurement]",
                    product.lookup_measurements(list(self.band_cfg.keys())),
                )
                if first_product:
                    self.measurements = prod_measurements
                    self._nodata_vals = {
                        name: floatify_nans(model.nodata)
                        for name, model in self.measurements.items()
                    }
                    self._dtypes = {
                        name: numpy.dtype(model.dtype)
                        for name, model in self.measurements.items()
                    }
                else:
                    for k in prod_measurements:
                        nodata = self._nodata_vals[k]
                        if (
                            numpy.isnan(nodata)
                            and not numpy.isnan(
                                floatify_nans(prod_measurements[k].nodata)
                            )
                        ) or (
                            not numpy.isnan(nodata)
                            and prod_measurements[k].nodata != nodata
                        ):
                            raise ConfigException(
                                f"Nodata value mismatch between products for band {k} in multiproduct layer {self.layer_name}"
                            )
                        if prod_measurements[k].dtype != self._dtypes[k]:
                            raise ConfigException(
                                f"Data type mismatch between products for band {k} in multiproduct layer {self.layer_name}"
                            )
            except KeyError as e:
                raise ConfigException(
                    f"Product {product.name} in layer {self.layer_name} is missing band {e}"
                ) from None
            first_product = False
        super().make_ready(*args, **kwargs)

    def band(self, name_alias: str) -> str:
        if name_alias in self._idx:
            return self._idx[name_alias]
        raise ConfigException(
            f"Unknown band name/alias: {name_alias} in layer {self.layer_name}"
        )

    def locale_band(self, name_alias: str) -> str:
        try:
            return self.band(name_alias)
        except ConfigException:
            pass
        for b in self.band_cfg:
            if name_alias == self.band_label(b):
                return b
        raise ConfigException(f"Unknown band: {name_alias} in layer {self.layer_name}")

    def band_label(self, name_alias: str, canonical: bool = False) -> str:
        canonical_name = self.band(name_alias)
        if canonical:
            return canonical_name
        return cast("str", self.read_local_metadata(canonical_name))

    def nodata_val(self, name_alias: str) -> float | int:
        name = self.band(name_alias)
        return self._nodata_vals[name]

    def dtype_val(self, name_alias: str) -> numpy.dtype:
        name = self.band(name_alias)
        return self._dtypes[name]

    def dtype_size(self, name_alias: str) -> int:
        return self.dtype_val(name_alias).itemsize

    def band_labels(self, canonical: bool = False) -> list[str]:
        return [self.band_label(b, canonical=canonical) for b in self.band_cfg]

    def band_nodata_vals(self) -> list[int | float]:
        return [self.nodata_val(b) for b in self.band_cfg if b in self.band_cfg]


class AttributionCfg(OWSConfigEntry):
    def __init__(self, cfg: CFG_DICT, owner: OWSConfig | OWSLayer) -> None:
        super().__init__(cfg)
        self.owner = owner
        self.url = cast("str | None", cfg.get("url"))
        logo = cast("dict[str, str] | None", cfg.get("logo"))
        if not self.title and not self.url and not logo:
            raise ConfigException(
                "At least one of title, url and logo is required in an attribution definition"
            )
        if not logo:
            self.logo_width: int | None = None
            self.logo_height: int | None = None
            self.logo_url: str | None = None
            self.logo_fmt: str | None = None
        else:
            self.logo_width = None if logo.get("width") is None else int(logo["width"])
            self.logo_height = (
                None if logo.get("height") is None else int(logo["height"])
            )
            self.logo_url = logo.get("url")
            self.logo_fmt = logo.get("format")
            if not self.logo_url or not self.logo_fmt:
                raise ConfigException(
                    "url and format must both be specified in an attribution logo."
                )

    @property
    def title(self) -> str:
        return self.owner.attribution_title  # ????

    @classmethod
    def parse(
        cls, cfg: CFG_DICT | None, owner: OWSConfig | OWSLayer
    ) -> AttributionCfg | None:
        if not cfg:
            return None
        return cls(cfg, owner)


class SuppURL(OWSConfigEntry):
    @classmethod
    def parse_list(cls, cfg: list[dict[str, str]] | None) -> list[SuppURL]:
        if not cfg:
            return []
        return [cls(u) for u in cfg]

    def __init__(self, cfg: dict[str, str]) -> None:
        super().__init__(cast("RAW_CFG", cfg))
        self.url = cfg["url"]
        self.format = cfg["format"]


class OWSLayer(OWSMetadataConfig):
    METADATA_KEYWORDS = True
    METADATA_ATTRIBUTION = True

    named = False

    def __init__(
        self,
        cfg: CFG_DICT,
        object_label: str,
        parent_layer: OWSLayer | None = None,
        **kwargs,
    ) -> None:
        super().__init__(cfg, **kwargs)
        self.object_label = object_label
        self.global_cfg: OWSConfig = kwargs["global_cfg"]
        self.parent_layer = parent_layer
        self._cached_local_env: ODCEnvironment | None = None
        self._cached_dc: Datacube | None = None
        self.parse_metadata(cfg)
        # Do we have a local ODC environment override?
        local_env = cfg.get("env")
        if local_env is not None:
            self._local_env = ODCConfig.get_environment(env=str(local_env))
        # Inherit or override attribution
        if "attribution" in cfg:
            self.attribution = AttributionCfg.parse(
                cast("CFG_DICT | None", cfg.get("attribution")), self
            )
        elif parent_layer:
            self.attribution = cast("OWSLayer", self.parent_layer).attribution
        else:
            self.attribution = self.global_cfg.attribution

    @property
    def local_env(self) -> ODCEnvironment:
        # If we have cached inherited environment, use it.
        if self._cached_local_env:
            return self._cached_local_env

        # If we have our own custom environment, use it.
        if hasattr(self, "_local_env") and self._local_env is not None:
            return self._local_env

        # If we have a parent layer, then it's their problem.
        if self.parent_layer:
            # remember, so we don't have to ask our parent layer again.  As a layer we must learn to adult.
            self._cached_local_env = self.parent_layer.local_env
        else:
            # If we have no parent layer, then we have to ask the global government.
            # and remember, so we don't have to deal with the global government again.
            self._cached_local_env = self.global_cfg.default_env

        return self._cached_local_env

    @property
    def dc(self) -> Datacube:
        # If we have cached inherited datacube, use it.
        if self._cached_dc:
            return self._cached_dc

        # If we have our own custom dc, use it.
        if hasattr(self, "_dc"):
            # pylint: disable=access-member-before-definition
            return self._dc  # type: ignore[has-type]

        # If we have our own custom environment, try to make a Datacube from it:
        if hasattr(self, "_local_env") and self._local_env is not None:
            try:
                self._dc = Datacube(env=self._local_env, app=self.global_cfg.odc_app)
                return self._dc
            except OperationalError:
                raise
            except Exception as e:
                raise ODCInitException(str(e)) from None

        # If we have a parent layer, then it's their problem.
        if self.parent_layer:
            # remember, so we don't have to ask our parent layer again.  As a layer we must learn to adult.
            self._cached_dc = self.parent_layer.dc
        else:
            # If we have no parent layer, then we have to ask the global government.
            # and remember, so we don't have to deal with the global government again.
            self._cached_dc = self.global_cfg.dc

        return self._cached_dc

    def ows_index(self) -> OWSAbstractIndex:
        return ows_index(self.dc)

    @override
    def global_config(self) -> OWSConfig:
        return self.global_cfg

    @override
    def can_inherit_from(self) -> OWSConfig | OWSLayer:
        if self.parent_layer:
            return self.parent_layer
        return self.global_cfg

    @override
    def get_obj_label(self) -> str:
        return self.object_label

    def layer_count(self) -> int:
        return 0

    def unready_layer_count(self) -> int:
        return 0

    @override
    def __str__(self) -> str:
        return f"OWSLayer Config: {self.title}"


class OWSFolder(OWSLayer):
    def __init__(
        self,
        cfg: CFG_DICT,
        global_cfg: OWSConfig,
        parent_layer: OWSFolder | None = None,
        sibling: int = 0,
        **kwargs,
    ) -> None:
        if "label" in cfg:
            obj_lbl = f"folder.{cfg['label']}"
        elif parent_layer:
            obj_lbl = f"{parent_layer.object_label}.{sibling}"
        else:
            obj_lbl = f"folder.{sibling}"
        if obj_lbl in global_cfg.folder_index:
            raise ConfigException(f"Duplicate folder label: {obj_lbl}")
        super().__init__(
            cfg,
            parent_layer=parent_layer,
            object_label=obj_lbl,
            global_cfg=global_cfg,
            **kwargs,
        )
        self.slug_name = slugify(self.title, separator="_")
        self.unready_layers: list[OWSLayer] = []
        self.child_layers: list[OWSLayer] = []
        if "layers" not in cfg:
            raise ConfigException(f"No layers section in folder layer {self.title}")
        child = 0
        for lyr_cfg in cast("list[RAW_CFG]", cfg["layers"]):
            if isinstance(lyr_cfg, dict):
                try:
                    lyr = parse_ows_layer(
                        lyr_cfg, global_cfg=global_cfg, parent_layer=self, sibling=child
                    )
                    self.unready_layers.append(lyr)
                except ConfigException as e:
                    _LOG.error(
                        "Could not parse layer (%s): %s",
                        lyr_cfg.get("name", lyr_cfg.get("title", "??")),
                        str(e),
                    )
                child += 1
            else:
                _LOG.error(
                    "Non-dictionary where dictionary expected - check for trailing comma? %s...",
                    repr(lyr_cfg)[0:50],
                )
        global_cfg.folder_index[obj_lbl] = self

    @override
    def unready_layer_count(self) -> int:
        return sum([l.layer_count() for l in self.unready_layers])  # noqa: E741

    @override
    def layer_count(self) -> int:
        return sum([l.layer_count() for l in self.child_layers])  # noqa: E741

    @override
    def make_ready(self, *args, **kwargs) -> None:
        still_unready = []
        for lyr in self.unready_layers:
            try:
                lyr.make_ready(*args, **kwargs)
                self.child_layers.append(lyr)
            except ConfigException as e:
                _LOG.error("Could not load layer %s: %s", lyr.title, str(e))
                still_unready.append(lyr)
        self.unready_layers = still_unready
        super().make_ready(*args, **kwargs)

    @override
    def __repr__(self) -> str:
        return f"OWS Folder <{self.title}>"


class TimeRes(Enum):
    SUBDAY = "subday"
    SOLAR = "solar"
    UTC = "utc"
    SUMMARY = "summary"

    def is_subday(self) -> bool:
        return self == self.SUBDAY

    def is_solar(self) -> bool:
        return self == self.SOLAR

    def is_summary(self) -> bool:
        return self == self.SUMMARY

    def is_utc(self) -> bool:
        return self == self.UTC

    def is_grouped_day(self) -> bool:
        return self in (self.SOLAR, self.UTC)

    def allow_mosaic(self) -> bool:
        return not self.is_subday()

    @classmethod
    def parse(cls, cfg: str | None) -> TimeRes | None:
        if cfg is None:
            cfg = "solar"
        elif cfg == "raw":
            _LOG.warning(
                "The 'raw' time resolution type is deprecated.  Please use 'solar'."
            )
            cfg = "solar"
        elif cfg in ("day", "month", "year"):
            _LOG.warning(
                "The '%s' time resolution type is deprecated.  Please use 'summary'.",
                cfg,
            )
            cfg = "summary"
        try:
            return cls(cfg)
        except ValueError:
            return None

    def search_times(
        self, t: datetime.datetime | datetime.date, geobox: GeoBox | None = None
    ) -> datetime.datetime | tuple[datetime.datetime, datetime.datetime]:
        if self.is_utc():
            date: datetime.date = (
                t if isinstance(t, datetime.date) else t.astimezone(datetime.UTC).date()
            )
            return (
                datetime.datetime.combine(
                    date, datetime.time(0, 0, 0), tzinfo=datetime.UTC
                ),
                datetime.datetime.combine(
                    date, datetime.time(23, 59, 59), tzinfo=datetime.UTC
                ),
            )
        if self.is_solar():
            if geobox is None:
                raise ValueError(
                    "Solar time resolution search_times requires a geobox."
                )
            return local_solar_date_range(geobox, t)
        if self.is_subday():
            # For subday products, return a single start datetime instead of a range.
            # mv_index will expand this to a one-second search range.
            # This prevents users from having to always use the full ISO timestamp in queries.
            assert isinstance(t, datetime.datetime)
            return t
        # For summary products, return a single start date instead of a range.
        # mv_index will expand this to a one-day search range
        # This allows data with overlapping time periods to be resolved by start date.
        assert isinstance(t, datetime.date)
        return datetime.datetime.combine(t, datetime.time(), datetime.UTC)

    def dataset_groupby(
        self, product_names: list[str] | None = None, is_mosaic: bool = False
    ) -> GroupBy:
        if self.is_subday():
            return group_by_begin_datetime(product_names, truncate_dates=False)
        if is_mosaic:
            return group_by_mosaic(product_names)
        if self.is_solar():
            return group_by_solar(product_names)
        if self.is_utc():
            return group_by_utc_day(product_names)
        return group_by_begin_datetime(product_names)


DEF_TIME_LATEST = "latest"
DEF_TIME_EARLIEST = "earliest"


class OWSNamedLayer(OWSExtensibleConfigEntry, OWSLayer):
    INDEX_KEYS = ["layer"]
    named = True
    multi_product: bool = False

    def __init__(
        self,
        cfg: CFG_DICT,
        global_cfg: OWSConfig,
        parent_layer: OWSFolder | None = None,
        **kwargs,
    ) -> None:
        name = cast("str", cfg["name"])
        super().__init__(
            cfg,
            object_label=f"layer.{name}",
            global_cfg=global_cfg,
            parent_layer=parent_layer,
            keyvals={"layer": name},
            **kwargs,
        )
        self.name = name
        cfg = cast("CFG_DICT", self._raw_cfg)
        self.hide = False
        try:
            self.parse_product_names(cfg)
            if len(self.low_res_product_names) not in (0, len(self.product_names)):
                raise ConfigException(
                    f"Lengths of product_names and low_res_product_names do not match in layer {self.name}"
                )
            for prod_name in self.product_names:
                if "__" in prod_name:
                    # I think this was for subproducts which are currently broken
                    raise ConfigException(
                        "Product names cannot contain a double underscore '__'."
                    )
        except IndexError:
            raise ConfigException(
                f"No products declared in layer {self.name}"
            ) from None
        except KeyError as e:
            raise ConfigException(
                f"Required product names entry ({e!s}) missing in named layer {self.name}"
            ) from None
        self.declare_unready("products")
        self.declare_unready("low_res_products")
        self.declare_unready("product")
        self.declare_unready("definition")

        load_driver = cfg.get("load_driver")
        if load_driver is None:
            self.load_driver: str = global_cfg.load_driver
        elif load_driver in ["rio", "legacy"]:
            self.load_driver = load_driver
        else:
            raise ConfigException(
                f"Invalid load_driver: {load_driver} Please use 'rio' or 'legacy' (or None to use the global setting)"
            )

        if global_cfg.user_band_math_extension:
            self.user_band_math = bool(cfg.get("user_band_math", False))
        else:
            self.user_band_math = False
        tr = TimeRes.parse(cast("str | None", cfg.get("time_resolution")))
        if not tr:
            raise ConfigException(
                f"Invalid time resolution value {cfg['time_resolution']} in named layer {self.name}"
            )
        self.time_resolution: TimeRes = tr
        self.mosaic_date_func: FunctionWrapper | None = None
        if "mosaic_date_func" in cfg:
            self.mosaic_date_func = FunctionWrapper(
                self, cast("CFG_DICT", cfg["mosaic_date_func"])
            )
        if self.mosaic_date_func and not self.time_resolution.allow_mosaic():
            raise ConfigException(
                f"Mosaic date function not supported for {self.time_resolution} time resolution."
            )
        dtr: str = cast("str", cfg.get("default_time", DEF_TIME_LATEST))
        if dtr in (DEF_TIME_LATEST, DEF_TIME_EARLIEST):
            self.default_time_rule: str | datetime.datetime | datetime.date = dtr
        else:
            try:
                if self.time_resolution.is_subday():
                    self.default_time_rule = datetime.datetime.fromisoformat(dtr)
                else:
                    self.default_time_rule = datetime.date.fromisoformat(dtr)
            except ValueError:
                raise ConfigException(
                    f"Invalid default_time value in named layer {self.name} ({dtr})"
                ) from None
        self.time_axis = cast("CFG_DICT | None", cfg.get("time_axis"))
        if self.time_axis:
            if self.time_resolution.is_subday():
                raise ConfigException(
                    "Regular time axis is not supported for sub-day time resolutions"
                )
            self.regular_time_axis = True
            if "time_interval" not in self.time_axis:
                raise ConfigException("No time_interval supplied in time_axis")
            time_axis_interval = self.time_axis["time_interval"]
            if isinstance(time_axis_interval, int):
                self.time_axis_interval: int = time_axis_interval
            else:
                raise ConfigException("time_interval must be an integer")
            if self.time_axis_interval <= 0:
                raise ConfigException("time_interval must be greater than zero")
            time_axis_start = cast("str | None", self.time_axis.get("start_date"))
            time_axis_end = cast("str | None", self.time_axis.get("end_date"))
            if time_axis_start is None:
                self.time_axis_start: datetime.date | None = None
            else:
                try:
                    self.time_axis_start = datetime.date.fromisoformat(time_axis_start)
                except ValueError:
                    raise ConfigException(
                        "time_axis start_date is not a valid ISO format date string"
                    ) from None
            if time_axis_end is None:
                self.time_axis_end: datetime.date | None = None
            else:
                try:
                    self.time_axis_end = datetime.date.fromisoformat(time_axis_end)
                except ValueError:
                    raise ConfigException(
                        "time_axis end_date is not a valid ISO format date string"
                    ) from None
            if (
                self.time_axis_end is not None
                and self.time_axis_start is not None
                and self.time_axis_end < self.time_axis_start
            ):
                raise ConfigException(
                    "time_axis end_date must be greater than or equal to the start_date if both are provided"
                )
        else:
            self.regular_time_axis = False
            self.time_axis_interval = 0
            self.time_axis_start = None
            self.time_axis_end = None

        self.dynamic = cfg.get("dynamic", False)

        self.bypass_spatial_search = bool(cfg.get("bypass_spatial_search"))
        self._ranges: LayerExtent | None = None
        self.bboxes: CFG_DICT = {}
        self.default_time: datetime.datetime | datetime.date | None = None
        self.band_idx = BandIndex(self, cast("CFG_DICT", cfg.get("bands")))
        self.cfg_native_resolution = cast(
            "tuple[int | float, int | float] | None", cfg.get("native_resolution")
        )
        self.cfg_native_crs = cast("str", cfg.get("native_crs"))
        self.declare_unready("resolution_x")
        self.declare_unready("resolution_y")
        self.resource_limits = OWSResourceManagementRules(
            self.global_cfg,
            cast("CFG_DICT", cfg.get("resource_limits", {})),
            f"Layer {self.name}",
        )
        try:
            self.parse_flags(cast("CFG_DICT", cfg.get("flags", {})))
            self.declare_unready("all_flag_band_names")
        except KeyError as e:
            raise ConfigException(
                f"Missing required config ({e!s}) in flags section for layer {self.name}"
            ) from None
        try:
            self.parse_image_processing(cast("CFG_DICT", cfg["image_processing"]))
        except KeyError as e:
            raise ConfigException(
                f"Missing required config ({e!s}) in image processing section for layer {self.name}"
            ) from None
        self.identifiers = cast("dict[str, str]", cfg.get("identifiers", {}))
        for auth in self.identifiers:
            if auth not in self.global_cfg.authorities:
                raise ConfigException(
                    f"Identifier with non-declared authority: {auth} in layer {self.name}"
                )
        self.parse_urls(cast("CFG_DICT", cfg.get("urls", {})))
        self.parse_feature_info(cast("CFG_DICT", cfg.get("feature_info", {})))
        self.feature_info_include_utc_dates = cfg.get("feature_info_url_dates", False)
        if "patch_url_function" in cfg:
            self.patch_url: FunctionWrapper | None = FunctionWrapper(
                self, cast("CFG_DICT", cfg["patch_url_function"])
            )
        else:
            self.patch_url = None
        try:
            self.parse_styling(cast("CFG_DICT", cfg["styling"]))
        except KeyError as e:
            raise ConfigException(
                f"Missing required config item {e} in styling section for layer {self.name}"
            ) from None

        if self.global_cfg.wcs:
            try:
                self.parse_wcs(cast("CFG_DICT | bool", cfg.get("wcs", {})))
            except KeyError as e:
                raise ConfigException(
                    f"Missing required config item {e} in wcs section for layer {self.name}"
                ) from None

        #       Sub-products have been broken for some time.
        #        sub_prod_cfg = cfg.get("sub_products", {})
        #        self.sub_product_label = sub_prod_cfg.get("label")
        #        if "extractor" in sub_prod_cfg:
        #            self.sub_product_extractor = FunctionWrapper(self, sub_prod_cfg["extractor"])
        #        else:
        #            self.sub_product_extractor = None
        # And finally, add to the global product index.
        existing = self.global_cfg.layer_index.get(self.name)
        if existing and existing != self:
            raise ConfigException(f"Duplicate layer name: {self.name}")
        self.global_cfg.layer_index[self.name] = self

    def time_axis_representation(self) -> str:
        if self.regular_time_axis:
            start, end = self.time_range(self.ranges)
            return f"{start.isoformat()}/{end.isoformat()}/P{self.time_axis_interval}D"
        return ""

    # pylint: disable=attribute-defined-outside-init
    @override
    def make_ready(self, *args: Any, **kwargs: Any) -> None:
        self.products: list[Product] = []
        self.low_res_products: list[Product] = []
        for i, prod_name in enumerate(self.product_names):
            low_res_prod_name = (
                self.low_res_product_names[i] if self.low_res_product_names else None
            )
            product = self.dc.index.products.get_by_name(prod_name)
            if not product:
                raise ConfigException(
                    f"Could not find product {prod_name} in datacube for layer {self.name}"
                )
            self.products.append(product)
            if low_res_prod_name:
                product = self.dc.index.products.get_by_name(low_res_prod_name)
                if not product:
                    raise ConfigException(
                        f"Could not find product {low_res_prod_name} in datacube for layer {self.name}"
                    )
                self.low_res_products.append(product)
        self.product = self.products[0]
        self.definition = self.product.definition
        ranges_ok = self.force_range_update()
        self.band_idx.make_ready()
        self.resource_limits.make_ready()
        self.all_flag_band_names: set[str] = set()
        for fb in self.flag_bands.values():
            fb.make_ready()
            if fb.pq_band in self.all_flag_band_names:
                raise ConfigException(f"Duplicate flag band name: {fb.pq_band}")
            self.all_flag_band_names.add(fb.pq_band)
        self.ready_image_processing()
        self.ready_native_specs()
        if self.global_cfg.wcs:
            self.ready_wcs()
        for style in self.styles:
            style.make_ready(*args, **kwargs)
        for fpb in self.allflag_productbands:
            fpb.make_ready(*args, **kwargs)
        if not self.multi_product:
            self.global_cfg.native_product_index[self.product_name] = self

        if not self.hide:
            super().make_ready(*args, **kwargs)

        if not ranges_ok:
            # Hide layers that are ready except that no ranges are available.
            _LOG.warning("Layer %s is ready but no ranges are available.", self.name)
            self.hide = True

    # pylint: disable=attribute-defined-outside-init
    def parse_image_processing(self, cfg: CFG_DICT) -> None:
        emf_cfg = cfg["extent_mask_func"]
        if isinstance(emf_cfg, dict | str):
            self.extent_mask_func = [FunctionWrapper(self, emf_cfg)]
        else:
            self.extent_mask_func = [
                FunctionWrapper(self, emf)
                for emf in cast("list[CFG_DICT | str]", emf_cfg)
            ]
        self.raw_afb = cfg.get("always_fetch_bands", [])
        self.declare_unready("always_fetch_bands")
        self.solar_correction = bool(cfg.get("apply_solar_corrections", False))
        self.data_manual_merge = bool(cfg.get("manual_merge", False))
        if self.solar_correction and not self.data_manual_merge:
            raise ConfigException("Solar correction requires manual_merge.")
        if (
            self.data_manual_merge
            and not self.solar_correction
            and not self.multi_product
        ):
            _LOG.warning(
                "Manual merge is only recommended where solar correction is required and for multi-product layers."
            )

        if cfg.get("fuse_func"):
            if self.load_driver == "legacy":
                self.fuse_func: FunctionWrapper | str | None = FunctionWrapper(
                    self, cast("str | CFG_DICT", cfg["fuse_func"])
                )
            elif isinstance(cfg["fuse_func"], str):
                self.fuse_func = cfg["fuse_func"]
            else:
                raise ConfigException(
                    f"fuse_func must be a string for driver-based loads (in layer {self.name})"
                )
        else:
            self.fuse_func = None

    # pylint: disable=attribute-defined-outside-init
    def ready_image_processing(self) -> None:
        self.always_fetch_bands = [
            self.band_idx.band(b) for b in cast("list[str]", self.raw_afb)
        ]

    # pylint: disable=attribute-defined-outside-init
    def parse_feature_info(self, cfg: CFG_DICT) -> None:
        self.feature_info_include_utc_dates = bool(cfg.get("include_utc_dates", False))
        custom = cast("dict[str, CFG_DICT | str]", cfg.get("include_custom", {}))
        self.legacy_feature_info_custom_includes = {
            k: FunctionWrapper(self, v) for k, v in custom.items()
        }
        if self.legacy_feature_info_custom_includes:
            _LOG.warning(
                "In layer %s: The 'include_custom' directive is deprecated and will be removed in version 1.9. "
                "Please refer to the documentation for information on how to migrate your configuration "
                "to the new 'custom_includes' directive.",
                self.name,
            )
        custom = cast("dict[str, CFG_DICT | str | F]", cfg.get("custom_includes", {}))
        self.feature_info_custom_includes = {
            k: FunctionWrapper(self, v) for k, v in custom.items()
        }

    # pylint: disable=attribute-defined-outside-init
    def parse_flags(self, cfg: CFG_DICT) -> None:
        self.flag_bands = {}
        if cfg:
            if isinstance(cfg, dict):
                fb = OWSFlagBand(cfg, self)
                self.flag_bands[fb.pq_band] = fb
                _LOG.warning(
                    "Single flag bands not in a list is deprecated. Please refer to the documentation for the new format (layer %s)",
                    self.name,
                )
            else:
                for fb_cfg in cfg:
                    fb = OWSFlagBand(fb_cfg, self)
                    self.flag_bands[fb.pq_band] = fb
        pq_names_to_lowres_names: dict[list[str], list[str]] = {}
        for fb in self.flag_bands.values():
            pns = fb.pq_names
            lrpns = fb.pq_low_res_names
            if (
                pns in pq_names_to_lowres_names
                and pq_names_to_lowres_names[pns] != lrpns
            ):
                raise ConfigException(
                    f"Product name mismatch in flags section for layer {self.name}: product_names {pns} has multiple distinct low-res product names"
                )
            pq_names_to_lowres_names[pns] = lrpns
        # pylint: disable=dict-values-not-iterating
        self.allflag_productbands = FlagProductBands.build_list_from_flagbands(
            self.flag_bands.values(), self
        )

    # pylint: disable=attribute-defined-outside-init
    def parse_urls(self, cfg: CFG_DICT) -> None:
        self.feature_list_urls = SuppURL.parse_list(
            cast("list[dict[str, str]]", cfg.get("features", []))
        )
        self.data_urls = SuppURL.parse_list(
            cast("list[dict[str, str]]", cfg.get("data", []))
        )

    # pylint: disable=attribute-defined-outside-init
    def parse_styling(self, cfg: CFG_DICT) -> None:
        self.styles = []
        self.style_index = {}
        for scfg in cast("list[CFG_DICT]", cfg["styles"]):
            style = StyleDef(self, scfg)
            self.styles.append(style)
            self.style_index[style.name] = style
        if "default_style" in cfg:
            if cfg["default_style"] not in self.style_index:
                raise ConfigException(
                    f"Default style {cfg['default_style']} is not in the 'styles' for layer {self.name}"
                )
            self.default_style = self.style_index[cfg["default_style"]]
        else:
            self.default_style = self.styles[0]

    # pylint: disable=attribute-defined-outside-init
    def parse_wcs(self, cfg: CFG_DICT | bool) -> None:
        if cfg is False or not self.global_cfg.wcs:
            self.wcs = False
        else:
            self.wcs = not cast("CFG_DICT", cfg).get("disable", False)
        if not self.wcs:
            return
        assert isinstance(cfg, dict)
        if "native_resolution" in cfg:
            if not self.cfg_native_resolution:
                _LOG.warning(
                    "Specifying native_resolution in wcs section of layer %s is now deprecated, please move to "
                    "main layer section if required.",
                    self.name,
                )
                self.cfg_native_resolution = cast(
                    "tuple[int | float, int | float] | None",
                    cfg.get("native_resolution"),
                )
            else:
                _LOG.warning(
                    "Native_resolution in wcs section of layer %s ignored in favour of value in "
                    "main layer section.",
                    self.name,
                )

        # Native CRS
        if "native_crs" in cfg:
            if not self.cfg_native_crs:
                _LOG.warning(
                    "Specifying native_crs in wcs section of layer %s is now deprecated, please move to "
                    "main layer section if required",
                    self.name,
                )
                self.cfg_native_crs = cast("str", cfg["native_crs"])
            else:
                _LOG.warning(
                    "native_crs in wcs section of layer %s ignored in favour of value in "
                    "main layer section.",
                    self.name,
                )

        self.declare_unready("native_CRS")
        self.declare_unready("native_CRS_def")

        # Rectified Grids
        self.origin_x: int | float = 0
        self.origin_y: int | float = 0
        self.grid_high_x: int | float = 0
        self.grid_high_y: int | float = 0
        self.grids: dict = {}
        # Band management
        if cfg.get("default_bands"):
            _LOG.warning(
                "wcs section contains a 'default_bands' list.  WCS default_bands list is no longer supported. "
                "Functionally, the default behaviour is now to return all available bands (as mandated by "
                "the WCS2.x spec). "
            )

        # Native format
        if "native_format" in cfg:
            self.native_format = cfg["native_format"]
            if self.native_format not in self.global_cfg.wcs_formats_by_name:
                raise ConfigException(
                    f"WCS native format {self.native_format} for layer {self.name} is not in supported formats list"
                )
        else:
            self.native_format = self.global_cfg.native_wcs_format

    # pylint: disable=attribute-defined-outside-init
    def ready_native_specs(self) -> None:
        product_native_specs = self.product.definition.get(
            "load", self.product.definition.get("storage")
        )
        # Native CRS
        if product_native_specs is not None and "crs" in product_native_specs:
            # normalise CRS string to avoid case difference issues
            try:
                self.native_CRS = str(CRS(product_native_specs["crs"]))
            except CRSError:
                raise ConfigException(
                    f"Product {self.product_name} in layer {self.name} specifies an invalid CRS: {product_native_specs['crs']}"
                ) from None
            if self.cfg_native_crs == self.native_CRS:
                _LOG.debug(
                    "Native crs for layer %s is specified in ODC metadata and does not need to be specified in configuration",
                    self.name,
                )
            else:
                _LOG.warning(
                    "Native crs for layer %s is specified in config as %s - overridden to %s by ODC metadata",
                    self.name,
                    self.cfg_native_crs,
                    self.native_CRS,
                )
        else:
            self.native_CRS = self.cfg_native_crs

        if not self.native_CRS:
            raise ConfigException(f"No native CRS could be found for layer {self.name}")
        if self.native_CRS not in self.global_cfg.published_CRSs:
            raise ConfigException(
                f"Native CRS for product {self.product_name} in layer {self.name} ({self.native_CRS}) not in published CRSs"
            )
        self.native_CRS_def = self.global_cfg.published_CRSs[self.native_CRS]

        if product_native_specs is not None and "resolution" in product_native_specs:
            # Native Resolution
            self.resolution_x = product_native_specs["resolution"][
                self.native_CRS_def["horizontal_coord"]
            ]
            self.resolution_y = product_native_specs["resolution"][
                self.native_CRS_def["vertical_coord"]
            ]
        else:
            self.resolution_x = None
            self.resolution_y = None

        if self.resolution_x is None:
            if self.cfg_native_resolution is None:
                raise ConfigException(
                    f"No native resolution supplied for layer {self.name} with no "
                    "product-native resolution defined in ODC."
                )
            try:
                self.resolution_x, self.resolution_y = self.cfg_native_resolution
            except (TypeError, ValueError):
                raise ConfigException(
                    f"Invalid native resolution supplied for layer {self.name}"
                ) from None
        elif self.cfg_native_resolution:
            config_x, config_y = (float(r) for r in self.cfg_native_resolution)
            if math.isclose(
                config_x, float(self.resolution_x), rel_tol=1e-8
            ) and math.isclose(config_y, float(self.resolution_y), rel_tol=1e-8):
                _LOG.debug(
                    "Native resolution for layer %s is specified in ODC metadata and does not need to be specified in configuration",
                    self.name,
                )
            else:
                _LOG.warning(
                    "Native resolution for layer %s is specified in config as %s - overridden to (%.15f, %.15f) by ODC metadata",
                    self.name,
                    repr(self.cfg_native_resolution),
                    self.resolution_x,
                    self.resolution_y,
                )

    # pylint: disable=attribute-defined-outside-init
    def ready_wcs(self) -> None:
        if self.global_cfg.wcs and self.wcs:
            # Prepare Rectified Grids
            try:
                native_bounding_box = cast(
                    "dict[str, int | float]", self.bboxes[self.native_CRS]
                )
            except KeyError:
                if not self.global_cfg.called_from_update_ranges:
                    _LOG.warning(
                        "Layer: %s No bounding box in ranges for native CRS %s - rerun datacube-ows-update",
                        self.name,
                        self.native_CRS,
                    )
                return
            self.origin_x = native_bounding_box["left"]
            self.origin_y = native_bounding_box["bottom"]

            if abs(native_bounding_box["right"] - native_bounding_box["left"]) < abs(
                self.resolution_x
            ):
                raise ConfigException(
                    f"Native ({self.native_CRS}) bounding box on layer {self.name} has "
                    + (
                        "left {:.8f}, right {:.8f} ".format(
                            native_bounding_box["left"], native_bounding_box["right"]
                        )
                    )
                    + f"(diff {native_bounding_box['right'] - native_bounding_box['left']})"
                    + f", but horizontal resolution is {self.resolution_x:.8f}"
                )
            if abs(native_bounding_box["top"] - native_bounding_box["bottom"]) < abs(
                self.resolution_y
            ):
                raise ConfigException(
                    f"Native ({self.native_CRS}) bounding box on layer {self.name} has "
                    f"bottom {native_bounding_box['bottom']}, top "
                    f"{native_bounding_box['top']} (diff "
                    f"{native_bounding_box['top'] - native_bounding_box['bottom']}), "
                    f"but vertical resolution is {self.resolution_y}"
                )
            self.grid_high_x = abs(
                int(
                    (native_bounding_box["right"] - native_bounding_box["left"])
                    / self.resolution_x
                )
            )
            self.grid_high_y = int(
                (native_bounding_box["bottom"] - native_bounding_box["top"])
                / self.resolution_y
            )

            if self.grid_high_x <= 0:
                err_str = f"Grid High x is non-positive on layer {self.name}: native ({self.native_CRS}) extent: {native_bounding_box['left']},{native_bounding_box['right']}: x_res={self.resolution_x}"
                raise ConfigException(err_str)
            if self.grid_high_y <= 0:
                err_str = f"Grid High y is non-positive on layer {self.name}: native ({self.native_CRS}) extent: {native_bounding_box['bottom']},{native_bounding_box['top']}: y_res={self.resolution_y}"
                raise ConfigException(err_str)
            self.grids = {}
            for crs, _ in self.global_cfg.published_CRSs.items():
                if crs == self.native_CRS:
                    self.grids[crs] = {
                        "origin": (self.origin_x, self.origin_y),
                        "resolution": (self.resolution_x, self.resolution_y),
                    }
                else:
                    try:
                        bbox = cast("dict[str, int | float]", self.bboxes[crs])
                    except KeyError:
                        continue
                    self.grids[crs] = {
                        "origin": (bbox["left"], bbox["bottom"]),
                        "resolution": (
                            (bbox["right"] - bbox["left"]) / self.grid_high_x,
                            (bbox["top"] - bbox["bottom"]) / self.grid_high_y,
                        ),
                    }

    def parse_product_names(self, cfg: CFG_DICT):
        raise NotImplementedError()

    def parse_pq_names(self, cfg: CFG_DICT):
        raise NotImplementedError()

    def force_range_update(self) -> bool:
        try:
            self._ranges = self.ows_index().get_ranges(self)
            if self._ranges is None:
                self.bboxes = {}
                return False
        # pylint: disable=broad-except
        except Exception as e:
            if not self.global_cfg.called_from_update_ranges:
                _LOG.warning(
                    "get_ranges failed for layer %s: %s(%s)",
                    self.name,
                    e.__class__.__name__,
                    str(e),
                )
            self.bboxes = {}
            return False
        self.bboxes = self.extract_bboxes()
        if self.default_time_rule == DEF_TIME_EARLIEST:
            self.default_time = self._ranges.start_time
        elif (
            isinstance(self.default_time_rule, datetime.date)
            and self.default_time_rule in self._ranges.time_set
        ):
            self.default_time = self.default_time_rule
        elif isinstance(self.default_time_rule, datetime.date):
            _LOG.warning(
                "default_time for named_layer %s is explicit date (%s) that is "
                "not available for the layer. Using most recent available date instead.",
                self.name,
                self.default_time_rule.isoformat(),
            )
            self.default_time = self._ranges.end_time
        else:
            self.default_time = self._ranges.end_time
        return True

    def time_range(
        self, ranges: LayerExtent | None = None
    ) -> tuple[datetime.datetime | datetime.date, datetime.datetime | datetime.date]:
        if ranges is None:
            ranges = self.ranges
        start = (
            self.time_axis_start
            if self.regular_time_axis and self.time_axis_start
            else ranges.start_time
        )
        end = (
            self.time_axis_end
            if self.regular_time_axis and self.time_axis_end
            else ranges.end_time
        )
        return start, end

    @property
    def ranges(self) -> LayerExtent:
        if self.dynamic:
            ranges_ok = self.force_range_update()
            if not ranges_ok:
                self.hide = True
                raise ConfigException(f"No ranges found for layer {self.name}")
        assert self._ranges is not None  # For type checker
        return self._ranges

    def extract_bboxes(self) -> dict[str, Any]:
        if self._ranges is None:
            return {}
        bboxes = {}
        for crs_id, bbox in cast(
            "dict[str, dict[str, float]]", self._ranges.bboxes
        ).items():
            if crs_id in self.global_cfg.published_CRSs:
                # Assume we've already handled coordinate swapping for
                # Vertical-coord first CRSs.   Top is top, left is left.
                bboxes[crs_id] = {
                    "right": bbox["right"],
                    "left": bbox["left"],
                    "top": bbox["top"],
                    "bottom": bbox["bottom"],
                    "vertical_coord_first": self.global_cfg.published_CRSs[crs_id][
                        "vertical_coord_first"
                    ],
                }
        return bboxes

    @override
    def layer_count(self) -> int:
        return 1

    def search_times(
        self, t: datetime.datetime | datetime.date, geobox=None
    ) -> datetime.datetime | tuple[datetime.datetime, datetime.datetime]:
        if not geobox:
            bbox = cast("dict[str, float | int]", self.ranges.bboxes[self.native_CRS])
            geobox = create_geobox(
                CRS(self.native_CRS),
                bbox["left"],
                bbox["bottom"],
                bbox["right"],
                bbox["top"],
                1,
                1,
            )
        return self.time_resolution.search_times(t, geobox)

    def dataset_groupby(self) -> GroupBy:
        return self.time_resolution.dataset_groupby(
            is_mosaic=self.mosaic_date_func is not None
        )

    @override
    def __str__(self) -> str:
        return f"Named OWSLayer: {self.name}"

    @classmethod
    @override
    def lookup_impl(
        cls, cfg: OWSConfig, keyvals: dict[str, str], subs: CFG_DICT | None = None
    ) -> OWSNamedLayer:
        try:
            return cfg.layer_index[keyvals["layer"]]
        except KeyError:
            raise OWSEntryNotFound(f"Layer {keyvals['layer']} not found") from None

    @override
    def __repr__(self) -> str:
        return f"OWS Layer <{self.name}>"


class OWSProductLayer(OWSNamedLayer):
    multi_product = False

    @override
    def parse_product_names(self, cfg: CFG_DICT) -> None:
        self.product_name = cast("str", cfg["product_name"])
        self.product_names: tuple[str, ...] = (self.product_name,)

        self.low_res_product_name = cast("str", cfg.get("low_res_product_name"))
        if self.low_res_product_name:
            self.low_res_product_names: tuple[str, ...] = (self.low_res_product_name,)
        else:
            self.low_res_product_names = ()
        if "product_names" in cfg:
            raise ConfigException(
                f"'product_names' entry in non-multi-product layer {self.name} - use 'product_name' only"
            )
        if "low_res_product_names" in cfg:
            raise ConfigException(
                f"'low_res_product_names' entry in non-multi-product layer {self.name} - use 'low_res_product_name' only"
            )

    @override
    def parse_pq_names(self, cfg: CFG_DICT) -> dict[str, tuple | bool]:
        main_product = False
        if "dataset" in cfg:
            raise ConfigException(
                f"The 'dataset' entry in the flags section is no longer supported.  Please refer to the documentation for the correct format (layer {self.name})"
            )
        if "product" in cfg:
            pq_names: tuple[str, ...] = (cast("str", cfg["product"]),)
        else:
            pq_names = (self.product_name,)
            main_product = pq_names[0] == self.product_name

        if "low_res_product" in cfg:
            pq_low_res_names: tuple[str, ...] = (
                cast("str", cfg.get("low_res_product")),
            )
        elif main_product:
            pq_low_res_names = self.low_res_product_names
        else:
            pq_low_res_names = pq_names

        if "products" in cfg:
            raise ConfigException(
                f"'products' entry in flags section of non-multi-product layer {self.name} - use 'product' only"
            )
        if "low_res_products" in cfg:
            raise ConfigException(
                f"'low_res_products' entry in flags section of non-multi-product layer {self.name}- use 'low_res_product' only"
            )
        return {
            "pq_names": pq_names,
            "pq_low_res_names": pq_low_res_names,
            "main_products": main_product,
        }


class OWSMultiProductLayer(OWSNamedLayer):
    multi_product = True

    @override
    def parse_product_names(self, cfg: CFG_DICT) -> None:
        self.product_names = tuple(cast("list[str]", cfg["product_names"]))
        self.product_name = self.product_names[0]
        self.low_res_product_names = tuple(
            cast("list[str]", cfg.get("low_res_product_names", []))
        )
        if self.low_res_product_names:
            self.low_res_product_name: str | None = self.low_res_product_names[0]
        else:
            self.low_res_product_name = None
        if "product_name" in cfg:
            raise ConfigException(
                f"'product_name' entry in multi-product layer {self.name} - use 'product_names' only"
            )
        if "low_res_product_name" in cfg:
            raise ConfigException(
                f"'low_res_product_name' entry in multi-product layer {self.name} - use 'low_res_product_names' only"
            )

    @override
    def parse_pq_names(self, cfg: CFG_DICT) -> dict[str, tuple | bool]:
        if "datasets" in cfg:
            raise ConfigException(
                f"The 'datasets' entry in the flags section is no longer supported. Please refer to the documentation for the correct format (layer {self.name})"
            )
        if "products" in cfg:
            pq_names = tuple(cast("list[str]", cfg["products"]))
            main_products = pq_names == self.product_names
        else:
            main_products = True
            pq_names = self.product_names

        if "low_res_products" in cfg:
            pq_low_res_names = tuple(cast("list[str]", cfg["low_res_products"]))
        else:
            pq_low_res_names = self.low_res_product_names
        if "product" in cfg:
            raise ConfigException(
                f"'product' entry in flags section of multi-product layer {self.name} - use 'products' only"
            )
        if "low_res_product" in cfg:
            raise ConfigException(
                f"'low_res_product' entry in flags section of multi-product layer {self.name} - use 'low_res_products' only"
            )
        return {
            "pq_names": pq_names,
            "pq_low_res_names": pq_low_res_names,
            "main_products": main_products,
        }

    @override
    def dataset_groupby(self) -> GroupBy:
        return self.time_resolution.dataset_groupby(
            list(self.product_names), is_mosaic=self.mosaic_date_func is not None
        )


def parse_ows_layer(
    cfg: CFG_DICT,
    global_cfg: OWSConfig,
    parent_layer: OWSFolder | None = None,
    sibling: int = 0,
) -> OWSLayer:
    if cfg.get("name", None):
        if cfg.get("multi_product", False):
            return OWSMultiProductLayer(cfg, global_cfg, parent_layer)
        return OWSProductLayer(cfg, global_cfg, parent_layer)
    return OWSFolder(cfg, global_cfg, parent_layer=parent_layer, sibling=sibling)


class WCSFormat:
    @staticmethod
    def from_cfg(cfg: dict[str, CFG_DICT]) -> list[WCSFormat]:
        renderers: list[WCSFormat] = []
        for name, fmt in cfg.items():
            if "renderers" in fmt:
                renderers.append(
                    WCSFormat(
                        name,
                        cast("str", fmt["mime"]),
                        cast("str", fmt["extension"]),
                        cast("dict[int, CFG_DICT]", fmt["renderers"]),
                        bool(fmt.get("multi-time", False)),
                    )
                )
        return renderers

    def __init__(
        self,
        name: str,
        mime: str,
        extension: str,
        renderers: Mapping[int, str | CFG_DICT],
        multi_time: bool,
    ) -> None:
        self.name = name
        self.mime = mime
        self.extension = extension
        self.multi_time = multi_time
        self.renderers = {
            int(ver): FunctionWrapper(None, renderer)
            for ver, renderer in renderers.items()
        }
        if 1 not in self.renderers:
            _LOG.warning("No renderer supplied for WCS 1.x for format %s", self.name)
        if 2 not in self.renderers:
            _LOG.warning(
                "Warning: No renderer supplied for WCS 2.x for format %s", self.name
            )

    def renderer(self, version: str | int | Version) -> FunctionWrapper:
        if isinstance(version, str):
            version = int(version.split(".")[0])
        elif isinstance(version, Version):
            version = version.major
        return self.renderers[version]


class ContactInfo(OWSConfigEntry):
    def __init__(self, cfg: CFG_DICT, global_cfg: OWSConfig) -> None:
        super().__init__(cfg)
        self.global_cfg = global_cfg
        self.person = cfg.get("person")

        class Address(OWSConfigEntry):
            def __init__(self, cfg: dict[str, str]) -> None:
                super().__init__(cast("CFG_DICT", cfg))
                self.type = cfg.get("type")
                self.address = cfg.get("address")
                self.city = cfg.get("city")
                self.state = cfg.get("state")
                self.postcode = cfg.get("postcode")
                self.country = cfg.get("country")

            @classmethod
            def parse(cls, cfg: dict[str, str] | None) -> Address | None:
                if not cfg:
                    return None
                return cls(cfg)

        self.address = Address.parse(cast("dict[str, str] | None", cfg.get("address")))
        self.telephone = cast("str | None", cfg.get("telephone"))
        self.fax = cast("str | None", cfg.get("fax"))
        self.email = cast("str | None", cfg.get("email"))

    @property
    def organisation(self) -> str | None:
        return self.global_cfg.contact_org

    @property
    def position(self) -> str | None:
        return self.global_cfg.contact_position

    @classmethod
    def parse(cls, cfg, global_cfg) -> ContactInfo | None:
        if cfg:
            return cls(cfg, global_cfg)
        return None


class OWSConfig(OWSMetadataConfig):
    _instance: OWSConfig | None = None
    initialised = False

    def __new__(cls, *args, **kwargs) -> OWSConfig:
        if not cls._instance or kwargs.get("refresh"):
            cls._instance = super().__new__(cls)
        return cls._instance

    METADATA_KEYWORDS = True
    METADATA_ATTRIBUTIONS = True
    METADATA_FEES = True
    METADATA_ACCESS_CONSTRAINTS = True
    METADATA_CONTACT_INFO = True

    @override
    @property
    def default_abstract(self) -> str | None:
        return ""

    @property
    def active_products(self) -> Iterable[OWSNamedLayer]:
        return filter(lambda x: not x.hide, self.layer_index.values())

    @property
    def active_product_index(self) -> dict[str, OWSNamedLayer]:
        return {prod.name: prod for prod in self.active_products}

    def __init__(
        self,
        refresh: bool = False,
        cfg: CFG_DICT | None = None,
        ignore_msgfile: bool = False,
        called_from_update_ranges: bool = False,
    ) -> None:
        self.called_from_update_ranges = called_from_update_ranges
        if not self.initialised or refresh:
            self.msgfile = None
            if not cfg:
                cfg = read_config()
            super().__init__(cfg)
            try:
                self.parse_global(cast("CFG_DICT", cfg["global"]), ignore_msgfile)
            except KeyError as e:
                raise ConfigException(
                    f"Missing required config entry in 'global' section: {e!s}"
                ) from None

            if self.wms or self.wmts:
                self.parse_wms(cast("CFG_DICT", cfg.get("wms", {})))
            else:
                self.parse_wms({})

            if self.wcs:
                try:
                    self.parse_wcs(cast("CFG_DICT", cfg.get("wcs")))
                except KeyError as e:
                    raise ConfigException(
                        f"Missing required config entry in 'wcs' section (with WCS enabled): {e!s}"
                    ) from None
            else:
                self.parse_wcs(None)
            try:
                self.parse_layers(cast("list[CFG_DICT]", cfg["layers"]))
            except KeyError:
                raise ConfigException(
                    "Missing required config entry in 'layers' section"
                ) from None

            try:
                if self.wmts:
                    self.parse_wmts(cast("CFG_DICT", cfg.get("wmts", {})))
                else:
                    self.parse_wmts({})
            except KeyError as e:
                raise ConfigException(
                    f"Missing required config entry in 'wmts' section (with WCS enabled): {e!s}"
                ) from None
            self.catalog: Catalog | None = None
            self.initialised = True
            self.declare_unready("dc")
            self.declare_unready("crses")
            self.declare_unready("native_product_index")
            self.declare_unready("all_dcs")

    # pylint: disable=attribute-defined-outside-init
    @override
    def make_ready(self, *args: Any, **kwargs: Any) -> None:
        try:
            self.dc: Datacube = Datacube(env=self.default_env, app=self.odc_app)
        except Exception as e:
            _LOG.error(
                "ODC initialisation of env %s failed: %s",
                self.default_env._name,
                str(e),
            )
            raise ODCInitException(e) from None
        if self.msg_file_name:
            from babel.messages.pofile import read_po

            try:
                with open(self.msg_file_name, "rb") as fp:
                    self.set_msg_src(
                        read_po(
                            fp, locale=self.default_locale, domain=self.message_domain
                        )
                    )
            except FileNotFoundError:
                _LOG.warning(
                    "Message file %s does not exist - using metadata from config file",
                    self.msg_file_name,
                )
        else:
            self.set_msg_src(None)
        self.crses = {s: self.crs(s) for s in self.published_CRSs}
        self.native_product_index: dict[str, OWSNamedLayer] = {}
        self.root_layer_folder.make_ready(*args, **kwargs)
        self.all_dcs: dict[str, Datacube] = {}
        for layer in self.active_products:
            if layer.local_env._name not in self.all_dcs:
                self.all_dcs[layer.local_env._name] = layer.dc

        super().make_ready(*args, **kwargs)

    def export_metadata(self) -> Catalog:
        if self.catalog is None:
            from babel.messages.catalog import Catalog

            now = datetime.datetime.now()
            header: str = f"""# Translations for datacube-ows metadata instance:
#      {self.title}
#
"""
            if self.contact_info:
                header += """# {self.contact_info.organisation} {now.isoformat()}
#"""
            else:
                header += """# {now.isoformat()}
            #"""
            self.catalog = Catalog(
                locale=self.default_locale,
                domain=self.message_domain,
                header_comment=header,
                project=self.title,
                version=f"{now.isoformat()}",
                copyright_holder=self.contact_info.organisation
                if self.contact_info
                else None,
                msgid_bugs_address=self.contact_info.email
                if self.contact_info
                else None,
                creation_date=now,
                revision_date=now,
                fuzzy=False,
            )
            for k, v in self._metadata_registry.items():
                if self._inheritance_registry[k]:
                    continue
                if k in [
                    "folder.ows_root_hidden.title",
                    "folder.ows_root_hidden.abstract",
                    "folder.ows_root_hidden.local_keywords",
                ]:
                    continue
                self.catalog.add(id=k, string=v, auto_comments=[v])
        return self.catalog

    def parse_global(self, cfg: CFG_DICT, ignore_msgfile: bool) -> None:
        default_env = cast("str", cfg.get("env"))
        self.default_env = ODCConfig.get_environment(env=default_env)
        self.odc_app = cast("str", cfg.get("odc_app", "datacube-ows"))
        self._response_headers = cast("dict[str, str]", cfg.get("response_headers", {}))
        services = cast("dict[str, bool]", cfg.get("services", {}))
        self.wms = services.get("wms", True)
        self.wmts = services.get("wmts", True)
        self.wcs = services.get("wcs", False)
        if not self.wms and not self.wmts and not self.wcs:
            raise ConfigException("At least one service must be active.")
        self.locales = cast("list[str]", cfg.get("supported_languages", ["en"]))
        if len(self.locales) < 1:
            raise ConfigException("You must support at least one language.")
        self.default_locale = self.locales[0]
        self.message_domain = cast("str", cfg.get("message_domain", "ows_cfg"))
        self.translations_dir = cast("str | None", cfg.get("translations_directory"))
        self.internationalised = self.translations_dir and len(self.locales) > 1
        if self.internationalised:
            _LOG.info("Internationalisation enabled.")
        if ignore_msgfile:
            self.msg_file_name: str | None = None
        else:
            self.msg_file_name = cast("str | None", cfg.get("message_file"))
        self.parse_metadata(cfg)
        self.allowed_urls = cast("str | list[str]", cfg["allowed_urls"])
        if isinstance(self.allowed_urls, list) and len(self.allowed_urls) == 0:
            raise ConfigException(
                'Empty list for allowed_urls. Please use the empty string ("") instead.'
            )
        self.info_url = cfg["info_url"]
        self.contact_info = ContactInfo.parse(cfg.get("contact_info"), self)
        self.attribution = AttributionCfg.parse(
            cast("CFG_DICT | None", cfg.get("attribution")), self
        )
        self.load_driver = cast("str", cfg.get("load_driver", "legacy"))
        if self.load_driver not in ["rio", "legacy"]:
            raise ConfigException(
                f"Invalid load_driver: {self.load_driver} Please use 'rio' or 'legacy'"
            )

        def make_gml_name(name: str) -> str:
            if name.startswith("EPSG:"):
                return f"http://www.opengis.net/def/crs/EPSG/0/{name[5:]}"
            return name

        self.published_CRSs: dict[str, CFG_DICT] = {}
        self.internal_CRSs: dict[str, CFG_DICT] = {}
        CRS_aliases: dict[str, CFG_DICT] = {}
        geographic_CRSs: list[str] = []
        for crs_str, crsdef in cast(
            "dict[str, CFG_DICT]", cfg["published_CRSs"]
        ).items():
            if "alias" in crsdef:
                CRS_aliases[crs_str] = crsdef
                continue
            self.internal_CRSs[crs_str] = {
                "geographic": crsdef["geographic"],
                "horizontal_coord": crsdef.get("horizontal_coord", "longitude"),
                "vertical_coord": crsdef.get("vertical_coord", "latitude"),
                "vertical_coord_first": crsdef.get("vertical_coord_first", False),
                "gml_name": make_gml_name(crs_str),
                "alias_of": None,
            }
            if crsdef["geographic"]:
                geographic_CRSs.append(crs_str)
            self.published_CRSs[crs_str] = self.internal_CRSs[crs_str]
            if self.published_CRSs[crs_str]["geographic"]:
                if self.published_CRSs[crs_str]["horizontal_coord"] != "longitude":
                    raise ConfigException(
                        f"Published CRS {crs_str} is geographic"
                        "but has a horizontal coordinate that is not 'longitude'"
                    )
                if self.published_CRSs[crs_str]["vertical_coord"] != "latitude":
                    raise ConfigException(
                        f"Published CRS {crs_str} is geographic"
                        "but has a vertical coordinate that is not 'latitude'"
                    )
        # default_geographic_CRS is used by WCS1
        if not self.wcs:
            self.default_geographic_CRS = ""
        elif not geographic_CRSs:
            raise ConfigException("At least one geographic CRS must be supplied")
        elif "EPSG:4326" in geographic_CRSs or "WGS-84" in geographic_CRSs:
            self.default_geographic_CRS = "urn:ogc:def:crs:OGC:1.3:CRS84"
        else:
            self.default_geographic_CRS = geographic_CRSs[0]

        if "EPSG:3857" not in self.published_CRSs:
            _LOG.warning("EPSG:3857 (Web mercator) is not a published CRS")
        elif "EPSG:3832" not in self.published_CRSs:
            # Have web merc but not Pacific Web merc - just add it silently.
            self.published_CRSs["EPSG:3832"] = {
                "geographic": False,
                "horizontal_coord": "x",
                "vertical_coord": "y",
                "vertical_coord_first": False,
                "gml_name": make_gml_name("EPSG:3832"),
                "alias_of": None,
            }

        for alias, alias_def in CRS_aliases.items():
            target_crs = cast("str", alias_def["alias"])
            if target_crs not in self.published_CRSs:
                _LOG.warning(
                    "CRS %s defined as alias for %s, which is not a published CRS - skipping",
                    alias,
                    target_crs,
                )
                continue
            target_def = self.published_CRSs[target_crs]
            self.published_CRSs[alias] = target_def.copy()
            self.published_CRSs[alias]["gml_name"] = make_gml_name(alias)
            self.published_CRSs[alias]["alias_of"] = target_crs

    def parse_wms(self, cfg: CFG_DICT) -> None:
        if not self.wms and not self.wmts:
            cfg = {}
        self.s3_bucket = cast("str", cfg.get("s3_bucket", ""))
        self.s3_url = cast("str", cfg.get("s3_url", ""))
        self.s3_aws_zone = cast("str", cfg.get("s3_aws_zone", ""))
        try:
            self.wms_max_width = int(cast("str | int", cfg.get("max_width", 256)))
            self.wms_max_height = int(cast("str | int", cfg.get("max_height", 256)))
        except ValueError:
            raise ConfigException(
                f"max_width and max_height in wms section must be integers: {cfg.get('max_width', 256)},{cfg.get('max_height', 256)}"
            ) from None
        if self.wms_max_width < 1 or self.wms_max_height < 1:
            raise ConfigException(
                f"max_width and max_height in wms section must be positive integers: {cfg.get('max_width', 256)},{cfg.get('max_height', 256)}"
            )
        self.authorities = cast("dict[str, str]", cfg.get("authorities", {}))
        self.user_band_math_extension = cfg.get("user_band_math_extension", False)
        self.wms_cap_cache_age = parse_cache_age(cfg, "caps_cache_maxage", "wms")
        if "attribution" in cfg:
            _LOG.warning(
                "Attribution entry in top level 'wms' section will be ignored. Attribution should be moved to the 'global' section"
            )

    def parse_wcs(self, cfg: CFG_DICT | None) -> None:
        if self.wcs:
            if not isinstance(cfg, Mapping):
                raise ConfigException("WCS section missing (and WCS is enabled)")
            self.wcs_formats = WCSFormat.from_cfg(
                cast("dict[str, CFG_DICT]", cfg["formats"])
            )
            self.wcs_formats_by_name = {fmt.name: fmt for fmt in self.wcs_formats}
            self.wcs_formats_by_mime = {fmt.mime: fmt for fmt in self.wcs_formats}
            if not self.wcs_formats:
                raise ConfigException(
                    "Must configure at least one wcs format to support WCS."
                )

            self.native_wcs_format = cfg["native_format"]
            if self.native_wcs_format not in self.wcs_formats_by_name:
                raise ConfigException(
                    f"Configured native WCS format ({self.native_wcs_format}) not a supported format."
                )
            self.wcs_tiff_statistics = cfg.get("calculate_tiff_statistics", True)
            self.wcs_cap_cache_age = parse_cache_age(cfg, "caps_cache_maxage", "wcs")
            self.wcs_default_descov_age = parse_cache_age(
                cfg, "default_desc_cache_maxage", "wcs"
            )
        else:
            self.wcs_formats = []
            self.wcs_formats_by_name = {}
            self.wcs_formats_by_mime = {}
            self.native_wcs_format = None
            self.wcs_tiff_statistics = False
            self.wcs_cap_cache_age = 0
            self.wcs_default_descov_age = 0

    def parse_wmts(self, cfg: CFG_DICT) -> None:
        tms_cfgs = cast("dict[str, CFG_DICT]", TileMatrixSet.default_tm_sets.copy())
        if "tile_matrix_sets" in cfg:
            for identifier, tms in cast(
                "dict[str, CFG_DICT]", cfg["tile_matrix_sets"]
            ).items():
                tms_cfgs[identifier] = tms
        self.tile_matrix_sets: dict[str, TileMatrixSet] = {}
        for identifier, tms in tms_cfgs.items():
            if len(identifier.split()) != 1:
                raise ConfigException(f"Invalid identifier: {identifier}")
            if identifier in self.tile_matrix_sets:
                raise ConfigException(
                    f"Tile matrix set identifiers must be unique: {identifier}"
                )
            self.tile_matrix_sets[identifier] = TileMatrixSet(identifier, tms, self)

    def parse_layers(self, cfg: list[CFG_DICT]) -> None:
        self.folder_index: dict[str, OWSFolder] = {}
        self.layer_index: dict[str, OWSNamedLayer] = {}
        self.declare_unready("native_product_index")
        self.root_layer_folder = OWSFolder(
            cast(
                "CFG_DICT",
                {
                    "title": self.title,
                    "abstract": self.abstract,
                    "label": "ows_root",
                    "layers": cfg,
                },
            ),
            global_cfg=self,
            parent_layer=None,
        )

    @property
    def layers(self) -> list[OWSLayer]:
        # Multiple top-level are not consistent with a strict reading of the OWS standard.
        # If we have multiple top-level folders, wrap them in an auto-generated top-level folder.
        if len(self.root_layer_folder.child_layers) == 1:
            return self.root_layer_folder.child_layers
        return [self.root_layer_folder]

    def alias_bboxes(self, bboxes: CFG_DICT) -> CFG_DICT:
        out: CFG_DICT = {}
        for crsid, crsdef in self.published_CRSs.items():
            a_crsid = cast("str", crsdef["alias_of"])
            if a_crsid:
                if a_crsid in bboxes:
                    out[crsid] = bboxes[a_crsid]
            else:
                if crsid in bboxes:
                    out[crsid] = bboxes[crsid]
        return out

    def crs(self, crsid: str) -> CRS:
        if crsid not in self.published_CRSs:
            raise ConfigException(f"CRS {crsid} is not published")
        crs_def = self.published_CRSs[crsid]
        crs_alias = crs_def["alias_of"]
        use_crs = crs_alias or crsid
        return CRS(use_crs)

    def response_headers(self, d: dict[str, str]) -> dict[str, str]:
        hdrs = self._response_headers.copy()
        hdrs.update(d)
        return hdrs


config_init_lock = Lock()


def get_config(
    refresh: bool = False,
    called_from_update_ranges: bool = False,
    make_ready: bool = True,
) -> OWSConfig:
    with config_init_lock:
        if (
            OWSConfig._instance
            and OWSConfig.initialised
            and not refresh
            and not called_from_update_ranges
        ):
            cfg = OWSConfig._instance
        else:
            cfg = OWSConfig(
                refresh=refresh, called_from_update_ranges=called_from_update_ranges
            )
        if make_ready and not cfg.ready:
            try:
                with contextlib.suppress(ODCInitException):
                    cfg.make_ready()
            except OperationalError as e:
                raise ConfigException(
                    f"Database outage while reading configuration: {e}."
                ) from None
    return cfg
