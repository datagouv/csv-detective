import json
from tempfile import NamedTemporaryFile
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from csv_detective.explore_csv import routine, validate_then_detect
from csv_detective.parsing.csv import CHUNK_SIZE
from csv_detective.validate import validate


def set_nested_value(source_dict: dict, key_chain: list[str], value):
    current_dict = source_dict
    for key in key_chain[:-1]:
        if key not in current_dict:
            current_dict[key] = {}
        current_dict = current_dict[key]
    current_dict[key_chain[-1]] = value


def get_nested_value(source_dict: dict, key_chain: list[str]):
    result = source_dict
    for k in key_chain:
        result = result[k]
    return result


@pytest.mark.parametrize(
    "_params",
    (
        ((True, dict), {}),
        ((False, None), {"separator": "|"}),
        ((False, None), {"encoding": "unknown"}),
        ((False, None), {"header": ["a", "b"]}),
        (
            (False, None),
            {
                "columns.NUMCOM": {
                    "python_type": "int",
                    "format": "int",
                    "score": 1.0,
                },
            },
        ),
    ),
)
def test_validation(_params):
    (should_be_valid, analysis_type), modif_previous_analysis = _params
    with open("tests/data/a_test_file.json", "r") as f:
        previous_analysis = json.load(f)
    for dotkey in modif_previous_analysis:
        keys = dotkey.split(".")
        set_nested_value(previous_analysis, keys, modif_previous_analysis[dotkey])
    is_valid, analysis, col_values = validate(
        "tests/data/a_test_file.csv",
        previous_analysis=previous_analysis,
    )
    assert is_valid == should_be_valid
    if analysis_type is None:
        assert analysis is None
    else:
        assert isinstance(analysis, analysis_type)
    if should_be_valid:
        assert isinstance(col_values, dict)
    else:
        assert col_values is None


def test_validation_crash_in_chunks():
    # previous analysis had "," for sep, it's now ";" but there are "," in rows
    cols = ["col1", "col2", "col3"]
    expected_content = f"{';'.join(cols)}\n"
    for _ in range(100):
        expected_content = f"a;{_};{'a,b' if _ < 50 else 'a,b,c'}\n"
    previous_analysis = {
        "encoding": "utf-8",
        "separator": ",",
        "header_row_idx": 0,
        "header": cols,
        "columns": {
            col: {"python_type": "string", "format": "string", "score": 1.5} for col in cols
        },
    }
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_response = MagicMock()
        mock_response.read.return_value = expected_content.encode("utf-8")
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response
        mock_urlopen.return_value = mock_response
        is_valid, *_ = validate(
            file_path="http://example.com/test.csv",
            previous_analysis=previous_analysis,
        )
    assert is_valid is False


@pytest.mark.parametrize(
    "_params",
    (
        # int: proportion = 1, should fail (early)
        ("12", "1.2", {"python_type": "int", "format": "int", "score": 1.5}, False),
        # siren: proportion = 0.9, should fail (later)
        (
            "130025265",
            "A13794BC",
            {"python_type": "string", "format": "siren", "score": 1.5},
            False,
        ),
        # siret: proportion = 0.8, should succeed
        (
            "13002526500013",
            "A13794BC",
            {"python_type": "string", "format": "siret", "score": 1.5},
            True,
        ),
    ),
)
def test_validation_with_proportions(_params):
    # testing the behaviour for a file that has 15% invalid values, but all in a single chunk
    valid_value, invalid_value, detected, should_be_valid = _params
    url = "http://example.com/test.csv"
    expected_content = "col\n"
    for _ in range(60):
        # 60 rows of valid values
        expected_content += f"{valid_value}\n"
    for _ in range(15):
        # 15 rows of invalid values
        expected_content += f"{invalid_value}\n"
    for _ in range(25):
        # 25 rows of valid values
        expected_content += f"{valid_value}\n"
    previous_analysis = {
        "encoding": "utf-8",
        "separator": ",",
        "header_row_idx": 0,
        "header": ["col"],
        "columns": {"col": detected},
        # just setting these keys when validation is successful, they're not used for the validation itself
        "categorical": [],
        "columns_fields": {},
        "columns_labels": {},
        "formats": {},
    }
    with (
        patch("urllib.request.urlopen") as mock_urlopen,
        patch("csv_detective.validate.VALIDATION_CHUNK_SIZE", 10),
    ):
        mock_response = MagicMock()
        mock_response.read.return_value = expected_content.encode("utf-8")
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response
        is_valid, *_ = validate(
            file_path=url,
            previous_analysis=previous_analysis,
        )
    assert is_valid == should_be_valid


def test_validate_with_all_nan_column():
    """Column entirely NaN in a chunk must not crash validate.

    In some pandas versions, an empty Series with StringDtype (from read_csv(dtype=str))
    returns "" from .sum() instead of 0, causing TypeError on comparison.
    """
    previous_analysis = {
        "header": ["a", "b"],
        "columns": {
            "a": {"format": "int", "python_type": "int", "score": 1.0},
            "b": {"format": "int", "python_type": "int", "score": 1.0},
        },
        "encoding": "utf-8",
        "separator": "|",
        "header_row_idx": 0,
        "heading_columns": 0,
        "trailing_columns": 0,
        "categorical": [],
        "columns_fields": {},
        "columns_labels": {},
        "formats": {},
    }
    is_valid, _, _ = validate(
        pd.io.common.StringIO("a|b\n1|\n2|\n"),
        previous_analysis,
    )
    assert is_valid


def _date_analysis(date_format: str | None, fmt: str = "date") -> dict:
    columns: dict = {"date": {"format": fmt, "python_type": "date", "score": 1.0}}
    if date_format is not None:
        columns["date"]["date_format"] = date_format
    return {
        "header": ["date"],
        "columns": columns,
        "encoding": "utf-8",
        "separator": ";",
        "header_row_idx": 0,
        "heading_columns": 0,
        "trailing_columns": 0,
        "categorical": [],
        "columns_fields": {},
        "columns_labels": {},
        "formats": {},
    }


@pytest.mark.parametrize(
    "date_format, values, should_be_valid",
    (
        # the file is read the way the analysis says it is
        ("%d/%m/%Y", "07/03/2024\n25/12/2024\n", True),
        # 12/25/2024 cannot be read day-first, so the file no longer matches its analysis
        ("%d/%m/%Y", "07/03/2024\n12/25/2024\n", False),
        # the custom formats go through the same path
        ("csvd:%d %b %Y", "15 jan 1985\n13 février 1996\n", True),
        ("csvd:%d %b %Y", "15 jan 1985\n1996-02-13\n", False),
        # an optional midnight validates a column that mixes both spellings, and nothing else
        ("csvd:%Y-%m-%d[ 00:00:00]", "1869-01-14\n1900-02-24 00:00:00\n", True),
        ("csvd:%Y-%m-%d[ 00:00:00]", "1869-01-14\n1900-02-24 10:20:10\n", False),
        ("%Y-%m-%d 00:00:00", "1900-02-24 00:00:00\n", True),
        ("%Y-%m-%d 00:00:00", "1900-02-24 00:00:00\n1869-01-14\n", False),
        # the 12-hour clock too, whose marker strptime only reads in the C locale
        ("csvd:%d/%m/%Y %I:%M:%S %p", "06/12/2022 11:00:15 PM\n07/12/2022 09:14:34 AM\n", True),
        ("csvd:%d/%m/%Y %I:%M:%S %p", "06/12/2022 11:00:15 PM\n07/12/2022 13:14:34 PM\n", False),
        # an analysis with no format at all still validates against the generic test
        (None, "07/03/2024\n15 jan 1985\n", True),
    ),
)
def test_validate_against_the_pinned_date_format(date_format, values, should_be_valid):
    is_valid, _, _ = validate(
        pd.io.common.StringIO("date\n" + values),
        _date_analysis(date_format),
    )
    assert is_valid is should_be_valid


def test_validate_rejects_an_analysis_made_with_an_unknown_format():
    # an analysis naming a format nothing supersedes has to be redone, not crash on a KeyError
    is_valid, analysis, col_values = validate(
        pd.io.common.StringIO("date\n13 février 1996\n"),
        _date_analysis(None, fmt="a_format_no_version_ever_had"),
    )
    assert is_valid is False
    assert analysis is None and col_values is None


def test_a_superseded_format_keeps_validating_its_stored_analyses():
    # date_fr is gone but `date` reads the same values, so an analysis naming it stays valid
    # rather than forcing a full re-detection of the file
    is_valid, analysis, _ = validate(
        pd.io.common.StringIO("date\n13 février 1996\n15 decembre 2024\n"),
        _date_analysis(None, fmt="date_fr"),
    )
    assert is_valid is True
    # returned as it was recorded: the column keeps the type it was ingested with
    assert analysis["columns"]["date"]["format"] == "date_fr"


def test_a_superseded_format_still_rejects_values_it_no_longer_matches():
    is_valid, analysis, col_values = validate(
        pd.io.common.StringIO("date\n13 février 1996\nnot a date at all\n"),
        _date_analysis(None, fmt="date_fr"),
    )
    assert is_valid is False
    assert analysis is None and col_values is None


@pytest.mark.parametrize(
    "modif_previous_analysis",
    (
        {"separator": "|"},
        {"encoding": "unknown"},
        {"header": ["a", "b"]},
        {"total_lines": 100},
        {
            "columns.NUMCOM": {
                "python_type": "int",
                "format": "int",
                "score": 1.0,
            },
        },
    ),
)
def test_validate_then_detect(modif_previous_analysis):
    with open("tests/data/a_test_file.json", "r") as f:
        previous_analysis = json.load(f)
    valid_values = {}
    for dotkey in modif_previous_analysis:
        keys = dotkey.split(".")
        valid_values[dotkey] = get_nested_value(previous_analysis, keys)
        set_nested_value(previous_analysis, keys, modif_previous_analysis[dotkey])
    analysis = validate_then_detect(
        "tests/data/a_test_file.csv",
        previous_analysis=previous_analysis,
        num_rows=-1,
        output_profile=True,
        save_results=False,
    )
    # checking that if not valid, the analysis has managed to retrieve the right values
    for dotkey in modif_previous_analysis:
        assert get_nested_value(analysis, dotkey.split(".")) == valid_values[dotkey]


def test_parquet_file_validation():
    pq_path = "tests/data/file.parquet"
    analysis = routine(
        file_path=pq_path,
        num_rows=-1,
        output_profile=True,
        save_results=False,
    )
    is_valid, _, _ = validate(
        pq_path,
        analysis,
    )
    assert is_valid


def test_parquet_validation_profiles_nulls_like_the_detection(tmp_path):
    file_path = tmp_path / "with_nulls.parquet"
    pd.DataFrame(
        {
            "annee": pd.array([2015, None, 2016], dtype="Int64"),
            "latitude": [43.2872, None, -22.61],
        }
    ).to_parquet(file_path)
    detected = routine(
        file_path=str(file_path), num_rows=-1, output_profile=True, save_results=False
    )
    # a failed validation would detect again, and compare the detection with itself
    assert validate(str(file_path), detected)[0]
    validated = validate_then_detect(
        str(file_path), detected, num_rows=-1, output_profile=True, save_results=False
    )
    assert validated["profile"] == detected["profile"]


@pytest.mark.parametrize("nb_rows", (CHUNK_SIZE // 10, CHUNK_SIZE + 1))
def test_validation_with_custom_na(nb_rows):
    new_na = "Non spécifié"
    expected_content = "a,b\n" + "99,10.0\n" * nb_rows + f"{new_na},{new_na}\n"
    with NamedTemporaryFile() as tmp:
        tmp.write(expected_content.encode("utf-8"))
        tmp.flush()
        analysis = routine(
            file_path=tmp.name,
            num_rows=-1,
            output_profile=True,
            save_results=False,
            na_values=[new_na],
        )
        is_valid, _, _ = validate(
            tmp.name,
            analysis,
            na_values=[new_na],
        )
    assert is_valid
