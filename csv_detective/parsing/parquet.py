from io import BytesIO
from time import time

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import requests

from csv_detective.utils import (
    display_logs_depending_process_time,
    is_url,
)


def load_as_parquetfile(file_path: str) -> pq.ParquetFile:
    if is_url(file_path):
        r = requests.get(file_path)
        r.raise_for_status()
        return pq.ParquetFile(BytesIO(r.content))
    return pq.ParquetFile(file_path)


def parquet_batch_values(batch: pa.RecordBatch) -> pd.DataFrame:
    # a null in an integer column is enough to have it read as floats, and counted as "2015.0"
    # instead of "2015", which no format expecting an integer reads: asking for objects keeps the
    # integers, and casting settles the columns pandas typed on its own
    return batch.to_pandas(integer_object_nulls=True).astype(object)


def _stringify_value(value) -> str:
    if isinstance(value, np.ndarray):
        # not simply str(): lists are numpy arrays, which lose their commas when cast as str
        return str(value.tolist())
    if isinstance(value, float):
        # str() writes small and large floats in scientific notation ("1e-05"), which the float
        # format and its children (latitudes, longitudes) don't read
        return np.format_float_positional(value, trim="0")
    return str(value)


def stringify_parquet_values(values: pd.DataFrame) -> pd.DataFrame:
    """The values as the strings the formats and the profile read, the detection and the
    validation alike."""
    # nulls have to stay null: cast as str they would become the value "nan", which every format
    # is asked about and fails on, and which the profile counts as a value instead of a missing one
    return values.map(_stringify_value, na_action="ignore")


def parse_parquet(file_path: str, verbose: bool = False) -> tuple[pq.ParquetFile, dict]:
    if verbose:
        start = time()
    table = load_as_parquetfile(file_path)
    analysis = {
        "engine": "parquet",
        "header": [col.name for col in table.schema_arrow],
        "total_lines": table.metadata.num_rows,
    }
    if verbose:
        display_logs_depending_process_time(
            f"Table parsed successfully in {round(time() - start, 3)}s",
            time() - start,
        )
    return table, analysis
