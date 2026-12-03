import logging
import re
from itertools import islice
from time import time
from typing import Callable

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from more_itertools import chunked

from csv_detective.format import Format, get_leaf_formats
from csv_detective.parsing.csv import CHUNK_SIZE
from csv_detective.utils import display_logs_depending_process_time

# above this threshold, a column is not considered categorical
MAX_NUMBER_CATEGORICAL_VALUES = 25
RATIO_CATEGORICAL_VALUES = 0.05


def handle_empty_columns(scores: pd.DataFrame):
    # handling that empty columns score 1 everywhere
    for col in scores.columns:
        if sum(scores[col]) == len(scores):
            scores[col] = 0.0


def test_col_val(
    serie: pd.Series,
    format: Format,
    *,
    skipna: bool = True,
    limited_output: bool = False,
    zero_if_too_low: bool = True,
    verbose: bool = False,
) -> float:
    """Tests values of the serie using format.func.
         - skipna : if True indicates that NaNs are considered True
    for the serie to be detected as a certain format
    """
    if verbose:
        start = time()

    # TODO : change for a cleaner method and only test columns in modules headers
    def apply_test_func(serie: pd.Series, test_func: Callable, _range: int):
        return serie.sample(n=_range).apply(test_func)

    try:
        if skipna:
            serie = serie.dropna()
        ser_len = len(serie)
        if serie.count() == 0:
            # being here means the whole column is NaN, so if skipna it's a pass
            return 1.0 if skipna else 0.0
        if not limited_output or format.proportion < 1:
            # we want or have to go through the whole column to have the proportion
            value_counts = serie.value_counts()
            unique_results = value_counts.index.to_series().apply(format.func)
            result: float = (unique_results * value_counts.values).sum() / ser_len
            return 0.0 if result < format.proportion and zero_if_too_low else result
        else:
            # the whole column has to be valid so we have early stops (1 then 5 rows)
            # to not waste time if directly unsuccessful
            for _range in [
                min(1, ser_len),
                min(5, ser_len),
            ]:
                if not all(apply_test_func(serie, format.func, _range)):
                    return 0.0
            return float(all(format.func(v) for v in serie.unique()))
    finally:
        if verbose and time() - start > 3:
            display_logs_depending_process_time(
                f"\t/!\\ Column '{serie.name}' took too long ({round(time() - start, 3)}s)",
                time() - start,
            )


def _test_column_with_linked_checks(
    serie: pd.Series,
    formats: dict[str, Format],
    leaf_formats: dict[str, Format],
    *,
    skipna: bool,
    limited_output: bool,
    zero_if_too_low: bool,
    verbose: bool,
) -> dict[str, float]:
    """Score every format for one column while avoiding redundant checks.

    Some formats are more specific versions of others (e.g.
    ``float`` → ``latitude_wgs`` → ``latitude_wgs_fr_metropole``), linked
    through each format's ``parent`` attribute. Instead of running every
    format's value test independently, we:

    1. Test only *leaf* formats first (most specific end of each chain, e.g.
       ``latitude_wgs_fr_metropole`` — not ``float``, which is above it).
    2. Walk up each leaf's parent chain. For each parent not yet scored:
       - reuse the child's score for the parent if it is >= the parent's
         ``proportion`` (skip the parent test);
       - otherwise retest the parent (child failed, or score too low for the
         parent's ``proportion``).

    This saves work when a column matches a specialized format: one float
    check instead of three, for example. Copying the child score to the parent
    is an approximation (many floats are not valid latitudes) but is much
    faster than testing every format on every column.
    """
    results: dict[str, float] = {}

    # Step 1: run the expensive column test on every leaf format.
    for format_name, format in leaf_formats.items():
        results[format_name] = test_col_val(
            serie,
            format,
            skipna=skipna,
            limited_output=limited_output,
            zero_if_too_low=zero_if_too_low,
            verbose=verbose,
        )

    # Step 2: walk up parent chains, best-matching leaves first (highest
    # match rate). Shared parents (e.g. float) get scored once, not retested.
    for format_name, _score in reversed(sorted(results.items(), key=lambda item: item[1])):
        current = format_name
        parent_name = formats[current].parent
        while parent_name is not None and parent_name in formats:
            if parent_name in results:
                break  # another leaf already scored this parent
            # Reuse the child's score for the parent if it is >= the parent's
            # proportion; otherwise retest the parent.
            if results[current] >= formats[parent_name].proportion:
                results[parent_name] = results[current]
            else:
                # Child failed, or score too low for parent's stricter threshold
                # (e.g. child 85% with proportion 0.8, parent needs 100%).
                results[parent_name] = test_col_val(
                    serie,
                    formats[parent_name],
                    skipna=skipna,
                    limited_output=limited_output,
                    zero_if_too_low=zero_if_too_low,
                    verbose=verbose,
                )
            current = parent_name
            parent_name = formats[current].parent

    missing = set(formats) - set(results)
    assert not missing, f"Formats not scored: {missing}"
    return {name: results[name] for name in formats}


def test_col(
    table: pd.DataFrame,
    formats: dict[str, Format],
    *,
    limited_output: bool,
    skipna: bool = True,
    zero_if_too_low: bool = True,
    verbose: bool = False,
) -> pd.DataFrame:
    if verbose:
        start = time()
        logging.info("Testing columns to get formats")
    leaf_formats = get_leaf_formats(formats)
    column_results: dict[str, dict[str, float]] = {}
    nb_cols = len(table.columns)
    for idx, column in enumerate(table.columns):
        if verbose:
            start_col = time()
            logging.info(f"\t- Starting with column '{column}' ({idx + 1}/{nb_cols})")
        column_results[column] = _test_column_with_linked_checks(
            table[column],
            formats,
            leaf_formats,
            skipna=skipna,
            limited_output=limited_output,
            zero_if_too_low=zero_if_too_low,
            verbose=verbose,
        )
        if verbose:
            display_logs_depending_process_time(
                f'\t> Done with column "{column}" in {round(time() - start_col, 3)}s',
                time() - start_col,
            )
    if verbose:
        display_logs_depending_process_time(
            f"Done testing columns in {round(time() - start, 3)}s", time() - start
        )
    return pd.DataFrame(column_results)


def test_column_names(columns: list[str], formats: dict[str, Format], verbose: bool = False):
    if verbose:
        start = time()
        logging.info("Testing column names to get formats")

    scores = pd.DataFrame(columns=columns)
    for idx, (format_name, format) in enumerate(formats.items()):
        if verbose:
            start_type = time()
        scores.loc[format_name] = [format.column_name_score(col_name) for col_name in columns]
        if verbose:
            display_logs_depending_process_time(
                f'\t- Done with format "{format_name}" in {round(time() - start_type, 3)}s ({idx + 1}/{len(formats)})',
                time() - start_type,
            )
    if verbose:
        display_logs_depending_process_time(
            f"Done testing column names in {round(time() - start, 3)}s", time() - start
        )
    return scores


def _build_remaining_tests_per_col(
    scores: pd.DataFrame,
    mandatory_column_name_skip: dict[str, set[str]],
    known_columns: dict[str, str] = {},
) -> dict[str, list[str]]:
    # returns a dict with the table's columns as keys and the list of remaining format names to apply
    return {
        col: [
            format_name
            for format_name in scores.index
            # for parquet we know for sure some column types
            if known_columns.get(col) != format_name
            and scores.loc[format_name, col] > 0
            and format_name not in mandatory_column_name_skip.get(col, set())
        ]
        for col in scores.columns
    }


def _apply_proportion_thresholds(
    scores: pd.DataFrame,
    formats: dict[str, Format],
) -> None:
    """Zero scores still below format.proportion after full-file aggregation.

    Chunk scoring may keep fractional scores (zero_if_too_low=False) so formats
    are not eliminated mid-file; the global proportion requirement is enforced here.
    """
    for format_name, fmt in formats.items():
        if format_name not in scores.index:
            continue
        below = scores.loc[format_name] < fmt.proportion
        scores.loc[format_name, below] = 0.0


def test_col_chunks(
    table: pd.DataFrame,
    file_path: str,
    analysis: dict,
    formats: dict[str, Format],
    limited_output: bool,
    skipna: bool = True,
    na_values: list[str] | None = None,
    verbose: bool = False,
) -> tuple[pd.DataFrame, dict, dict[str, pd.Series]]:
    if verbose:
        start = time()
        logging.info("Testing columns to get formats on chunks")

    # analysing the sample to get a first guess
    scores = test_col(
        table,
        formats,
        limited_output=limited_output,
        zero_if_too_low=False,  # we don't know the valid/invalid repartition of the values in the whole table
        skipna=skipna,
        verbose=verbose,
    )
    # mandatory_column_name formats are zeroed out at the end if the column name doesn't match,
    # so there's no point running the expensive field tests on those columns
    mandatory_column_name_skip: dict[str, set[str]] = {
        col: {
            format_name
            for format_name, fmt in formats.items()
            if fmt.mandatory_column_name and fmt.column_name_score(col) == 0
        }
        for col in table.columns
    }
    handle_empty_columns(scores)
    empty_cols = {col for col in table.columns if table[col].dropna().empty}
    remaining_tests_per_col = _build_remaining_tests_per_col(scores, mandatory_column_name_skip)

    # hashing rows to get nb_duplicates
    row_hashes_count = pd.util.hash_pandas_object(table, index=False).value_counts()
    # getting values for profile to read the file only once
    col_values = {col: table[col].value_counts(dropna=False) for col in table.columns}

    # only csv files can end up here, can't chunk excel
    chunks = pd.read_csv(
        file_path,
        dtype=str,
        encoding=analysis["encoding"],
        sep=analysis["separator"],
        skiprows=analysis["header_row_idx"],
        compression=analysis.get("compression"),
        chunksize=CHUNK_SIZE,
        na_values=na_values,
    )
    analysis["total_lines"] = CHUNK_SIZE
    # number of values each column's scores were computed on
    # (missing values are not tested when skipna)
    nb_tested_values = {
        col: int(table[col].count()) if skipna else len(table) for col in table.columns
    }
    # we have read and analysed the first chunk already.
    # it's too slow to process chunks directly, but we want to keep the first analysis
    # on a "small" chunk, so partial analyses are done on batches of chunks
    for batch_number, batch in enumerate(chunked(islice(chunks, 1, None), 10), start=1):
        if verbose:
            logging.info(f"> Testing batch number {batch_number}")
        batch = pd.concat(batch, ignore_index=True)
        # we can't early stop because we need the infos of all chunks for some fields
        # and some empty-for-now columns may actually not be
        analysis["total_lines"] += len(batch)
        row_hashes_count = row_hashes_count.add(
            pd.util.hash_pandas_object(batch, index=False).value_counts(),
            fill_value=0,
        )
        for col in batch.columns:
            col_values[col] = col_values[col].add(
                batch[col].value_counts(dropna=False),
                fill_value=0,
            )
        for col in list(empty_cols):
            if not batch[col].dropna().empty:
                empty_cols.discard(col)
                remaining_tests_per_col[col] = [
                    format_name
                    for format_name in formats.keys()
                    if format_name not in mandatory_column_name_skip.get(col, set())
                ]
        for col, format_names in remaining_tests_per_col.items():
            nb_batch_tested_values = int(batch[col].count()) if skipna else len(batch)
            if nb_batch_tested_values == 0:
                # nothing tested in this batch, the scores are unchanged
                continue
            # testing each column with the tests that are still competing
            # after previous batchs analyses
            for format_name in format_names:
                batch_score = test_col_val(
                    batch[col],
                    formats[format_name],
                    limited_output=limited_output,
                    zero_if_too_low=False,
                    skipna=skipna,
                )
                # a score is the share of valid values among the tested ones, e.g. 10 values
                # scored 0.5 then a batch of 100 scored 1.0 give (5 + 100) / 110 = 0.95
                nb_valid_values = (
                    scores.loc[format_name, col] * nb_tested_values[col]
                    + batch_score * nb_batch_tested_values
                )
                scores.loc[format_name, col] = nb_valid_values / (
                    nb_tested_values[col] + nb_batch_tested_values
                )
            nb_tested_values[col] += nb_batch_tested_values
        remaining_tests_per_col = _build_remaining_tests_per_col(scores, mandatory_column_name_skip)
    analysis["nb_duplicates"] = sum(row_hashes_count > 1)
    analysis["categorical"] = [
        col
        for col, values in col_values.items()
        if len(values) <= MAX_NUMBER_CATEGORICAL_VALUES
        or (len(values) / sum(values)) <= RATIO_CATEGORICAL_VALUES
    ]
    _apply_proportion_thresholds(scores, formats)
    handle_empty_columns(scores)
    if verbose:
        display_logs_depending_process_time(
            f"Done testing chunks in {round(time() - start, 3)}s", time() - start
        )
    return scores, analysis, col_values


PYARROW_TYPE_TO_PYTHON = {
    # using regex because of bits-differing types (e.g. int32 and int64)
    # the "^" makes sure we don't consider the types of elements within structured objects (lists, dicts)
    "string$": "string",  # large_string also exists
    "^double": "float",
    "^float": "float",
    "^decimal": "float",
    "^int": "int",
    "^uint": "int",
    "^bool": "bool",
    "^date": "date",
    "^struct": "json",  # dictionary
    "^list": "json",
    "^binary": "binary",
    r"^timestamp\[\ws\]": "datetime_naive",
    r"^timestamp\[\ws,": "datetime_aware",  # the rest of the field depends on the timezone
}


def build_known_columns(table: pq.ParquetFile):
    columns = {}
    for col in table.schema_arrow:
        col_type = str(col.type)
        if col_type.startswith("dictionary"):
            # dictionaries are for columns with repeated values
            # we need to dig deeper to get the type
            col_type = str(col.type.value_type)
        try:
            columns[col.name] = next(
                pytype
                for pyartype, pytype in PYARROW_TYPE_TO_PYTHON.items()
                if re.search(pyartype, col_type)
            )
        except StopIteration:
            raise ValueError(f"Unknown pyarrow type: {col.type}")
    return columns


def test_parquet_cols(
    table: pq.ParquetFile,
    formats: dict[str, Format],
    analysis: dict,
    limited_output: bool,
    skipna: bool = True,
    verbose: bool = False,
):
    if verbose:
        start = time()
        logging.info("Testing columns to get formats on chunks")

    columns = build_known_columns(table)
    mandatory_column_name_skip: dict[str, set[str]] = {
        col: {
            format_name
            for format_name, fmt in formats.items()
            if fmt.mandatory_column_name and fmt.column_name_score(col) == 0
        }
        for col in columns.keys()
    }
    remaining_tests_per_col = {
        col: {
            format_name
            for format_name, fmt in formats.items()
            # keeping formats that have the valid python type
            if fmt.python_type == pytype
            # except if the column name doesn't fit
            and format_name not in mandatory_column_name_skip.get(col, set())
            # we already know pure types are valid, only formats remain
            and format_name != pytype
        }
        for col, pytype in columns.items()
    }
    scores = pd.DataFrame(columns=list(columns.keys()), index=list(formats.keys()))
    for col, pytype in columns.items():
        if pytype != "string":
            # setting types that we know are 100% valid from metadata
            scores.loc[pytype, col] = 1

    row_hashes_count = pd.Series()
    col_values = {col: pd.Series() for col in columns.keys()}
    # we keep the same chunk size as for csv
    for idx, batch in enumerate(table.iter_batches(CHUNK_SIZE * 10)):
        if verbose:
            logging.info(f"> Testing batch number {idx + 1}")
        batch = batch.to_pandas()
        str_batch = batch.map(
            # not simply using astype(str) because lists are numpy arrays, cast as str they lose their commas
            lambda x: str(x.tolist()) if isinstance(x, np.ndarray) else str(x)
        )
        # we can't early stop because we need the infos of all batches for some fields
        row_hashes_count = row_hashes_count.add(
            pd.util.hash_pandas_object(str_batch, index=False).value_counts(),
            fill_value=0,
        )
        for col in batch.columns:
            col_values[col] = col_values[col].add(
                str_batch[col].value_counts(dropna=False),
                fill_value=0,
            )
        for col, format_names in remaining_tests_per_col.items():
            # testing each column with the tests that are still competing
            # after previous batchs analyses
            for format_name in format_names:
                batch_col_test = test_col_val(
                    batch[col],
                    formats[format_name],
                    limited_output=limited_output,
                    skipna=skipna,
                )
                scores.loc[format_name, col] = (
                    # if this batch's column tested 0 then test fails overall
                    0
                    if batch_col_test == 0
                    # set the first score
                    else batch_col_test
                    if pd.isna(scores.loc[format_name, col])
                    # otherwise updating the score with weighted average
                    else ((scores.loc[format_name, col] * idx + batch_col_test) / (idx + 1))
                )
        remaining_tests_per_col = _build_remaining_tests_per_col(
            scores, mandatory_column_name_skip, known_columns=columns
        )
    analysis["nb_duplicates"] = sum(row_hashes_count > 1)
    analysis["categorical"] = [
        col for col, values in col_values.items() if len(values) <= MAX_NUMBER_CATEGORICAL_VALUES
    ]
    handle_empty_columns(scores)
    if verbose:
        display_logs_depending_process_time(
            f"Done testing chunks in {round(time() - start, 3)}s", time() - start
        )
    return scores.fillna(0), analysis, col_values
