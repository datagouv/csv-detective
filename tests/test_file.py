import json
from datetime import date, datetime
from tempfile import NamedTemporaryFile
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
import responses

from csv_detective import routine
from csv_detective.formats import date as date_format
from csv_detective.output.profile import create_profile
from csv_detective.parsing.csv import CHUNK_SIZE
from csv_detective.utils import sanitize_for_json
from csv_detective.validate import validate


@pytest.fixture
def mocked_responses():
    with responses.RequestsMock() as rsps:
        yield rsps


@pytest.mark.parametrize(
    "chunk_size",
    (100, 404, int(1e5)),
)
def test_columns_output_on_file(chunk_size):
    with (
        # maybe we should refactor later to avoid having to patch everywhere
        patch("csv_detective.parsing.csv.CHUNK_SIZE", chunk_size),
        patch("csv_detective.parsing.columns.CHUNK_SIZE", chunk_size),
    ):
        output = routine(
            file_path="tests/data/a_test_file.csv",
            num_rows=-1,
            output_profile=False,
            save_results=False,
        )
        assert isinstance(output, dict)
        assert output["separator"] == ";"
        assert output["header_row_idx"] == 2
        assert output["header"] == [
            "NUMCOM",
            "NOMCOM",
            "NUMDEP",
            "NOMDEP",
            "NUMEPCI",
            "NOMEPCI",
            "TXCOUVGLO_COM_2014",
            "TXCOUVGLO_DEP_2014",
            "TXCOUVGLO_EPCI_2014",
            "STRUCTURED_INFO",
            "GEO_INFO",
        ]
        assert output["total_lines"] == 404
        assert output["nb_duplicates"] == 7
        assert output["columns"]["NOMCOM"]["format"] == "commune"
        assert output["columns"]["NOMDEP"]["format"] == "departement"
        assert output["columns"]["NUMEPCI"]["format"] == "code_epci"
        assert output["columns"]["STRUCTURED_INFO"]["python_type"] == "json"
        assert output["columns"]["STRUCTURED_INFO"]["format"] == "json"
        assert output["columns"]["GEO_INFO"]["python_type"] == "json"
        assert output["columns"]["GEO_INFO"]["format"] == "geojson"


def _chunked_file(tmp_path, values):
    file_path = tmp_path / "dates.csv"
    file_path.write_text("date\n" + "".join(f"{value}\n" for value in values))
    return file_path


def _run_counting_date_tests(file_path, **kwargs):
    """Runs an analysis over 21 chunks, recording every value the date format was asked about."""
    tested = []
    real_is = date_format._is

    def counting_is(val):
        tested.append(val)
        return real_is(val)

    with (
        patch("csv_detective.parsing.csv.CHUNK_SIZE", 10),
        patch("csv_detective.parsing.columns.CHUNK_SIZE", 10),
        patch.object(date_format, "_is", counting_is),
    ):
        analysis = routine(file_path=str(file_path), num_rows=-1, save_results=False, **kwargs)
    return analysis, tested


def test_a_value_is_only_ever_tested_once_per_format(tmp_path):
    # scoring happens once on the counts of the whole file, so a value repeated across chunks
    # costs one test, not one per chunk it appears in
    values = (["01/01/2024"] * 100 + ["02/02/2024"] * 110)[:210]
    analysis, tested = _run_counting_date_tests(_chunked_file(tmp_path, values))
    assert analysis["columns"]["date"]["format"] == "date"
    assert sorted(tested) == ["01/01/2024", "02/02/2024"]


def test_a_format_gives_up_once_it_has_failed_beyond_its_tolerance(tmp_path):
    # date reads every value or none, so its budget is zero failures: the first value it cannot
    # read settles the column, and the ones behind it are never looked at
    values = ["not a date"] * 200 + ["01/01/2024"] * 10
    _, tested = _run_counting_date_tests(_chunked_file(tmp_path, values))
    assert tested == ["not a date"], "the format kept reading values after busting its budget"


def test_a_tolerant_format_spends_its_whole_budget_before_giving_up(tmp_path):
    # with half the values allowed to fail, one invalid value is not enough to rule the format
    # out, so the valid ones behind it still have to be read
    values = ["not a date"] * 100 + ["01/01/2024"] * 110
    analysis, tested = _run_counting_date_tests(
        _chunked_file(tmp_path, values),
        custom_proportions={"date": 0.5},
    )
    # the first chunk holds nothing but invalid values, yet the format is still the file's
    assert analysis["columns"]["date"]["format"] == "date"
    assert sorted(tested) == ["01/01/2024", "not a date"]


@pytest.mark.parametrize(
    "valid, invalid, expected_format",
    (
        # 9 out of 10 is the 90% email asks for, not a hair under it
        ([f"user{i}@example.com" for i in range(9)], ["not an email"], "email"),
        # 4 out of 5 is the 80% commune asks for
        (["PARIS"] * 4, ["MONCEAU-LES-MINES"], "commune"),
    ),
)
def test_a_format_reading_exactly_its_proportion_fits_the_column(
    tmp_path, valid, invalid, expected_format
):
    file_path = tmp_path / "values.csv"
    file_path.write_text("valeur\n" + "".join(f"{value}\n" for value in valid + invalid))
    analysis = routine(file_path=str(file_path), num_rows=-1, save_results=False)
    assert analysis["columns"]["valeur"]["format"] == expected_format


def test_total_lines_counts_the_file_not_the_analysed_sample(tmp_path):
    # with num_rows > 0 the analysed table is a sample of the first chunk, so counting from it
    # would report the sample size in place of the rows it stands for
    values = [f"{day:02d}/01/2024" for day in range(1, 26)]
    with (
        patch("csv_detective.parsing.csv.CHUNK_SIZE", 10),
        patch("csv_detective.parsing.columns.CHUNK_SIZE", 10),
    ):
        analysis = routine(
            file_path=str(_chunked_file(tmp_path, values)),
            num_rows=5,
            output_profile=False,
            save_results=False,
        )
    assert analysis["total_lines"] == len(values)


def test_parquet_nulls_are_not_values_to_test(tmp_path):
    # a null is not a value the format has to read: stringified it would become "nan", which no
    # format reads, and a single one of them would rule every format out of the column
    file_path = tmp_path / "with_nulls.parquet"
    pd.DataFrame(
        {
            "latitude": [43.2872, None, -22.61],
            "annee": pd.array([2015, None, 2016], dtype="Int64"),
        }
    ).to_parquet(file_path)
    analysis = routine(file_path=str(file_path), num_rows=-1, save_results=False)
    assert analysis["columns"]["latitude"]["format"] == "latitude_wgs"
    assert analysis["columns"]["annee"]["format"] == "year"


def test_a_parquet_column_of_nulls_keeps_the_type_of_its_metadata(tmp_path):
    file_path = tmp_path / "nulls.parquet"
    pd.DataFrame(
        {
            "vide": pd.array([None, None, None], dtype="Int64"),
            "annee": pd.array([2015, 2016, 2017], dtype="Int64"),
        }
    ).to_parquet(file_path)
    analysis = routine(file_path=str(file_path), num_rows=-1, save_results=False)
    assert analysis["columns"]["vide"]["python_type"] == "int"
    # and the analysis still validates the file it was made from
    assert validate(str(file_path), analysis)[0]


def test_parquet_floats_are_read_whatever_their_magnitude(tmp_path):
    # a longitude a stone's throw from Greenwich is still a longitude
    file_path = tmp_path / "points.parquet"
    pd.DataFrame({"latitude": [48.85, 1e-05, 45.1, 43.6]}).to_parquet(file_path)
    analysis = routine(file_path=str(file_path), num_rows=-1, save_results=False)
    assert analysis["columns"]["latitude"]["format"] == "latitude_wgs"


def test_parquet_profile_counts_nulls_as_missing_values(tmp_path):
    file_path = tmp_path / "with_nulls.parquet"
    pd.DataFrame(
        {
            "annee": pd.array([2015, None, 2016], dtype="Int64"),
            "horodatage": pd.to_datetime(["2020-01-01 10:00", None, "2021-05-03 08:00"]),
        }
    ).to_parquet(file_path)
    analysis = routine(
        file_path=str(file_path), num_rows=-1, output_profile=True, save_results=False
    )
    for col in ["annee", "horodatage"]:
        assert analysis["profile"][col]["nb_missing_values"] == 1
        assert all(top["value"] not in ("nan", "NaT") for top in analysis["profile"][col]["tops"])


def test_profile_output_on_file():
    output = routine(
        file_path="tests/data/a_test_file.csv",
        num_rows=-1,
        output_profile=True,
        save_results=False,
    )
    assert all(
        c in list(output["profile"]["TXCOUVGLO_COM_2014"].keys())
        for c in [
            "min",
            "max",
            "mean",
            "std",
            "tops",
            "nb_distinct",
            "nb_missing_values",
        ]
    )
    assert not any(
        c in list(output["profile"]["NUMCOM"].keys())
        for c in [
            "min",
            "max",
            "mean",
            "std",
        ]
    )
    assert output["profile"]["TXCOUVGLO_COM_2014"]["min"] == 0.0
    assert output["profile"]["TXCOUVGLO_COM_2014"]["max"] == 200.2
    assert round(output["profile"]["TXCOUVGLO_COM_2014"]["mean"]) == 60
    assert round(output["profile"]["TXCOUVGLO_COM_2014"]["std"]) == 36
    assert output["profile"]["TXCOUVGLO_COM_2014"]["nb_distinct"] == 290
    assert output["profile"]["TXCOUVGLO_COM_2014"]["nb_missing_values"] == 3
    assert output["profile"]["GEO_INFO"]["nb_distinct"] == 1


def test_profile_with_num_rows():
    with pytest.raises(ValueError):
        routine(
            file_path="tests/data/a_test_file.csv",
            num_rows=50,
            output_profile=True,
            save_results=False,
        )


@pytest.mark.parametrize(
    "params",
    (
        (
            True,
            {
                "int_with_nan": {"format": "int", "python_type": "int"},
                "date": {"format": "date", "python_type": "date"},
            },
        ),
        (
            False,
            {
                "int_with_nan": [{"format": "int", "python_type": "int"}],
                "date": [{"format": "date", "python_type": "date"}],
            },
        ),
    ),
)
def test_profile_specific_cases(params):
    limited_output, columns = params
    table = pd.DataFrame(
        {
            "int_with_nan": ["1", pd.NA, pd.NA],
            "date": ["1996-01-02", "1996-01-02", "2024-11-12"],
        }
    )
    profile = create_profile(
        table=table,
        columns=columns,
        limited_output=limited_output,
        num_rows=-1,
    )
    assert profile["int_with_nan"] == {
        "min": 1,
        "max": 1,
        "mean": 1,
        "std": pd.NA,
        "tops": [{"count": 1, "value": "1"}],
        "nb_distinct": 1,
        "nb_missing_values": 2,
    }
    assert profile["date"] == {
        "tops": [{"count": 2, "value": "1996-01-02"}, {"count": 1, "value": "2024-11-12"}],
        "nb_distinct": 2,
        "nb_missing_values": 0,
    }


def test_profile_nb_distinct_with_col_values():
    """nb_distinct should count distinct values per column, not the number of columns"""
    table = pd.DataFrame(
        {
            "mostly_null": [pd.NA, pd.NA, "unique_value"],
            "other_col": ["a", "b", "c"],
        }
    )
    columns = {
        "mostly_null": {"python_type": "string", "format": "string", "score": 1.0},
        "other_col": {"python_type": "string", "format": "string", "score": 1.0},
    }
    col_values = {col: table[col].value_counts(dropna=False) for col in table.columns}
    profile = create_profile(
        table=table,
        columns=columns,
        limited_output=True,
        num_rows=-1,
        _col_values=col_values,
    )
    assert profile["mostly_null"]["nb_distinct"] == 2
    assert profile["other_col"]["nb_distinct"] == 3


def test_profile_missing_values_with_col_values():
    """nb_missing_values should count NaN values when using chunked reading"""
    table = pd.read_csv(
        "tests/data/a_test_file.csv",
        dtype=str,
        sep=";",
        skiprows=2,
    )
    col_with_missing = "TXCOUVGLO_COM_2014"
    col_values = {col: table[col].value_counts(dropna=False) for col in table.columns}
    columns = {
        col: {"python_type": "string", "format": "string", "score": 1.0} for col in table.columns
    }
    profile = create_profile(
        table=table,
        columns=columns,
        limited_output=True,
        num_rows=-1,
        _col_values=col_values,
    )
    assert profile[col_with_missing]["nb_missing_values"] == len(
        table[col_with_missing].loc[table[col_with_missing].isna()]
    )


def test_exception_different_number_of_columns():
    """
    A ValueError should be raised if the number of columns differs between the first rows
    """
    with pytest.raises(ValueError):
        routine(
            file_path="tests/data/c_test_file.csv",
            num_rows=-1,
            output_profile=True,
            save_results=False,
        )


def test_exception_malformed_columns(mocked_responses):
    """
    A ValueError should be raised if any column is Unnamed
    """
    url = "http://example.com/bad_cols.csv"
    expected_content = b"col1,col2,\n1,2,\n3,4,"
    mocked_responses.get(
        url,
        body=expected_content,
        status=200,
    )
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_response = MagicMock()
        mock_response.read.return_value = expected_content
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response
        with pytest.raises(ValueError):
            routine(file_path=url)


def test_code_dep_reg_on_file():
    output = routine(
        file_path="tests/data/b_test_file.csv",
        num_rows=-1,
        output_profile=False,
        save_results=False,
    )
    assert isinstance(output, dict)
    assert output["columns"]["code_departement"]["format"] == "code_departement"
    assert output["columns"]["code_region"]["format"] == "code_region"


def test_schema_on_file():
    output = routine(
        file_path="tests/data/b_test_file.csv",
        num_rows=-1,
        output_schema=True,
        save_results=False,
    )
    assert isinstance(output, dict)
    is_column_dep = False
    is_column_reg = False
    for item in output["schema"]["fields"]:
        if item["name"] == "code_departement":
            is_column_dep = True
            assert item["description"] == "Le code INSEE du département"
            assert item["type"] == "string"
            assert item["formatFR"] == "code_departement"
            assert item["constraints"]["pattern"] == "^(([013-9]\\d|2[AB1-9])$|9\\d{2}$)"
        if item["name"] == "code_region":
            is_column_reg = True
            assert item["description"] == "Le code INSEE de la région"
            assert item["type"] == "string"
            assert item["formatFR"] == "code_region"
            assert item["constraints"]["pattern"] == "^\\d{2}$"
    assert is_column_dep
    assert is_column_reg


params_csv = [
    ("csv_file", {"engine": None, "sheet_name": None}),
    ("file.csv.gz", {"engine": None, "sheet_name": None, "separator": ",", "columns.len": 3}),
]
params_others = [
    ("file.ods", {"engine": "odf"}),
    # this is a "tricked" xls file that is actually read as odf
    ("file.xls", {"engine": "odf"}),
    # this file has an empty first row; check if the sheet we consider is the largest
    ("file.xlsx", {"engine": "openpyxl", "header_row_idx": 1, "sheet_name": "REI_1987"}),
    ("xlsx_file", {"engine": "openpyxl"}),
]


@pytest.mark.parametrize("params", params_csv + params_others)
def test_non_csv_files(params):
    file_name, checks = params
    _ = routine(
        file_path=f"tests/data/{file_name}",
        num_rows=-1,
        output_profile=False,
        save_results=False,
    )
    for k, v in checks.items():
        if v is None:
            assert not _.get(k)
        elif "." in k:
            key, func = k.split(".")
            assert eval(func)(_[key]) == v
        else:
            assert _[k] == v


@pytest.mark.parametrize(
    "params",
    # ideally we'd like to do the same with params_others but pandas.read_excel uses urllib
    # which doesn't support the way we mock the response, TBC
    params_csv + [("a_test_file.csv", {"separator": ";", "header_row_idx": 2, "total_lines": 404})],
)
def test_urls(mocked_responses, params):
    file_name, checks = params
    url = f"http://example.com/{file_name}"
    with open(f"tests/data/{file_name}", "rb") as file:
        expected_content = file.read()
    mocked_responses.get(
        url,
        body=expected_content,
        status=200,
    )
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_response = MagicMock()
        mock_response.read.return_value = expected_content
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response
        _ = routine(
            file_path=url,
            num_rows=-1,
            output_profile=False,
            save_results=False,
        )
    for k, v in checks.items():
        if v is None:
            assert not _.get(k)
        elif "." in k:
            key, func = k.split(".")
            assert eval(func)(_[key]) == v
        else:
            assert _[k] == v


@pytest.mark.parametrize(
    "expected_type",
    (
        (True, "int"),
        (False, "string"),
    ),
)
def test_nan_values(expected_type):
    # if skipping NaN, the column contains only ints
    skipna, expected_type = expected_type
    output = routine(
        file_path="tests/data/b_test_file.csv",
        num_rows=-1,
        save_results=False,
        skipna=skipna,
    )
    assert output["columns"]["partly_empty"]["python_type"] == expected_type


@pytest.mark.parametrize("skipna", (True, False))
def test_empty_column_is_a_string(tmp_path, skipna):
    file_path = tmp_path / "data.csv"
    file_path.write_text("id,only_nan\n" + "".join(f"{k},\n" for k in range(5)))
    output = routine(
        file_path=str(file_path),
        num_rows=-1,
        save_results=False,
        skipna=skipna,
    )
    assert output["columns"]["only_nan"]["format"] == "string"


def test_output_df():
    output, df_chunks = routine(
        file_path="tests/data/b_test_file.csv",
        num_rows=-1,
        output_profile=False,
        save_results=False,
        output_df=True,
    )
    df = pd.concat(df_chunks, ignore_index=True)
    assert isinstance(output, dict)
    assert isinstance(df, pd.DataFrame)
    assert len(df) == 6
    assert df["partly_empty"].dtype == pd.Int64Dtype()


@pytest.mark.parametrize(
    "cast_json",
    (
        (True, dict),
        (False, str),
    ),
)
def test_cast_json(mocked_responses, cast_json):
    cast_json, expected_type = cast_json
    expected_content = 'id,a_simple_dict\n1,{"a": 1}\n2,{"b": 2}\n3,{"c": 3}\n'
    mocked_responses.get(
        "http://example.com/test.csv",
        body=expected_content,
        status=200,
    )
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_response = MagicMock()
        mock_response.read.return_value = expected_content.encode("utf-8")
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response
        analysis, df_chunks = routine(
            file_path="http://example.com/test.csv",
            num_rows=-1,
            output_profile=False,
            save_results=False,
            output_df=True,
            cast_json=cast_json,
        )
    df = pd.concat(df_chunks, ignore_index=True)
    assert analysis["columns"]["a_simple_dict"]["python_type"] == "json"
    assert isinstance(df["a_simple_dict"][0], expected_type)


def test_almost_uniform_column(mocked_responses):
    col_name = "int_not_bool"
    expected_content = f"{col_name}\n" + "9\n" + "1\n" * int(1e7)
    mocked_responses.get(
        "http://example.com/test.csv",
        body=expected_content,
        status=200,
    )
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_response = MagicMock()
        mock_response.read.return_value = expected_content.encode("utf-8")
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response
        analysis = routine(
            file_path="http://example.com/test.csv",
            num_rows=-1,
            output_profile=False,
            save_results=False,
        )
    assert analysis["columns"][col_name]["format"] == "int"


@pytest.mark.parametrize("nb_rows", (CHUNK_SIZE // 10, CHUNK_SIZE + 1))
@pytest.mark.parametrize(
    "last_value, expected_format, expected_date_format, expected_first, expected_last",
    (
        # a time part that is nothing but midnight is how a spreadsheet prints a date cell
        ("2015-04-08 00:00:00", "date", "%Y-%m-%d 00:00:00", date(2015, 4, 7), date(2015, 4, 8)),
        # a source that cannot represent every date of its column falls back on plain text for
        # those, so both spellings meet and only the optional part reads them all
        (
            "1869-01-14",
            "date",
            "csvd:%Y-%m-%d[ 00:00:00]",
            date(2015, 4, 7),
            date(1869, 1, 14),
        ),
        # but one genuine hour, anywhere in the column, and the whole column is a datetime
        (
            "2015-04-08 10:20:10",
            "datetime_naive",
            "%Y-%m-%d %H:%M:%S",
            datetime(2015, 4, 7, 0, 0, 0),
            datetime(2015, 4, 8, 10, 20, 10),
        ),
    ),
)
def test_a_column_of_midnights_is_a_date(
    nb_rows,
    last_value,
    expected_format,
    expected_date_format,
    expected_first,
    expected_last,
):
    # the odd value out is the very last row, so a file read in chunks only meets it at the end
    col_name = "midnights"
    content = f"{col_name},second_col\n" + "2015-04-07 00:00:00,1\n" * nb_rows + f"{last_value},1\n"
    with NamedTemporaryFile(suffix=".csv") as tmp:
        tmp.write(content.encode("utf-8"))
        tmp.flush()
        analysis, df_chunks = routine(
            file_path=tmp.name,
            num_rows=-1,
            output_profile=False,
            save_results=False,
            output_df=True,
        )
        # the chunks are read lazily, so they have to be consumed while the file is still there
        df = pd.concat(df_chunks, ignore_index=True)
    detection = analysis["columns"][col_name]
    assert detection["format"] == expected_format
    assert detection["date_format"] == expected_date_format
    # a format is only worth what the cast makes of it: both spellings have to come out as the
    # value they name, the odd last row included
    assert df[col_name][0] == expected_first
    assert df[col_name].iloc[-1] == expected_last


def test_every_chunk_is_analysed(tmp_path):
    chunk_size = 10
    # chunks after the first one are analysed by batches of 10: this spans two full batches
    # and a partial one, and the odd value sits in the chunk that comes right after a full batch
    nb_rows = 25 * chunk_size + 3
    odd_row = 11 * chunk_size
    file_path = tmp_path / "data.csv"
    file_path.write_text(
        "id,value\n"
        + "".join(f"{k},{'not_an_int' if k == odd_row else k}\n" for k in range(nb_rows))
    )
    with (
        patch("csv_detective.parsing.csv.CHUNK_SIZE", chunk_size),
        patch("csv_detective.parsing.columns.CHUNK_SIZE", chunk_size),
    ):
        analysis = routine(
            file_path=str(file_path),
            num_rows=-1,
            output_profile=False,
            save_results=False,
        )
    assert analysis["total_lines"] == nb_rows
    assert analysis["columns"]["value"]["format"] == "string"


VALID_EMAIL, INVALID_EMAIL = "someone@data.gouv.fr", "not an email"


@pytest.mark.parametrize(
    "first_chunk, next_values, skipna, expected_format",
    (
        # email requires 90% of valid values: 170 out of 210 overall, despite a perfect start
        (
            [VALID_EMAIL] * 10,
            ([VALID_EMAIL] * 8 + [INVALID_EMAIL] * 2) * 20,
            True,
            "string",
        ),
        # 205 out of 210 overall, despite a bad start
        ([VALID_EMAIL] * 5 + [INVALID_EMAIL] * 5, [VALID_EMAIL] * 200, True, "email"),
        # missing values are not tested: 95 valid out of the 100 tested values
        ([""] * 10, [VALID_EMAIL] * 95 + [INVALID_EMAIL] * 5, True, "email"),
        # 13 valid out of the 15 tested values
        ([VALID_EMAIL] * 8 + [INVALID_EMAIL] * 2, [VALID_EMAIL] * 5 + [""] * 95, True, "string"),
        # unless they are not skipped: 96 valid out of 110
        ([VALID_EMAIL] + [""] * 9, [VALID_EMAIL] * 95 + [INVALID_EMAIL] * 5, False, "string"),
        # a column empty in the first chunk is tested again once values show up: 200 out of 210
        ([""] * 10, [VALID_EMAIL] * 200, False, "email"),
    ),
)
def test_chunks_score_counts_every_tested_value_of_the_file(
    tmp_path, first_chunk, next_values, skipna, expected_format
):
    chunk_size = 10
    # longer than a chunk, so the file is read in chunks, the first of which looks nothing like
    # the rest of the file
    values = first_chunk + next_values
    file_path = tmp_path / "data.csv"
    file_path.write_text("id,value\n" + "".join(f"{k},{value}\n" for k, value in enumerate(values)))
    with (
        patch("csv_detective.parsing.csv.CHUNK_SIZE", chunk_size),
        patch("csv_detective.parsing.columns.CHUNK_SIZE", chunk_size),
    ):
        analysis = routine(
            file_path=str(file_path),
            num_rows=-1,
            output_profile=False,
            save_results=False,
            skipna=skipna,
        )
    assert analysis["columns"]["value"]["format"] == expected_format


@pytest.mark.parametrize("nb_rows", (CHUNK_SIZE // 10, CHUNK_SIZE + 1))
def test_full_nan_column(mocked_responses, nb_rows):
    # we want a file that needs sampling
    col_name = "only_nan"
    expected_content = f"{col_name},second_col\n" + ",1\n" * nb_rows
    mocked_responses.get(
        "http://example.com/test.csv",
        body=expected_content,
        status=200,
    )
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_response = MagicMock()
        mock_response.read.return_value = expected_content.encode("utf-8")
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response
        # only NaNs should return "string"
        analysis = routine(
            file_path="http://example.com/test.csv",
            num_rows=-1,
            output_profile=False,
            save_results=False,
        )
        assert analysis["columns"][col_name]["format"] == "string"


@pytest.mark.parametrize(
    "nb_rows",
    (100, CHUNK_SIZE + 1),
)
def test_count_column(mocked_responses, nb_rows):
    expected_content = "count,_count\n" + "a,1\n" * nb_rows
    mocked_responses.get(
        "http://example.com/test.csv",
        body=expected_content,
        status=200,
    )
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_response = MagicMock()
        mock_response.read.return_value = expected_content.encode("utf-8")
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response
        # only testing it doesn't fail with output_profile=True
        routine(
            file_path="http://example.com/test.csv",
            num_rows=-1,
            output_profile=True,
            save_results=False,
        )


def test_multiple_geo_columns(mocked_responses):
    lat, not_lat = "latitude_obj", "latin"
    lon, not_lon = "longitude_obj", "longueur"
    expected_content = f"{lat},{lon},{not_lat},{not_lon}\n" + "1.0,-10.0,1.0,-10.0\n" * 10
    mocked_responses.get(
        "http://example.com/test.csv",
        body=expected_content,
        status=200,
    )
    analysis = routine(
        file_path="http://example.com/test.csv",
        num_rows=-1,
        output_profile=False,
        save_results=False,
    )
    # we want the lat/lon columns to be labelled as such, and either:
    # - the not lat/lon columns to be labelled as float only
    # - or the not lat/lon columns to be labelled as lat/lon but with a lower score
    # both cases are acceptable
    assert analysis["columns"][lat]["format"] == "latitude_wgs"
    assert analysis["columns"][lon]["format"] == "longitude_wgs"
    assert analysis["columns"][not_lat]["format"] == "float" or (
        analysis["columns"][not_lat]["format"] == "latitude_wgs"
        and analysis["columns"][not_lat]["score"] < analysis["columns"][lat]["score"]
    )
    assert analysis["columns"][not_lon]["format"] == "float" or (
        analysis["columns"][not_lon]["format"] == "longitude_wgs"
        and analysis["columns"][not_lon]["score"] < analysis["columns"][lon]["score"]
    )


@pytest.mark.parametrize(
    "col_name, value, expected",
    (
        ("siren", "552100554", "siren"),
        ("epci", "552100554", "siren"),
        ("EPCI", "200000172", "code_epci"),
        ("siren", "200000172", "siren"),
        ("numero", "200000172", "int"),
    ),
)
def test_diff_epci_siren(col_name, value, expected, mocked_responses):
    url = "http://example.com/file.csv"
    expected_content = f"{col_name},ratio\n" + f"{value},10.0\n" * 50
    mocked_responses.get(
        url,
        body=expected_content,
        status=200,
    )
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_response = MagicMock()
        mock_response.read.return_value = expected_content
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response
        analysis = routine(
            file_path=url,
            num_rows=-1,
            output_profile=False,
            save_results=False,
        )
    assert analysis["columns"][col_name]["format"] == expected


@pytest.mark.parametrize(
    "to_export, expected",
    (
        ({"a": 1}, {"a": 1}),
        ({"a": float("inf")}, {"a": None}),
        ({"a": float("nan")}, {"a": None}),
        ({"a": pd.NA}, {"a": None}),
        ({"a": [float("nan"), 1]}, {"a": [None, 1]}),
    ),
)
def test_sanitize_for_json(to_export, expected):
    assert sanitize_for_json(to_export) == expected


@pytest.mark.parametrize("nb_rows", (CHUNK_SIZE // 10, CHUNK_SIZE + 1))
def test_unique_values_output(nb_rows, mocked_responses):
    expected_content = "cat;not_cat;json_cat;json_not_cat;too_complex\n"
    for k in range(nb_rows):
        cat = (
            "a"
            if k < nb_rows // 4
            else "b"
            if k < nb_rows // 2
            else "c"
            if k < nb_rows // 4 * 3
            else "d"
        )
        json_cat = (
            [1]
            if k < nb_rows // 4
            else [1, 2]
            if k < nb_rows // 2
            else [3, 2, 1]
            if k < nb_rows // 4 * 3
            else []
        )
        json_not_cat = [k, k + 1] if k % 2 == 0 else [k] if k % 3 == 0 else []
        too_complex = json.dumps([{"a": 1}])
        expected_content += f"{cat};{k};{json_cat};{json_not_cat};{too_complex}\n"
    mocked_responses.get(
        "http://example.com/test.csv",
        body=expected_content,
        status=200,
    )
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_response = MagicMock()
        mock_response.read.return_value = expected_content.encode("utf-8")
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response
        analysis = routine(
            file_path="http://example.com/test.csv",
            num_rows=-1,
            output_profile=False,
            save_results=False,
        )
    assert analysis["columns"]["json_cat"]["python_type"] == "json"
    assert analysis["columns"]["json_not_cat"]["python_type"] == "json"
    assert isinstance(analysis.get("unique_values"), dict)
    # too many values => not in unique_values
    assert "not_cat" not in analysis["unique_values"]
    assert "json_not_cat" not in analysis["unique_values"]
    # too complex data in column => not in unique_values
    assert "too_complex" not in analysis["unique_values"]
    # few enough values => testing output
    assert analysis["unique_values"]["cat"] == ["a", "b", "c", "d"]
    assert analysis["unique_values"]["json_cat"] == [1, 2, 3]


def test_parquet_keeps_its_declared_types(tmp_path):
    # parquet types its columns itself, so the column-wide date inference must not run on it:
    # the values it would see are stringified (a null reads "NaT"), and no format fits them
    pq_path = tmp_path / "dates.parquet"
    pd.DataFrame(
        {
            "when": pd.to_datetime(["2024-03-07", "2024-12-25", None] * 10),
            "label": ["a"] * 30,
        }
    ).to_parquet(pq_path)
    analysis = routine(file_path=str(pq_path), num_rows=-1, save_results=False)
    assert analysis["columns"]["when"]["python_type"] == "datetime"


def test_parquet_profile_covers_every_batch(tmp_path):
    # the formats are settled on the first batch, the profile still needs all the others
    pq_path = tmp_path / "ids.parquet"
    pd.DataFrame({"id": range(250)}).to_parquet(pq_path)
    with patch("csv_detective.parsing.columns.CHUNK_SIZE", 10):
        analysis = routine(
            file_path=str(pq_path), num_rows=-1, output_profile=True, save_results=False
        )
    assert analysis["total_lines"] == 250
    assert analysis["profile"]["id"]["nb_distinct"] == 250
    assert analysis["profile"]["id"]["max"] == 249


@pytest.mark.parametrize(
    "nb_rows",
    (CHUNK_SIZE // 10, CHUNK_SIZE + 1),
)
def test_unique_values_json_with_missing_values(nb_rows):
    """JSON-format columns with empty cells (NaN) should not crash and be in unique_values"""
    json_values = ['["a"]', '["b"]', '["c"]', ""]
    csv_content = "json_col;id\n"
    for k in range(nb_rows):
        csv_content += f"{json_values[k % len(json_values)]};{k}\n"
    with NamedTemporaryFile(
        "w",
        suffix=".csv",
        delete=False,
    ) as f:
        f.write(csv_content)
        tmp_path = f.name
    try:
        analysis = routine(
            file_path=tmp_path,
            num_rows=-1,
            output_profile=False,
            save_results=False,
        )
    finally:
        import os

        os.unlink(tmp_path)
    assert analysis["columns"]["json_col"]["python_type"] == "json"
    assert isinstance(analysis.get("unique_values"), dict)
    assert analysis["unique_values"]["json_col"] == ["a", "b", "c"]


@pytest.mark.parametrize(
    "nb_rows",
    (CHUNK_SIZE // 10, CHUNK_SIZE + 1),
)
def test_validate_json_column_with_missing_values(nb_rows):
    """JSON-format column with empty cells (NaN) must not crash validate."""
    json_values = ['["a"]', '["b"]', '["c"]', ""]
    csv_content = "json_col;id\n"
    for k in range(nb_rows):
        csv_content += f"{json_values[k % len(json_values)]};{k}\n"
    with NamedTemporaryFile(
        "w",
        suffix=".csv",
        delete=False,
    ) as f:
        f.write(csv_content)
        tmp_path = f.name
    try:
        analysis = routine(
            file_path=tmp_path,
            num_rows=-1,
            output_profile=False,
            save_results=False,
        )
        is_valid, _, _ = validate(tmp_path, analysis)
    finally:
        import os

        os.unlink(tmp_path)
    assert is_valid
    assert analysis["unique_values"]["json_col"] == ["a", "b", "c"]


def test_parquet_file_analysis():
    pq_path = "tests/data/file.parquet"
    analysis, chunks = routine(
        file_path=pq_path,
        num_rows=-1,
        output_profile=True,
        save_results=False,
        output_df=True,
    )
    expected = {
        "total_lines": 1000,
        "engine": "parquet",
        "header": [
            "inseecommune",
            "nomcommune",
            "nomreseau",
            "debutalim",
            "annee",
            "lat",
            "categories",
            "score",
            "is_true",
            "timestamp",
        ],
        "columns": {
            "inseecommune": {
                "format": "code_commune",
                "python_type": "string",
            },
            "nomcommune": {
                "format": "commune",
                "python_type": "string",
            },
            "nomreseau": {
                "format": "string",
                "python_type": "string",
            },
            "debutalim": {
                "format": "date",
                "python_type": "date",
            },
            "annee": {
                "format": "year",
                "python_type": "int",
            },
            "lat": {
                "format": "latitude_wgs",
                "python_type": "float",
            },
            "categories": {
                "format": "json",
                "python_type": "json",
            },
            "score": {
                "format": "float",
                "python_type": "float",
            },
            "is_true": {
                "format": "bool",
                "python_type": "bool",
            },
            "timestamp": {
                "format": "datetime_naive",
                "python_type": "datetime",
            },
        },
    }
    for field, expected_value in expected.items():
        if field == "columns":
            assert all(
                analysis["columns"][col][key] == value
                for col, d in expected["columns"].items()
                for key, value in d.items()
            )
        else:
            assert analysis[field] == expected_value
    df = next(chunks)
    assert isinstance(df, pd.DataFrame)
    assert len(df) == expected["total_lines"]


@pytest.mark.parametrize(
    "custom_na, nb_rows",
    (
        (None, CHUNK_SIZE // 10),
        (["Non spécifié"], CHUNK_SIZE // 10),
        (None, CHUNK_SIZE + 1),
        (["Non spécifié"], CHUNK_SIZE + 1),
    ),
)
def test_custom_na_values(custom_na, nb_rows):
    expected_content = "a,b\n" + "99,10.0\n" * nb_rows + "Non spécifié,Non spécifié\n"
    with NamedTemporaryFile() as tmp:
        tmp.write(expected_content.encode("utf-8"))
        tmp.flush()
        analysis, df_chunks = routine(
            file_path=tmp.name,
            num_rows=-1,
            output_profile=True,
            save_results=False,
            output_df=True,
            na_values=custom_na,
        )
        df = pd.concat(df_chunks, ignore_index=True)
    if custom_na:
        assert analysis["columns"]["a"]["format"] == "int"
        assert analysis["columns"]["b"]["format"] == "float"
        assert analysis["profile"]["a"]["nb_missing_values"] == 1
        assert analysis["profile"]["b"]["nb_missing_values"] == 1
        assert len(df.loc[df["a"].isna()]) == 1
    else:
        assert analysis["columns"]["a"]["format"] == "string"
        assert analysis["columns"]["b"]["format"] == "string"
        assert analysis["profile"]["a"]["nb_missing_values"] == 0
        assert analysis["profile"]["b"]["nb_missing_values"] == 0
        assert len(df.loc[df["a"].isna()]) == 0
