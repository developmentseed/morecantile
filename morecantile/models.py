"""Pydantic modules for OGC TileMatrixSets (https://www.ogc.org/standards/tms)"""

import math
import os
import warnings
from collections.abc import Iterator, Sequence
from functools import cached_property, lru_cache
from typing import Any, Literal

import pyproj
from pydantic import (
    AnyHttpUrl,
    AnyUrl,
    BaseModel,
    Field,
    PrivateAttr,
    RootModel,
    field_validator,
    model_validator,
)
from pyproj.exceptions import CRSError
from typing_extensions import Annotated

from morecantile.commons import BoundingBox, Coords, Tile
from morecantile.errors import (
    DeprecationError,
    InvalidZoomError,
    NonWGS84GeographicCRSWarning,
    NoQuadkeySupport,
    PointOutsideTMSBounds,
    QuadKeyError,
)
from morecantile.utils import (
    _parse_tile_arg,
    bbox_to_feature,
    check_quadkey_support,
    lons_contain_antimeridian,
    meters_per_unit,
    point_in_bbox,
    to_rasterio_crs,
    truncate_coordinates,
)

NumType = float | int
BoundsType = tuple[NumType, NumType]
LL_EPSILON = 1e-11
axesInfo = Annotated[list[str], Field(min_length=2, max_length=2)]
WGS84_CRS = pyproj.CRS.from_epsg(4326)
DEFAULT_GEOGRAPHIC_CRS = os.environ.get("MORECANTILE_DEFAULT_GEOGRAPHIC_CRS")

TransformerFromCRS = lru_cache(pyproj.Transformer.from_crs)


class CRSUri(BaseModel):
    """Coordinate Reference System (CRS) from URI."""

    uri: Annotated[
        AnyUrl,
        Field(
            json_schema_extra={
                "description": "Reference to one coordinate reference system (CRS) as URI",
                "exemples": [
                    "http://www.opengis.net/def/crs/EPSG/0/3978",
                    "urn:ogc:def:crs:EPSG::2193",
                ],
            }
        ),
    ]


class CRSWKT(BaseModel):
    """Coordinate Reference System (CRS) from WKT encoded as PROJJSON Object."""

    wkt: Annotated[
        dict,
        Field(
            json_schema_extra={
                "description": "An object defining the CRS using the JSON encoding for Well-known text representation of coordinate reference systems 2.0",
            }
        ),
    ]


class CRSRef(BaseModel):
    """CRS from referenceSystem."""

    referenceSystem: Annotated[
        dict[str, Any],
        Field(
            json_schema_extra={
                "description": "A reference system data structure as defined in the MD_ReferenceSystem of the ISO 19115",
            }
        ),
    ]


class CRS(RootModel[str | CRSUri | CRSWKT | CRSRef]):
    """CRS model.

    Ref: https://github.com/opengeospatial/ogcapi-tiles/blob/master/openapi/schemas/common-geodata/crs.yaml

    Code generated using https://github.com/koxudaxi/datamodel-code-generator/
    """

    _pyproj_crs: pyproj.CRS = PrivateAttr()

    def model_post_init(self, __context: Any) -> None:
        """Post Init: Set private attr."""
        super().model_post_init(__context)

        if isinstance(self.root, str):
            self._pyproj_crs = pyproj.CRS.from_user_input(self.root)

        elif isinstance(self.root, CRSUri):
            self._pyproj_crs = pyproj.CRS.from_user_input(str(self.root.uri))

        elif isinstance(self.root, CRSWKT):
            self._pyproj_crs = pyproj.CRS.from_json_dict(self.root.wkt)

        elif isinstance(self.root, CRSRef):
            raise NotImplementedError(
                "Morecantile does not support `MD_ReferenceSystem` defined CRS"
            )

    @property
    def srs(self) -> str:
        """return the string form of the user input used to create the CRS."""
        return self._pyproj_crs.srs

    def to_epsg(self, *args: Any, **kwargs: Any) -> int | None:
        """return EPSG number of the CRS."""
        return self._pyproj_crs.to_epsg(*args, **kwargs)

    def to_wkt(self, *args: Any, **kwargs: Any) -> str:
        """return WKT version of the CRS."""
        return self._pyproj_crs.to_wkt(*args, **kwargs)

    def to_proj4(self, *args: Any, **kwargs: Any) -> str:
        """return PROJ4 version of the CRS."""
        return self._pyproj_crs.to_proj4(*args, **kwargs)

    def to_dict(self) -> dict:
        """return DICT version of the CRS."""
        return self._pyproj_crs.to_dict()

    def to_json(self, *args: Any, **kwargs: Any) -> str:
        """return JSON version of the CRS."""
        return self._pyproj_crs.to_json(*args, **kwargs)


# For compatibility
CRSType = CRS


def CRS_to_uri(crs: pyproj.CRS) -> str:
    """Convert CRS to URI."""
    authority = "EPSG"
    code = None
    version = "0"
    # attempt to grab the authority, version, and code from the CRS
    authority_code = crs.to_authority(min_confidence=20)
    if authority_code is not None:
        authority, code = authority_code
        # if we have a version number in the authority, split it out
        if "_" in authority:
            authority, version = authority.split("_")

    return f"http://www.opengis.net/def/crs/{authority}/{version}/{code}"


def crs_axis_inverted(crs: pyproj.CRS) -> bool:
    """Check if CRS has inverted AXIS (lat,lon) instead of (lon,lat)."""
    return crs.axis_info[0].abbrev.upper() in ["Y", "LAT", "N"]


def ordered_axis_inverted(ordered_axes: list[str]) -> bool:
    """Check if ordered axes have inverted AXIS (lat,lon) instead of (lon,lat)."""
    return ordered_axes[0].upper() in ["Y", "LAT", "N"]


class TMSBoundingBox(BaseModel, arbitrary_types_allowed=True):
    """Bounding box

    ref: https://github.com/opengeospatial/2D-Tile-Matrix-Set/blob/master/schemas/tms/2.0/json/2DBoundingBox.json

    """

    lowerLeft: Annotated[
        BoundsType,
        Field(
            json_schema_extra={
                "description": "A 2D Point in the CRS indicated elsewhere",
            }
        ),
    ]
    upperRight: Annotated[
        BoundsType,
        Field(
            json_schema_extra={
                "description": "A 2D Point in the CRS indicated elsewhere",
            }
        ),
    ]
    crs: Annotated[
        CRS | None,
        Field(
            json_schema_extra={
                "description": "Coordinate Reference System (CRS)",
            }
        ),
    ] = None
    orderedAxes: Annotated[
        axesInfo | None,
        Field(
            json_schema_extra={
                "description": "Ordered list of names of the dimensions defined in the CRS",
            }
        ),
    ] = None


class variableMatrixWidth(BaseModel):
    """Variable Matrix Width Definition

    ref: https://github.com/opengeospatial/2D-Tile-Matrix-Set/blob/master/schemas/tms/2.0/json/variableMatrixWidth.json
    """

    coalesce: Annotated[
        int,
        Field(
            ge=2,
            multiple_of=1,
            json_schema_extra={
                "description": "Number of tiles in width that coalesce in a single tile for these rows",
            },
        ),
    ]
    minTileRow: Annotated[
        int,
        Field(
            ge=0,
            multiple_of=1,
            json_schema_extra={
                "description": "First tile row where the coalescence factor applies for this tilematrix",
            },
        ),
    ]
    maxTileRow: Annotated[
        int,
        Field(
            ge=0,
            multiple_of=1,
            json_schema_extra={
                "description": "Last tile row where the coalescence factor applies for this tilematrix",
            },
        ),
    ]


class TileMatrix(BaseModel, extra="forbid"):
    """Tile Matrix Definition

    A tile matrix, usually corresponding to a particular zoom level of a TileMatrixSet.

    ref: https://github.com/opengeospatial/2D-Tile-Matrix-Set/blob/master/schemas/tms/2.0/json/tileMatrix.json
    """

    title: Annotated[
        str | None,
        Field(
            json_schema_extra={
                "description": "Title of this tile matrix, normally used for display to a human",
            }
        ),
    ] = None
    description: Annotated[
        str | None,
        Field(
            json_schema_extra={
                "description": "Brief narrative description of this tile matrix set, normally available for display to a human",
            }
        ),
    ] = None
    keywords: Annotated[
        list[str] | None,
        Field(
            json_schema_extra={
                "description": "Unordered list of one or more commonly used or formalized word(s) or phrase(s) used to describe this dataset",
            }
        ),
    ] = None
    id: Annotated[
        str,
        Field(
            pattern=r"^\-?[0-9]+$",
            json_schema_extra={
                "description": "Identifier selecting one of the scales defined in the TileMatrixSet and representing the scaleDenominator the tile. Implementation of 'identifier'",
            },
        ),
    ]
    scaleDenominator: Annotated[
        float,
        Field(
            json_schema_extra={
                "description": "Scale denominator of this tile matrix",
            }
        ),
    ]
    cellSize: Annotated[
        float,
        Field(
            json_schema_extra={
                "description": "Cell size of this tile matrix",
            }
        ),
    ]
    cornerOfOrigin: Annotated[
        Literal["topLeft", "bottomLeft"],
        Field(
            json_schema_extra={
                "description": "The corner of the tile matrix (_topLeft_ or _bottomLeft_) used as the origin for numbering tile rows and columns. This corner is also a corner of the (0, 0) tile.",
            }
        ),
    ] = "topLeft"
    pointOfOrigin: Annotated[
        BoundsType,
        Field(
            json_schema_extra={
                "description": "Precise position in CRS coordinates of the corner of origin (e.g. the top-left corner) for this tile matrix. This position is also a corner of the (0, 0) tile. In previous version, this was 'topLeftCorner' and 'cornerOfOrigin' did not exist.",
            }
        ),
    ]
    tileWidth: Annotated[
        int,
        Field(
            ge=1,
            multiple_of=1,
            json_schema_extra={
                "description": "Width of each tile of this tile matrix in pixels",
            },
        ),
    ]
    tileHeight: Annotated[
        int,
        Field(
            ge=1,
            multiple_of=1,
            json_schema_extra={
                "description": "Height of each tile of this tile matrix in pixels",
            },
        ),
    ]
    matrixWidth: Annotated[
        int,
        Field(
            ge=1,
            multiple_of=1,
            json_schema_extra={
                "description": "Width of the matrix (number of tiles in width)",
            },
        ),
    ]
    matrixHeight: Annotated[
        int,
        Field(
            ge=1,
            multiple_of=1,
            json_schema_extra={
                "description": "Height of the matrix (number of tiles in height)",
            },
        ),
    ]
    variableMatrixWidths: Annotated[
        list[variableMatrixWidth] | None,
        Field(
            json_schema_extra={
                "description": "Describes the rows that has variable matrix width",
            }
        ),
    ] = None

    def get_coalesce_factor(self, row: int) -> int:
        """Get Coalesce value for TileMatrix."""
        if not self.variableMatrixWidths:
            raise ValueError("TileMatrix has not variableMatrixWidths")

        if row < 0:
            raise ValueError(f"Cannot find coalesce factor for Negative Row ({row})")

        if row > self.matrixHeight - 1:
            raise ValueError(
                f"Row {row} is greater than the TileMatrix height ({self.matrixHeight})"
            )

        for matrix_width in self.variableMatrixWidths:
            if matrix_width.maxTileRow >= row >= matrix_width.minTileRow:
                return matrix_width.coalesce

        return 1


class TileMatrixSet(BaseModel, arbitrary_types_allowed=True, extra="ignore"):
    """Tile Matrix Set Definition

    A definition of a tile matrix set following the Tile Matrix Set standard.
    For tileset metadata, such a description (in `tileMatrixSet` property) is only required for offline use,
    as an alternative to a link with a `http://www.opengis.net/def/rel/ogc/1.0/tiling-scheme` relation type.

    ref: https://github.com/opengeospatial/2D-Tile-Matrix-Set/blob/master/schemas/tms/2.0/json/tileMatrixSet.json

    """

    title: Annotated[
        str | None,
        Field(
            json_schema_extra={
                "description": "Title of this tile matrix set, normally used for display to a human",
            },
            frozen=True,
        ),
    ] = None
    description: Annotated[
        str | None,
        Field(
            json_schema_extra={
                "description": "Brief narrative description of this tile matrix set, normally available for display to a human",
            },
            frozen=True,
        ),
    ] = None
    keywords: Annotated[
        list[str] | None,
        Field(
            json_schema_extra={
                "description": "Unordered list of one or more commonly used or formalized word(s) or phrase(s) used to describe this tile matrix set",
            },
            frozen=True,
        ),
    ] = None
    id: Annotated[
        str | None,
        Field(
            pattern=r"^[\w\d_\-]+$",
            json_schema_extra={
                "description": "Tile matrix set identifier. Implementation of 'identifier'",
            },
            frozen=True,
        ),
    ] = None
    uri: Annotated[
        str | None,
        Field(
            json_schema_extra={
                "description": "Reference to an official source for this tileMatrixSet",
            },
            frozen=True,
        ),
    ] = None
    orderedAxes: Annotated[
        axesInfo | None,
        Field(
            json_schema_extra={
                "description": "Ordered list of names of the dimensions defined in the CRS",
            },
            frozen=True,
        ),
    ] = None
    crs: Annotated[
        CRS,
        Field(
            json_schema_extra={
                "description": "Coordinate Reference System (CRS)",
            },
            frozen=True,
        ),
    ]
    wellKnownScaleSet: Annotated[
        AnyHttpUrl | None,
        Field(
            json_schema_extra={
                "description": "Reference to a well-known scale set",
            },
            frozen=True,
        ),
    ] = None
    boundingBox: Annotated[
        TMSBoundingBox | None,
        Field(
            json_schema_extra={
                "description": "Minimum bounding rectangle surrounding the tile matrix set, in the supported CRS",
            },
            frozen=True,
        ),
    ] = None
    tileMatrices: Annotated[
        list[TileMatrix],
        Field(
            json_schema_extra={
                "description": "Describes scale levels and its tile matrices",
            },
            frozen=True,
        ),
    ]

    # Private attributes
    _geographic_crs: pyproj.CRS = PrivateAttr()
    _tile_matrices_idx: dict[int, int] = PrivateAttr()

    def __init__(self, **data):
        """Set private attributes."""
        super().__init__(**data)

        self._tile_matrices_idx = {
            int(mat.id): idx for idx, mat in enumerate(self.tileMatrices)
        }

        # Default Geographic CRS from TMS's CRS
        self._geographic_crs = (
            pyproj.CRS.from_user_input(DEFAULT_GEOGRAPHIC_CRS)
            if DEFAULT_GEOGRAPHIC_CRS
            else self.crs._pyproj_crs.geodetic_crs
        )
        if (
            self._geographic_crs != WGS84_CRS
            and os.environ.get("MORECANTILE_SILENCE_GEOGRAPHIC_CRS_WARNING", "").lower()
            not in ("1", "true", "yes")
        ):
            warnings.warn(
                f"The TMS's geographic CRS ({self._geographic_crs.name}) is not WGS84 (EPSG:4326). "
                "Set MORECANTILE_SILENCE_GEOGRAPHIC_CRS_WARNING=1 to silence this warning.",
                NonWGS84GeographicCRSWarning,
                stacklevel=2,
            )

    @model_validator(mode="before")
    def check_for_old_specification(cls, data):
        """Check for TMS V1.0 keywords."""
        if {"supportedCRS", "topLeftCorner"}.intersection(data):
            raise DeprecationError(
                "Tile Matrix Set must be version 2.0. Use morecantile <4.0 for TMS 1.0 support"
            )
        return data

    @field_validator("tileMatrices")
    def sort_tile_matrices(cls, v):
        """Sort matrices by identifier"""
        return sorted(v, key=lambda m: int(m.id))

    @cached_property
    def is_quadtree(self) -> bool:
        """Check for quadtree support."""
        return check_quadkey_support(self.tileMatrices)

    @cached_property
    def is_variable(self) -> bool:
        """Check if TMS has variable width matrix."""
        return any(
            True if matrix.variableMatrixWidths is not None else False
            for matrix in self.tileMatrices
        )

    def __iter__(self):
        """Iterate over matrices"""
        for matrix in self.tileMatrices:
            yield matrix

    def __repr__(self):
        """Simplify default pydantic model repr."""
        return f"<TileMatrixSet title='{self.title}' id='{self.id}' crs='{CRS_to_uri(self.crs._pyproj_crs)}>"

    @cached_property
    def rasterio_crs(self):
        """Return rasterio CRS."""
        return to_rasterio_crs(self.crs._pyproj_crs)

    def set_geographic_crs(self, crs: pyproj.CRS) -> None:
        """Overwrite Geographic CRS for the TMS."""
        self._geographic_crs = crs

    @property
    def _to_geographic(self) -> pyproj.Transformer:
        return TransformerFromCRS(
            self.crs._pyproj_crs, self.geographic_crs, always_xy=True
        )

    @property
    def _from_geographic(self) -> pyproj.Transformer:
        return TransformerFromCRS(
            self.geographic_crs, self.crs._pyproj_crs, always_xy=True
        )

    @property
    def geographic_crs(self) -> pyproj.CRS:
        """Return the TMS's geographic CRS."""
        return self._geographic_crs

    @property
    def rasterio_geographic_crs(self):
        """Return the geographic CRS as a rasterio CRS."""
        return to_rasterio_crs(self._geographic_crs)

    @property
    def minzoom(self) -> int:
        """TileMatrixSet minimum TileMatrix identifier"""
        return int(self.tileMatrices[0].id)

    @property
    def maxzoom(self) -> int:
        """TileMatrixSet maximum TileMatrix identifier"""
        return int(self.tileMatrices[-1].id)

    @cached_property
    def _invert_axis(self) -> bool:
        """Check if CRS has inverted AXIS (lat,lon) instead of (lon,lat)."""
        return (
            ordered_axis_inverted(self.orderedAxes)
            if self.orderedAxes
            else crs_axis_inverted(self.crs._pyproj_crs)
        )

    @classmethod
    def from_v1(cls, tms: dict) -> "TileMatrixSet":
        """
        Makes a TMS from a v1 TMS definition

                Attributes
        ----------
        supportedCRS: CRS
            Tile Matrix Set coordinate reference system
        title: str
            Title of TMS
        abstract: str (optional)
            Abstract of CRS
        keywords: str (optional)
            Keywords
        identifier: str
            TMS Identifier
        wellKnownScaleSet: AnyHttpUrl (optional)
            WKSS URL
        boundingBox: TMSBoundingBox (optional)
            Bounding box of TMS
        tileMatrix: list[TileMatrix]
            List of Tile Matrices

        Returns:
        --------
        TileMatrixSet
        """
        v2_tms = tms.copy()

        del v2_tms["type"]

        if tms_bbox := v2_tms.pop("boundingBox", None):
            del tms_bbox["type"]
            tms_bbox["lowerLeft"] = tms_bbox.pop("lowerCorner")
            tms_bbox["upperRight"] = tms_bbox.pop("upperCorner")
            v2_tms["boundingBox"] = tms_bbox

        v2_tms["crs"] = v2_tms.pop("supportedCRS")
        v2_tms["tileMatrices"] = v2_tms.pop("tileMatrix")
        v2_tms["id"] = v2_tms.pop("identifier")
        mpu = meters_per_unit(pyproj.CRS.from_user_input(v2_tms["crs"]))
        for i in range(len(v2_tms["tileMatrices"])):
            v2_tms["tileMatrices"][i]["cellSize"] = (
                v2_tms["tileMatrices"][i]["scaleDenominator"] * 0.28e-3 / mpu
            )
            v2_tms["tileMatrices"][i]["pointOfOrigin"] = v2_tms["tileMatrices"][i].pop(
                "topLeftCorner"
            )
            v2_tms["tileMatrices"][i]["id"] = v2_tms["tileMatrices"][i].pop(
                "identifier"
            )
            del v2_tms["tileMatrices"][i]["type"]

        return TileMatrixSet(**v2_tms)

    @classmethod
    def custom(
        cls,
        extent: list[float],
        crs: pyproj.CRS,
        tile_width: int = 256,
        tile_height: int = 256,
        matrix_scale: list | None = None,
        extent_crs: pyproj.CRS | None = None,
        minzoom: int = 0,
        maxzoom: int = 24,
        title: str | None = None,
        id: str | None = None,
        ordered_axes: list[str] | None = None,
        screen_pixel_size: float = 0.28e-3,
        decimation_base: int = 2,
        corner_of_origin: Literal["topLeft", "bottomLeft"] = "topLeft",
        point_of_origin: list[float] = None,
        **kwargs: Any,
    ):
        """
        Construct a custom TileMatrixSet.

        Attributes
        ----------
        extent: list
            Bounding box of the Tile Matrix Set, (left, bottom, right, top).
        crs: pyproj.CRS
            Tile Matrix Set coordinate reference system
        tile_width: int
            Width of each tile of this tile matrix in pixels (default is 256).
        tile_height: int
            Height of each tile of this tile matrix in pixels (default is 256).
        matrix_scale: list
            Tiling schema coalescence coefficient (default: [1, 1] for EPSG:3857).
            Should be set to [2, 1] for EPSG:4326.
            see: http://docs.opengeospatial.org/is/17-083r2/17-083r2.html#14
        extent_crs: pyproj.CRS
            Extent's coordinate reference system, as a pyproj CRS object.
            (default: same as input crs)
        minzoom: int
            Tile Matrix Set minimum zoom level (default is 0).
        maxzoom: int
            Tile Matrix Set maximum zoom level (default is 24).
        title: str, optional
            Tile Matrix Set title
        id: str, optional
            Tile Matrix Set identifier
        ordered_axes: list of str, optional
            Override Axis order (e.g `["N", "S"]`) else default to CRS's metadata
        screen_pixel_size: float, optional
            Rendering pixel size. 0.28 mm was the actual pixel size of a common display from 2005 and considered as standard by OGC.
        decimation_base: int, optional
            How tiles are divided at each zoom level (default is 2). Must be greater than 1.
        corner_of_origin: str, optional
            Corner of origin for the TMS, either 'topLeft' or 'bottomLeft'
        point_of_origin: list, optional
            Point of origin for the TMS, (x, y) coordinates in the TMS CRS.
        kwargs: Any
            Attributes to forward to the TileMatrixSet

        Returns:
        --------
        TileMatrixSet

        """
        matrix_scale = matrix_scale or [1, 1]

        if ordered_axes:
            is_inverted = ordered_axis_inverted(ordered_axes)
        else:
            is_inverted = crs_axis_inverted(crs)

        if extent_crs:
            transform = pyproj.Transformer.from_crs(extent_crs, crs, always_xy=True)
            left, bottom, right, top = extent
            extent = list(
                transform.transform_bounds(left, bottom, right, top, densify_pts=21)
            )

        if decimation_base <= 1:
            raise ValueError(
                "Custom TileMatrixSet requires a decimation base that is greater than 1."
            )

        bbox = BoundingBox(*extent)
        if not point_of_origin:
            if corner_of_origin == "topLeft":
                x_origin = bbox.left if not is_inverted else bbox.top
                y_origin = bbox.top if not is_inverted else bbox.left
                point_of_origin = [x_origin, y_origin]
            elif corner_of_origin == "bottomLeft":
                x_origin = bbox.left if not is_inverted else bbox.bottom
                y_origin = bbox.bottom if not is_inverted else bbox.left
                point_of_origin = [x_origin, y_origin]
            else:
                raise ValueError(
                    f"Invalid `corner_of_origin` value: {corner_of_origin},  must be either 'topLeft' or 'bottomLeft'"
                )

        width = abs(bbox.right - bbox.left)
        height = abs(bbox.top - bbox.bottom)
        mpu = meters_per_unit(crs)

        tile_matrices: list[TileMatrix] = []
        for zoom in range(minzoom, maxzoom + 1):
            res = max(
                width / (tile_width * matrix_scale[0]) / float(decimation_base) ** zoom,
                height
                / (tile_height * matrix_scale[1])
                / float(decimation_base) ** zoom,
            )
            tile_matrices.append(
                TileMatrix(
                    **{
                        "id": str(zoom),
                        "scaleDenominator": res * mpu / screen_pixel_size,
                        "cellSize": res,
                        "cornerOfOrigin": corner_of_origin,
                        "pointOfOrigin": point_of_origin,
                        "tileWidth": tile_width,
                        "tileHeight": tile_height,
                        "matrixWidth": matrix_scale[0] * decimation_base**zoom,
                        "matrixHeight": matrix_scale[1] * decimation_base**zoom,
                    }
                )
            )

        if crs.to_authority(min_confidence=20):
            crs_data: Any = CRS_to_uri(crs)

            # Some old Proj version might not support URI
            # so we fall back to wkt
            try:
                pyproj.CRS.from_user_input(crs_data)
            except CRSError:
                crs_data = {"wkt": crs.to_json_dict()}

        else:
            crs_data = {"wkt": crs.to_json_dict()}

        return cls(
            crs=crs_data,
            tileMatrices=tile_matrices,
            id=id,
            title=title,
            **kwargs,
        )

    def matrix(self, zoom: int) -> TileMatrix:
        """Return the TileMatrix for a specific zoom."""
        if (idx := self._tile_matrices_idx.get(zoom, None)) is not None:
            return self.tileMatrices[idx]

        #######################################################################
        # If user wants a deeper matrix we calculate it
        #######################################################################
        if self.is_variable:
            raise InvalidZoomError(
                f"TileMatrix not found for level: {zoom} - Unable to construct tileMatrix for TMS with variable width"
            )

        matrix_scale = list(
            {
                round(
                    self.tileMatrices[idx].scaleDenominator
                    / self.tileMatrices[idx - 1].scaleDenominator,
                    2,
                )
                for idx in range(1, len(self.tileMatrices))
            }
        )
        if len(matrix_scale) > 1:
            raise InvalidZoomError(
                f"TileMatrix not found for level: {zoom} - Unable to construct tileMatrix for TMS with variable scale"
            )

        warnings.warn(
            f"TileMatrix not found for level: {zoom} - Creating values from TMS Scale.",
            UserWarning,
            stacklevel=1,
        )

        # TODO: what if we want to construct a matrix for a level up ?
        tile_matrix = self.tileMatrices[-1]
        factor = 1 / matrix_scale[0]
        while not str(zoom) == tile_matrix.id:
            tile_matrix = TileMatrix(
                id=str(int(tile_matrix.id) + 1),
                scaleDenominator=tile_matrix.scaleDenominator / factor,
                cellSize=tile_matrix.cellSize / factor,
                cornerOfOrigin=tile_matrix.cornerOfOrigin,
                pointOfOrigin=tile_matrix.pointOfOrigin,
                tileWidth=tile_matrix.tileWidth,
                tileHeight=tile_matrix.tileHeight,
                matrixWidth=int(tile_matrix.matrixWidth * factor),
                matrixHeight=int(tile_matrix.matrixHeight * factor),
            )

        return tile_matrix

    def _matrix_origin(self, matrix: TileMatrix) -> Coords:
        """Return the Origin coordinates of the matrix."""
        origin_x = (
            matrix.pointOfOrigin[1] if self._invert_axis else matrix.pointOfOrigin[0]
        )
        origin_y = (
            matrix.pointOfOrigin[0] if self._invert_axis else matrix.pointOfOrigin[1]
        )
        return Coords(origin_x, origin_y)

    def zoom_for_res(
        self,
        res: float,
        max_z: int | None = None,
        zoom_level_strategy: str = "auto",
        min_z: int | None = None,
    ) -> int:
        """Get TMS zoom level corresponding to a specific resolution.

        Args:
            res (float): Resolution in TMS unit.
            max_z (int): Maximum zoom level (default is tms maxzoom).
            zoom_level_strategy (str): Strategy to determine zoom level (same as in GDAL 3.2).
                LOWER will select the zoom level immediately below the theoretical computed non-integral zoom level.
                On the contrary, UPPER will select the immediately above zoom level.
                Defaults to AUTO which selects the closest zoom level.
                ref: https://gdal.org/drivers/raster/cog.html#raster-cog
            min_z (int): Minimum zoom level (default is tms minzoom).

        Returns:
            int: TMS zoom for a given resolution.

        Examples:
            >>> zoom_for_res(430.021)

        """
        if max_z is None:
            max_z = self.maxzoom

        if min_z is None:
            min_z = self.minzoom

        # Freely adapted from https://github.com/OSGeo/gdal/blob/dc38aa64d779ecc45e3cd15b1817b83216cf96b8/gdal/frmts/gtiff/cogdriver.cpp#L272-L305
        for zoom_level in range(min_z, max_z + 1):
            matrix_res = self.matrix(zoom_level).cellSize
            if res > matrix_res or abs(res - matrix_res) / matrix_res <= 1e-8:
                break

        if zoom_level > 0 and abs(res - matrix_res) / matrix_res > 1e-8:
            if zoom_level_strategy.lower() == "lower":
                zoom_level = max(zoom_level - 1, min_z)

            elif zoom_level_strategy.lower() == "upper":
                zoom_level = min(zoom_level, max_z)

            elif zoom_level_strategy.lower() == "auto":
                if (self.matrix(max(zoom_level - 1, min_z)).cellSize / res) < (
                    res / matrix_res
                ):
                    zoom_level = max(zoom_level - 1, min_z)

            else:
                raise ValueError(
                    f"Invalid strategy: {zoom_level_strategy}. Should be one of lower|upper|auto"
                )

        return zoom_level

    def intersect_tms(self, bbox: BoundingBox) -> bool:
        """Check if a bounds intersects with the TMS bounds."""
        tms_bounds = self.xy_bbox
        return (
            (bbox[0] < tms_bounds[2])
            and (bbox[2] > tms_bounds[0])
            and (bbox[3] > tms_bounds[1])
            and (bbox[1] < tms_bounds[3])
        )

    def lnglat(self, x: float, y: float, truncate: bool = False) -> Coords:
        """Transform point(x,y) to geographic longitude and latitude."""
        inside = point_in_bbox(Coords(x, y), self.xy_bbox)
        if not inside:
            warnings.warn(
                f"Point ({x}, {y}) is outside TMS bounds {list(self.xy_bbox)}.",
                PointOutsideTMSBounds,
                stacklevel=1,
            )

        lng, lat = self._to_geographic.transform(x, y)

        if truncate:
            lng, lat = truncate_coordinates(lng, lat, self.bbox)

        return Coords(lng, lat)

    def xy(self, lng: float, lat: float, truncate: bool = False) -> Coords:
        """Transform geographic longitude and latitude coordinates to TMS CRS."""
        if truncate:
            lng, lat = truncate_coordinates(lng, lat, self.bbox)

        inside = point_in_bbox(Coords(lng, lat), self.bbox)
        if not inside:
            warnings.warn(
                f"Point ({lng}, {lat}) is outside TMS bounds {list(self.bbox)}.",
                PointOutsideTMSBounds,
                stacklevel=1,
            )

        x, y = self._from_geographic.transform(lng, lat)

        return Coords(x, y)

    def _tile(
        self,
        xcoord: float,
        ycoord: float,
        zoom: int,
        ignore_coalescence: bool = True,
    ) -> Tile:
        """
        Get the tile containing a Point (in TMS CRS).

        Parameters
        ----------
        xcoord, ycoord : float
            A `X` and `Y` pair in TMS coordinate reference system.
        zoom : int
            The zoom level.

        Returns
        -------
        Tile

        """
        matrix = self.matrix(zoom)
        origin_x, origin_y = self._matrix_origin(matrix)

        xtile = (
            math.floor((xcoord - origin_x) / float(matrix.cellSize * matrix.tileWidth))
            if not math.isinf(xcoord)
            else 0
        )

        coord = (
            (origin_y - ycoord)
            if matrix.cornerOfOrigin == "topLeft"
            else (ycoord - origin_y)
        )
        ytile = (
            math.floor(coord / float(matrix.cellSize * matrix.tileHeight))
            if not math.isinf(ycoord)
            else 0
        )

        # avoid out-of-range tiles
        if ytile < 0:
            ytile = 0

        if ytile >= matrix.matrixHeight:
            ytile = matrix.matrixHeight - 1

        if xtile < 0:
            xtile = 0

        if xtile >= matrix.matrixWidth:
            xtile = matrix.matrixWidth - 1

        if not ignore_coalescence:
            cf = (
                matrix.get_coalesce_factor(ytile)
                if matrix.variableMatrixWidths is not None
                else 1
            )
            if cf != 1 and xtile % cf:
                xtile -= xtile % cf

        return Tile(x=xtile, y=ytile, z=zoom)

    def tile(
        self,
        lng: float,
        lat: float,
        zoom: int,
        truncate=False,
        ignore_coalescence: bool = False,
        geographic_crs: pyproj.CRS | None = None,
    ) -> Tile:
        """
        Get the tile for a given geographic longitude and latitude pair.

        Parameters
        ----------
        lng, lat : float
            A longitude and latitude pair in geographic coordinate reference system.
        zoom : int
            The zoom level.
        truncate : bool
            Whether or not to truncate inputs to limits of TMS geographic bounds.
        ignore_coalescence : bool
            Whether or not to ignore coalescence factor for TMS with variable matrix width.
        geographic_crs: pyproj.CRS, optional
            Geographic CRS of the given coordinates. Default to TMS's Geographic CRS.

        Returns
        -------
        Tile

        """
        geographic_crs = geographic_crs or self.geographic_crs or WGS84_CRS
        _from_geographic = TransformerFromCRS(
            geographic_crs, self.crs._pyproj_crs, always_xy=True
        )
        _to_geographic = TransformerFromCRS(
            self.crs._pyproj_crs, geographic_crs, always_xy=True
        )

        if truncate:
            left, bottom, right, top = self.xy_bbox
            bbox = BoundingBox(
                *_to_geographic.transform_bounds(
                    left, bottom, right, top, densify_pts=21
                ),
            )
            lng, lat = truncate_coordinates(lng, lat, bbox)

        x, y = _from_geographic.transform(lng, lat)
        if not point_in_bbox(Coords(x, y), self.xy_bbox):
            warnings.warn(
                f"Point ({lng}, {lat}) is outside TMS bounds.",
                PointOutsideTMSBounds,
                stacklevel=1,
            )

        return self._tile(x, y, zoom, ignore_coalescence=ignore_coalescence)

    def _ul(self, *tile: Tile) -> Coords:
        """
        Return the upper left coordinate of the tile in TMS coordinate reference system.

        Attributes
        ----------
        tile: (x, y, z) tile coordinates or a Tile object we want the upper left coordinates of.

        Returns
        -------
        Coords: The upper left coordinates of the input tile.

        """
        t = _parse_tile_arg(*tile)

        matrix = self.matrix(t.z)
        origin_x, origin_y = self._matrix_origin(matrix)

        cf = (
            matrix.get_coalesce_factor(t.y)
            if matrix.variableMatrixWidths is not None
            else 1
        )
        x_coord = (
            origin_x + math.floor(t.x / cf) * matrix.cellSize * cf * matrix.tileWidth
        )
        y_coord = (
            origin_y - t.y * matrix.cellSize * matrix.tileHeight
            if matrix.cornerOfOrigin == "topLeft"
            else origin_y + (t.y + 1) * matrix.cellSize * matrix.tileHeight
        )

        return Coords(x_coord, y_coord)

    def _lr(self, *tile: Tile) -> Coords:
        """
        Return the lower right coordinate of the tile in TMS coordinate reference system.

        Attributes
        ----------
        tile: (x, y, z) tile coordinates or a Tile object we want the lower right coordinates of.

        Returns
        -------
        Coords: The lower right coordinates of the input tile.

        """
        t = _parse_tile_arg(*tile)

        matrix = self.matrix(t.z)
        origin_x, origin_y = self._matrix_origin(matrix)

        cf = (
            matrix.get_coalesce_factor(t.y)
            if matrix.variableMatrixWidths is not None
            else 1
        )
        x_coord = (
            origin_x
            + (math.floor(t.x / cf) + 1) * matrix.cellSize * cf * matrix.tileWidth
        )
        y_coord = (
            origin_y - (t.y + 1) * matrix.cellSize * matrix.tileHeight
            if matrix.cornerOfOrigin == "topLeft"
            else origin_y + t.y * matrix.cellSize * matrix.tileHeight
        )

        return Coords(x_coord, y_coord)

    def xy_bounds(self, *tile: Tile) -> BoundingBox:
        """
        Return the bounding box of the tile in TMS coordinate reference system.

        Attributes
        ----------
        tile: A tuple of (x, y, z) tile coordinates or a Tile object we want the bounding box of.

        Returns
        -------
        BoundingBox: The bounding box of the input tile.

        """
        t = _parse_tile_arg(*tile)

        matrix = self.matrix(t.z)
        origin_x, origin_y = self._matrix_origin(matrix)

        cf = (
            matrix.get_coalesce_factor(t.y)
            if matrix.variableMatrixWidths is not None
            else 1
        )

        left = origin_x + math.floor(t.x / cf) * matrix.cellSize * cf * matrix.tileWidth
        right = (
            origin_x
            + (math.floor(t.x / cf) + 1) * matrix.cellSize * cf * matrix.tileWidth
        )
        if matrix.cornerOfOrigin == "topLeft":
            top = origin_y - t.y * matrix.cellSize * matrix.tileHeight
            bottom = origin_y - (t.y + 1) * matrix.cellSize * matrix.tileHeight
        else:
            bottom = origin_y + t.y * matrix.cellSize * matrix.tileHeight
            top = origin_y + (t.y + 1) * matrix.cellSize * matrix.tileHeight

        return BoundingBox(left, bottom, right, top)

    def ul(self, *tile: Tile) -> Coords:
        """
        Return the upper left coordinates of the tile in geographic coordinate reference system.

        Attributes
        ----------
        tile (tuple or Tile): (x, y, z) tile coordinates or a Tile object we want the upper left geographic coordinates of.

        Returns
        -------
        Coords: The upper left geographic coordinates of the input tile.

        """
        t = _parse_tile_arg(*tile)

        x, y = self._ul(t)
        return Coords(*self.lnglat(x, y))

    def lr(self, *tile: Tile) -> Coords:
        """
        Return the lower right coordinates of the tile in geographic coordinate reference system.

        Attributes
        ----------
        tile (tuple or Tile): (x, y, z) tile coordinates or a Tile object we want the lower right geographic coordinates of.

        Returns
        -------
        Coords: The lower right geographic coordinates of the input tile.

        """
        t = _parse_tile_arg(*tile)

        x, y = self._lr(t)
        return Coords(*self.lnglat(x, y))

    def bounds(self, *tile: Tile) -> BoundingBox:
        """
        Return the bounding box of the tile in geographic coordinate reference system.

        Attributes
        ----------
        tile (tuple or Tile): A tuple of (x, y, z) tile coordinates or a Tile object we want the bounding box of.

        Returns
        -------
        BoundingBox: The bounding box of the input tile.

        """
        _left, _bottom, _right, _top = self.xy_bounds(*tile)
        left, top = self.lnglat(_left, _top)
        right, bottom = self.lnglat(_right, _bottom)

        return BoundingBox(left, bottom, right, top)

    @cached_property
    def xy_bbox(self):
        """Return TMS bounding box in TileMatrixSet's CRS."""
        zoom = self.minzoom
        matrix = self.matrix(zoom)

        left, top = self._ul(Tile(0, 0, zoom))
        right, bottom = self._lr(
            Tile(matrix.matrixWidth - 1, matrix.matrixHeight - 1, zoom)
        )
        return BoundingBox(left, bottom, right, top)

    @property
    def bbox(self):
        """Return TMS bounding box in geographic coordinate reference system."""
        left, bottom, right, top = self.xy_bbox
        return BoundingBox(
            *self._to_geographic.transform_bounds(
                left,
                bottom,
                right,
                top,
                densify_pts=21,
            )
        )

    def tiles(  # noqa: C901
        self,
        west: float,
        south: float,
        east: float,
        north: float,
        zooms: Sequence[int],
        truncate: bool = False,
        geographic_crs: pyproj.CRS | None = None,
    ) -> Iterator[Tile]:
        """
        Get the tiles overlapped by a geographic bounding box

        Original code from https://github.com/mapbox/mercantile/blob/master/mercantile/__init__.py#L424

        Parameters
        ----------
        west, south, east, north : sequence of float
            Bounding values in decimal degrees (geographic CRS).
        zooms : int or sequence of int
            One or more zoom levels.
        truncate : bool, optional
            Whether or not to truncate inputs to TMS limits.
        geographic_crs: pyproj.CRS, optional
            Geographic CRS of the given coordinates. Default to TMS's Geographic CRS

        Yields
        ------
        Tile

        Notes
        -----
        A small epsilon is used on the south and east parameters so that this
        function yields exactly one tile when given the bounds of that same tile.

        """
        if any(math.isnan(coord) for coord in (west, south, east, north)):
            raise ValueError("All coordinates must be finite")

        if isinstance(zooms, int):
            zooms = (zooms,)

        geographic_crs = geographic_crs or self.geographic_crs or WGS84_CRS
        _from_geographic = TransformerFromCRS(
            geographic_crs, self.crs._pyproj_crs, always_xy=True
        )
        _to_geographic = TransformerFromCRS(
            self.crs._pyproj_crs, geographic_crs, always_xy=True
        )

        # TMS bbox
        left, bottom, right, top = self.xy_bbox
        bbox = BoundingBox(
            *_to_geographic.transform_bounds(left, bottom, right, top, densify_pts=21),
        )

        if truncate:
            west, south = truncate_coordinates(west, south, bbox)
            east, north = truncate_coordinates(east, north, bbox)

        if west > east:
            bbox_west = (bbox.left, south, east, north)
            bbox_east = (west, south, bbox.right, north)
            bboxes = [bbox_west, bbox_east]
        else:
            bboxes = [(west, south, east, north)]

        for w, s, e, n in bboxes:
            # Clamp bounding values.
            es_contain_180th = lons_contain_antimeridian(e, bbox.right)
            w = max(bbox.left, w)
            s = max(bbox.bottom, s)
            e = max(bbox.right, e) if es_contain_180th else min(bbox.right, e)
            n = min(bbox.top, n)

            w, n = _from_geographic.transform(w + LL_EPSILON, n - LL_EPSILON)
            e, s = _from_geographic.transform(e - LL_EPSILON, s + LL_EPSILON)
            for z in zooms:
                nw_tile = self._tile(w, n, z, ignore_coalescence=True)
                se_tile = self._tile(e, s, z, ignore_coalescence=True)
                minx = min(nw_tile.x, se_tile.x)
                maxx = max(nw_tile.x, se_tile.x)
                miny = min(nw_tile.y, se_tile.y)
                maxy = max(nw_tile.y, se_tile.y)

                matrix = self.matrix(z)
                for j in range(miny, maxy + 1):
                    cf = (
                        matrix.get_coalesce_factor(j)
                        if matrix.variableMatrixWidths is not None
                        else 1
                    )
                    for i in range(minx, maxx + 1):
                        if cf != 1 and i % cf:
                            continue

                        yield Tile(i, j, z)

    def feature(
        self,
        tile: Tile,
        fid: str | None = None,
        props: dict | None = None,
        buffer: NumType | None = None,
        precision: int | None = None,
        projected: bool = False,
        geographic_crs: pyproj.CRS | None = None,
    ) -> dict:
        """
        Get the GeoJSON feature corresponding to a tile.

        Originally from https://github.com/mapbox/mercantile/blob/master/mercantile/__init__.py

        Parameters
        ----------
        tile : Tile or sequence of int
            May be be either an instance of Tile or 3 ints, X, Y, Z.
        fid : str, optional
            A feature id.
        props : dict, optional
            Optional extra feature properties.
        buffer : float, optional
            Optional buffer distance for the GeoJSON polygon.
        precision: float
            If >= 0, geometry coordinates will be rounded to this number of decimal,
            otherwise original coordinate values will be preserved (default).
        projected : bool, optional
            Return coordinates in TMS projection. Default is false.
        geographic_crs: pyproj.CRS, optional
            Geographic CRS to use when `projected=False`. Default to 'EPSG:4326' as per GeoJSON specification.
            .

        Returns
        -------
        dict

        """
        geographic_crs = geographic_crs or WGS84_CRS

        feature_crs = self.crs._pyproj_crs
        west, south, east, north = self.xy_bounds(tile)

        if not projected:
            feature_crs = geographic_crs
            tr = pyproj.Transformer.from_crs(
                self.crs._pyproj_crs, geographic_crs, always_xy=True
            )

            west, south, east, north = tr.transform_bounds(
                west, south, east, north, densify_pts=21
            )

        if buffer:
            west -= buffer
            south -= buffer
            east += buffer
            north += buffer

        if precision and precision >= 0:
            west, south, east, north = (
                round(v, precision) for v in (west, south, east, north)
            )

        bbox = [min(west, east), min(south, north), max(west, east), max(south, north)]
        geom = bbox_to_feature(west, south, east, north)

        xyz = str(tile)
        feat: dict[str, Any] = {
            "type": "Feature",
            "bbox": bbox,
            "id": xyz,
            "geometry": geom,
            "properties": {
                "title": f"XYZ tile {xyz}",
                "tms": self.id,
                "tms_crs": CRS_to_uri(self.crs._pyproj_crs),
            },
        }

        if feature_crs != WGS84_CRS:
            warnings.warn(
                "CRS is no longer part of the GeoJSON specification."
                "Other projection than EPSG:4326 might not be supported.",
                UserWarning,
                stacklevel=1,
            )

            if feature_crs.to_authority(min_confidence=20):
                feat.update(
                    {
                        "crs": {
                            "type": "name",
                            "properties": {"name": CRS_to_uri(feature_crs)},
                        }
                    }
                )
            else:
                feat.update(
                    {
                        "crs": {
                            "type": "wkt",
                            "properties": {"wkt": feature_crs.to_wkt()},
                        }
                    }
                )

        if props:
            feat["properties"].update(props)

        if fid is not None:
            feat["id"] = fid

        return feat

    def quadkey(self, *tile: Tile) -> str:
        """Get the quadkey of a tile

        Parameters
        ----------
        tile : Tile or sequence of int
            May be be either an instance of Tile or 3 ints, X, Y, Z.

        Returns
        -------
        str

        """
        if not self.is_quadtree:
            raise NoQuadkeySupport(
                "This Tile Matrix Set doesn't support 2 x 2 quadkeys."
            )

        t = _parse_tile_arg(*tile)

        qk = []
        for z in range(t.z, self.minzoom, -1):
            digit = 0
            mask = 1 << (z - 1)
            if t.x & mask:
                digit += 1
            if t.y & mask:
                digit += 2
            qk.append(str(digit))

        return "".join(qk)

    def quadkey_to_tile(self, qk: str) -> Tile:
        """Get the tile corresponding to a quadkey

        Parameters
        ----------
        qk : str
            A quadkey string.

        Returns
        -------
        Tile

        """
        if not self.is_quadtree:
            raise NoQuadkeySupport(
                "This Tile Matrix Set doesn't support 2 x 2 quadkeys."
            )

        if len(qk) == 0:
            return Tile(0, 0, 0)

        xtile, ytile = 0, 0
        for i, digit in enumerate(reversed(qk)):
            mask = 1 << i
            if digit == "1":
                xtile = xtile | mask
            elif digit == "2":
                ytile = ytile | mask
            elif digit == "3":
                xtile = xtile | mask
                ytile = ytile | mask
            elif digit != "0":
                raise QuadKeyError("Unexpected quadkey digit: %r", digit)

        return Tile(xtile, ytile, i + 1)

    def minmax(self, zoom: int) -> dict:
        """Return TileMatrix Extrema.

        Parameters
        ----------
        zoom : int
            The zoom level.

        Returns
        -------
        dict

        """
        m = self.matrix(zoom)
        return {
            "x": {"min": 0, "max": m.matrixWidth - 1},
            "y": {"min": 0, "max": m.matrixHeight - 1},
        }

    def is_valid(self, *tile: Tile, strict: bool = True) -> bool:
        """Check if a tile is valid."""
        t = _parse_tile_arg(*tile)

        disable_overzoom = self.is_variable or strict
        if t.z < self.minzoom or (disable_overzoom and t.z > self.maxzoom):
            return False

        matrix = self.matrix(t.z)
        validx = 0 <= t.x <= matrix.matrixWidth - 1
        validy = 0 <= t.y <= matrix.matrixHeight - 1

        return validx and validy

    def neighbors(self, *tile: Tile) -> list[Tile]:
        """The neighbors of a tile

        The neighbors function makes no guarantees regarding neighbor tile
        ordering.

        The neighbors function returns up to eight neighboring tiles, where
        tiles will be omitted when they are not valid.

        Parameters
        ----------
        tile : Tile or sequence of int
            May be be either an instance of Tile or 3 ints, X, Y, Z.

        Returns
        -------
        list

        """
        t = _parse_tile_arg(*tile)
        matrix = self.matrix(t.z)
        x = t.x
        y = t.y

        tiles = set()

        miny = max(0, y - 1)
        maxy = min(y + 1, matrix.matrixHeight - 1)

        cf = (
            matrix.get_coalesce_factor(y)
            if matrix.variableMatrixWidths is not None
            else 1
        )

        if cf != 1:
            if x % cf:
                x -= x % cf
            minx = max(0, x - (x % cf) - 1)
            maxx = min(x + (x % cf) + cf, matrix.matrixWidth - 1)

        else:
            minx = max(0, x - 1)
            maxx = min(x + 1, matrix.matrixWidth - 1)

        for ytile in range(miny, maxy + 1):
            cf = (
                matrix.get_coalesce_factor(ytile)
                if matrix.variableMatrixWidths is not None
                else 1
            )
            for xtile in range(minx, maxx + 1):
                nx = xtile
                if cf != 1 and nx % cf:
                    nx = nx - nx % cf

                if nx == x and ytile == y:
                    continue

                tiles.add(Tile(x=nx, y=ytile, z=t.z))

        return sorted(tiles)

    def parent(self, *tile: Tile, zoom: int = None):
        """Get the parent of a tile

        The parent is the tile of one zoom level lower that contains the
        given "child" tile.

        Parameters
        ----------
        tile : Tile or sequence of int
            May be be either an instance of Tile or 3 ints, X, Y, Z.
        zoom : int, optional
            Determines the *zoom* level of the returned parent tile.
            This defaults to one lower than the tile (the immediate parent).

        Returns
        -------
        list: list of Tile

        """
        t = _parse_tile_arg(*tile)

        if t.z == self.minzoom:
            return []

        if zoom is not None and t.z <= zoom:
            raise InvalidZoomError("zoom must be less than that of the input tile")

        target_zoom = t.z - 1 if zoom is None else zoom

        # buffer value to apply on bbox
        res = self.matrix(t.z).cellSize / 10.0
        bbox = self.xy_bounds(t)
        ul_tile = self._tile(bbox.left + res, bbox.top - res, target_zoom)
        lr_tile = self._tile(bbox.right - res, bbox.bottom + res, target_zoom)

        tiles = []
        matrix = self.matrix(target_zoom)
        for j in range(ul_tile.y, lr_tile.y + 1):
            cf = (
                matrix.get_coalesce_factor(j)
                if matrix.variableMatrixWidths is not None
                else 1
            )
            for i in range(ul_tile.x, lr_tile.x + 1):
                if cf != 1 and i % cf:
                    continue
                tiles.append(Tile(i, j, target_zoom))

        return tiles

    def children(self, *tile: Tile, zoom: int = None):
        """Get the children of a tile

        The children are ordered: top-left, top-right, bottom-right, bottom-left.

        Parameters
        ----------
        tile : Tile or sequence of int
            May be be either an instance of Tile or 3 ints, X, Y, Z.
        zoom : int, optional
            Determines the *zoom* level of the returned child tiles.
            This defaults to one higher than the tile (the immediate children).

        Returns
        -------
        list: list of Tile

        """
        t = _parse_tile_arg(*tile)

        if zoom is not None and t.z > zoom:
            raise InvalidZoomError("zoom must be greater than that of the input tile")

        target_zoom = t.z + 1 if zoom is None else zoom

        # buffer value to apply on bbox
        res = self.matrix(t.z).cellSize / 10.0

        bbox = self.xy_bounds(t)
        ul_tile = self._tile(bbox.left + res, bbox.top - res, target_zoom)
        lr_tile = self._tile(bbox.right - res, bbox.bottom + res, target_zoom)

        tiles = []
        matrix = self.matrix(target_zoom)
        for j in range(ul_tile.y, lr_tile.y + 1):
            cf = (
                matrix.get_coalesce_factor(j)
                if matrix.variableMatrixWidths is not None
                else 1
            )
            for i in range(ul_tile.x, lr_tile.x + 1):
                if cf != 1 and i % cf:
                    continue
                tiles.append(Tile(i, j, target_zoom))

        return tiles

    def matrix_to_geojson(
        self,
        level: int,
        precision: int | None = None,
        buffer: NumType | None = None,
        geographic: bool = True,
        geographic_crs: pyproj.CRS | None = None,
    ) -> Iterator[dict]:
        """Yield GeoJSON representation of the tile matrix set."""
        matrix = self.matrix(level)

        for y in range(0, matrix.matrixHeight):
            cf = (
                matrix.get_coalesce_factor(y)
                if matrix.variableMatrixWidths is not None
                else 1
            )
            for x in range(0, matrix.matrixWidth):
                if cf != 1 and x % cf:
                    continue

                feature = self.feature(
                    Tile(x, y, level),
                    projected=not geographic,
                    buffer=buffer,
                    precision=precision,
                    geographic_crs=geographic_crs,
                )
                feature["properties"] = {
                    "x": x,
                    "y": y,
                    "z": level,
                }

                yield feature
