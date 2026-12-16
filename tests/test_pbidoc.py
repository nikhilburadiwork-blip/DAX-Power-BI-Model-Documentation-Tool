import io
import json
import time
import zipfile

import openpyxl
import pytest

from pbidoc import cli, desktop
from pbidoc.analyze import (
    DEFAULT_RULES,
    INDIRECT,
    UNUSED,
    USED,
    analyze_usage,
    check_naming,
    load_rules,
    missing_fields,
)
from pbidoc.desktop import Instance
from pbidoc.diagnose import diagnose
from pbidoc.document import build_document
from pbidoc.export_excel import export_excel
from pbidoc.export_pdf import export_pdf
from pbidoc.health import ERROR, SUGGESTION, WARNING, check_health
from pbidoc.model import Column, Dependency, Hierarchy, Measure, Model, Relationship, RoleFilter, Table
from pbidoc.report import ReportError, read_report


def cols(table, *names):
    return [Column(table, n, "Data", "String") for n in names]


@pytest.fixture
def model():
    sales = Table(
        "Sales",
        "Import",
        columns=cols("Sales", "Amount", "Cost", "CustomerKey", "Notes", "Old"),
        measures=[
            Measure("Sales", "Total", "=SUM(Sales[Amount])"),
            Measure("Sales", "Margin", "[Total] - SUM(Sales[Cost])\n" * 200, description="A & B <b>"),
            Measure("Sales", "Dead", "SUM(Sales[Old])"),
        ],
    )
    month = Column("Customer", "Month", "Data", "String", sort_by="MonthNo")
    customer = Table(
        "Customer",
        "Import",
        columns=[*cols("Customer", "CustomerKey", "Region", "MonthNo", "City"), month],
        hierarchies=[Hierarchy("Customer", "Geo", ["City"])],
    )
    auto = Table("LocalDateTable_1", "Calculated", hidden=True, columns=cols("LocalDateTable_1", "Date"))
    return Model(
        "Test",
        1600,
        [sales, customer, auto],
        relationships=[Relationship("Sales", "CustomerKey", "Customer", "CustomerKey", "Many to One", "Single", True)],
        role_filters=[RoleFilter("EU", "Customer", '[Region] = "EU"')],
        dependencies=[
            Dependency("MEASURE", "Sales", "Total", "Sales", "Amount"),
            Dependency("MEASURE", "Sales", "Margin", "Sales", "Total"),
            Dependency("MEASURE", "Sales", "Margin", "Sales", "Cost"),
            Dependency("MEASURE", "Sales", "Dead", "Sales", "Old"),
            Dependency("ROWS_ALLOWED", "Customer", "Customer", "Customer", "Region"),
            Dependency("ATTRIBUTE_HIERARCHY", "Sales", "Notes", "Sales", "Notes"),
        ],
    )


def prop(kind, source, name):
    return {kind: {"Expression": {"SourceRef": source}, "Property": name}}


def query(table, kind, name):
    return {"From": [{"Name": "x", "Entity": table, "Type": 0}], "Select": [prop(kind, {"Source": "x"}, name)]}


@pytest.fixture
def pbix(tmp_path):
    local = {"name": "Local", "expression": "SUM('Sales'[Notes])"}
    card = {"singleVisual": {"visualType": "card", "prototypeQuery": query("Sales", "Measure", "Margin")}}
    broken = {"singleVisual": {"prototypeQuery": query("Gone", "Column", "X")}}
    page = {
        "displayName": "Overview",
        "filters": json.dumps([{"expression": prop("Column", {"Entity": "Customer"}, "Month")}]),
        "visualContainers": [{"config": json.dumps(card)}, {"config": json.dumps(broken)}],
    }
    layout = {
        "config": json.dumps({"modelExtensions": [{"entities": [{"name": "Sales", "measures": [local]}]}]}),
        "sections": [page],
    }
    path = tmp_path / "Test.pbix"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Report/Layout", json.dumps(layout).encode("utf-16-le"))
    return path


def statuses(usage):
    return {f"{u.field.table}.{u.field.name}": u.status for u in usage.values()}


def test_usage_follows_chains_from_the_report(model, pbix):
    result = statuses(analyze_usage(model, read_report(pbix)))
    assert result["Sales.Margin"] == result["Sales.Total"] == result["Sales.Amount"] == USED
    assert result["Customer.Month"] == result["Customer.MonthNo"] == USED  # sort column of a used column
    assert result["Customer.Region"] == USED  # row-level security
    assert result["Customer.City"] == USED  # hierarchy
    assert result["Sales.CustomerKey"] == USED  # relationship
    assert result["Sales.Notes"] == USED  # report-level measure
    assert result["Sales.Dead"] == UNUSED
    assert result["Sales.Old"] == INDIRECT
    assert "LocalDateTable_1.Date" not in result


def test_usage_without_a_report_counts_model_references_only(model):
    result = statuses(analyze_usage(model, None))
    assert result["Sales.Old"] == result["Sales.Total"] == USED
    assert result["Sales.Margin"] == result["Sales.Notes"] == UNUSED


def test_missing_report_fields(model, pbix):
    assert missing_fields(model, read_report(pbix)) == [("Gone", "X", "Overview / visual")]


def test_names_match_without_regard_to_case(model, tmp_path):
    folder = tmp_path / "R.Report"
    folder.mkdir()
    layout = {"sections": [{"displayName": "P", "x": query("SALES", "Column", "old")}]}
    (folder / "report.json").write_text(json.dumps(layout))
    assert statuses(analyze_usage(model, read_report(folder)))["Sales.Old"] == USED


def test_pbip_with_pbir_report(tmp_path):
    page = tmp_path / "A.Report/definition/pages/p1"
    (page / "visuals/v1").mkdir(parents=True)
    visual = {"visual": {"visualType": "barChart", "query": prop("Column", {"Entity": "Sales"}, "Amount")}}
    (page / "visuals/v1/visual.json").write_text(json.dumps(visual))
    (page / "page.json").write_text(json.dumps({"displayName": "Home"}))
    (tmp_path / "A.pbip").write_text(json.dumps({"artifacts": [{"report": {"path": "A.Report"}}]}))
    usage = read_report(tmp_path / "A.pbip")
    assert usage.pages == ["Home"]
    assert usage.places("Sales", "Amount") == {"Home / barChart"}


def test_unreadable_report(tmp_path):
    (tmp_path / "bad.pbix").write_text("no")
    with pytest.raises(ReportError):
        read_report(tmp_path / "bad.pbix")


@pytest.mark.parametrize(
    "name, suggestion",
    [
        ("dim_customer", "Customer"),
        ("DimCustomer", "Customer"),
        ("factSales", "Sales"),
        ("order_date", "Order date"),
        ("OrderDate", "Order Date"),
        ("Total  Sales ", "Total Sales"),
        ("AssetID", "Asset ID"),
        ("Column1", ""),
        ("Sales (2)", ""),
    ],
)
def test_naming_issue(name, suggestion):
    issues = check_naming(Model("M", tables=[Table(name, "Import")]), DEFAULT_RULES)
    assert issues and issues[0].suggestion == suggestion


@pytest.mark.parametrize(
    "name", ["Customer", "Dimension", "Factory Output", "Source", "YTD %", "Retailer ID", "2024 Sales", "Measures", "IoT Removal Date"]
)
def test_acceptable_name(name):
    assert check_naming(Model("M", tables=[Table(name, "Import")]), DEFAULT_RULES) == []


def test_one_entry_per_item_with_every_problem():
    issues = check_naming(Model("M", tables=[Table("dim_fuel_type", "Import")]), DEFAULT_RULES)
    assert len(issues) == 1
    assert issues[0].issue == "Technical prefix; Underscores instead of spaces; Starts with a lowercase letter"
    assert issues[0].suggestion == "Fuel type"


def test_dynamic_format_counts_as_use_by_its_measure(model):
    model.dependencies.append(Dependency("MEASURE_FORMAT_STRING", "Sales", "Total", "Sales", "Notes"))
    item = analyze_usage(model, None)[("sales", "notes")]
    assert (item.status, item.used_by) == (USED, ["Format of measure Sales[Total]"])


def test_rules_file(tmp_path):
    path = tmp_path / "rules.json"
    path.write_text('{"underscore": false}')
    assert load_rules(path)["underscore"] is False
    path.write_text('{"typo": false}')
    with pytest.raises(ValueError, match="typo"):
        load_rules(path)


def test_exports(model, pbix, tmp_path):
    doc = build_document(model, read_report(pbix), DEFAULT_RULES)
    export_excel(doc, tmp_path / "o.xlsx")
    export_pdf(doc, tmp_path / "o.pdf")
    dax = openpyxl.load_workbook(tmp_path / "o.xlsx")["Measures"]["C2"]
    assert dax.value == "=SUM(Sales[Amount])"
    assert dax.data_type == "s"  # text, not a formula
    assert (tmp_path / "o.pdf").read_bytes().startswith(b"%PDF")


def test_exports_of_an_empty_model(tmp_path):
    doc = build_document(Model("Empty"), None, DEFAULT_RULES)
    export_excel(doc, tmp_path / "o.xlsx")
    export_pdf(doc, tmp_path / "o.pdf")


def test_several_open_models_need_a_choice(monkeypatch, capsys):
    monkeypatch.setattr(cli, "find_instances", lambda: [Instance(1, 10, "A", None), Instance(2, 20, "B", None)])
    assert cli.main(["document"]) == 1
    error = capsys.readouterr().err
    assert "10  A" in error and "20  B" in error


TOM_DEFINITION = {
    "name": "X",
    "compatibilityLevel": 1600,
    "model": {
        "tables": [
            {
                "name": "Sales",
                "columns": [
                    {"name": "K", "dataType": "int64", "sourceColumn": "K"},
                    {
                        "name": "Twice",
                        "type": "calculated",
                        "dataType": "int64",
                        "expression": "[K] * 2",
                        "sortByColumn": "K",
                    },
                ],
                "partitions": [{"name": "p", "mode": "import", "source": {"type": "m", "expression": "x"}}],
                "measures": [
                    {"name": "Total", "expression": "SUM(Sales[K])", "formatString": "0", "displayFolder": "F"}
                ],
                "hierarchies": [
                    {
                        "name": "H",
                        "levels": [
                            {"name": "b", "ordinal": 1, "column": "K"},
                            {"name": "a", "ordinal": 0, "column": "Twice"},
                        ],
                    }
                ],
            },
            {
                "name": "Calc",
                "columns": [
                    {"name": "K", "type": "calculatedTableColumn", "dataType": "int64", "sourceColumn": "[K]"}
                ],
                "partitions": [{"name": "p", "source": {"type": "calculated", "expression": "VALUES(Sales[K])"}}],
            },
        ],
        "relationships": [
            {
                "name": "r",
                "fromTable": "Sales",
                "fromColumn": "K",
                "toTable": "Calc",
                "toColumn": "K",
                "crossFilteringBehavior": "bothDirections",
            }
        ],
        "roles": [
            {
                "name": "R",
                "modelPermission": "read",
                "tablePermissions": [{"name": "Sales", "filterExpression": "[K] > 1"}],
            }
        ],
    },
}


def test_conversion_from_real_tom_objects():
    """Build a model in memory with the real TOM library, without a server."""
    try:
        desktop._load_dotnet()
    except desktop.DesktopError as error:
        pytest.skip(str(error))
    from Microsoft.AnalysisServices.Tabular import JsonSerializer

    model = desktop._convert(JsonSerializer.DeserializeDatabase(json.dumps(TOM_DEFINITION)), "X")
    sales, calc = model.tables
    assert sales.measures[0].expression == "SUM(Sales[K])"
    assert (sales.measures[0].format, sales.measures[0].folder) == ("0", "F")
    assert (sales.columns[1].expression, sales.columns[1].sort_by) == ("[K] * 2", "K")
    assert sales.hierarchies[0].levels == ["Twice", "K"]
    assert (sales.kind, calc.kind, calc.expression) == ("Import", "Calculated", "VALUES(Sales[K])")
    assert (model.relationships[0].direction, model.relationships[0].cardinality) == ("Both", "Many to One")
    assert model.role_filters == [RoleFilter("R", "Sales", "[K] > 1")]


@pytest.fixture
def client(model, monkeypatch):
    from pbidoc import app

    def read_file(path, progress):
        assert path.is_file()
        progress("Loading the model")
        return model

    monkeypatch.setattr(app, "read_file", read_file)
    return app.create_app().test_client()


def upload(client, path, name=None, headers=None):
    data = {"file": (io.BytesIO(path.read_bytes()), name or path.name), "rules": "{}"}
    return client.post("/api/upload", data=data, headers={"X-Pbidoc": "1"} if headers is None else headers)


def finish(client, response):
    for _ in range(200):
        status = client.get(f"/api/jobs/{response.json['job']}").json
        if status["error"] or status["result"]:
            return status
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_app_processes_an_upload(client, pbix):
    response = upload(client, pbix, "My Sales.pbix")
    result = finish(client, response)["result"]
    assert dict(result["summary"])["Model"] == "My Sales"
    assert [s["title"] for s in result["sections"]][:3] == ["Health Check", "Tables", "Columns"]
    job = response.json["job"]
    excel = client.get(f"/api/download/{job}/excel")
    assert excel.data[:2] == b"PK" and "My Sales documentation.xlsx" in excel.headers["Content-Disposition"]
    assert client.get(f"/api/download/{job}/pdf").data[:4] == b"%PDF"
    assert client.get("/api/download/unknown/pdf").status_code == 404


def test_app_accepts_a_zipped_pbip_project(client, tmp_path):
    path = tmp_path / "Project.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("P/A.pbip", json.dumps({"artifacts": [{"report": {"path": "A.Report"}}]}))
        z.writestr("P/A.Report/report.json", json.dumps({"sections": [{"displayName": "One"}]}))
    summary = dict(finish(client, upload(client, path))["result"]["summary"])
    assert (summary["Model"], summary["Report pages"]) == ("A", 1)


def test_app_explains_bad_files(client, tmp_path):
    bad = tmp_path / "bad.pbix"
    bad.write_text("no")
    assert "not a readable" in finish(client, upload(client, bad))["error"]
    with zipfile.ZipFile(tmp_path / "empty.zip", "w") as z:
        z.writestr("a.txt", "")
    assert "one .pbip" in finish(client, upload(client, tmp_path / "empty.zip"))["error"]
    response = upload(client, bad, "notes.docx")
    assert response.status_code == 400 and ".pbix" in response.json["error"]


def test_app_refuses_other_websites(client, pbix):
    assert client.get("/api/rules", headers={"Host": "evil.example:80"}).status_code == 403
    assert upload(client, pbix, headers={}).status_code == 403


def findings(model, missing=()):
    result = check_health(model, analyze_usage(model, None), list(missing))
    return {(f.severity, f.item): f.problem for f in result}


def engine(model, orphans=(None, None, None), rows=10, fail=None):
    """A stand-in for the Power BI engine."""

    def query(text, timeout):
        if "COLUMNSTATISTICS" in text:
            row_numbers = [
                (t.name, "RowNumber-2662979B-1795-4F74-8F37-6A1BA8059B61", None, None, rows, None) for t in model.tables
            ]
            flat = [("Sales", "Notes", None, None, 1, None), ("Sales", "Old", 5, 5, 1, None)]
            return [*row_numbers, *flat, ("Sales", "Amount", 1, 9, 9, None)]
        if "TABLE_COLUMNS" in text:
            return [("Sales", "S", "c1", "Old", 1024), ("Sales", "H", "pos", "Old", 0), ("Sales", "S", "c2", "Amount", 0)]
        if "SEGMENTS" in text:
            return [("S", "c1", 1024), ("H", "pos", 1024), ("S", "c2", 1024), ("X", "other", 9)]
        if "EXCEPT" in text:
            return [orphans]
        if fail and fail in text:
            raise RuntimeError("A single value cannot be determined\nstack trace")
        return [(1,)]

    return query


def test_engine_checks_become_findings(model):
    model.diagnostics = diagnose(model, engine(model, orphans=(2, 30, 4), fail="[Margin]"))
    assert model.diagnostics.sizes[("sales", "old")] == 3072  # dictionary, data and hierarchy
    assert model.diagnostics.measures_run == 3
    model.tables[0].measures[2].error = "Column not found"
    result = check_health(model, analyze_usage(model, None), [("Gone", "X", "Overview / card")])
    assert [f.severity for f in result] == sorted([f.severity for f in result], key=[ERROR, WARNING, SUGGESTION].index)
    text = "\n".join(f"{f.severity} {f.item} {f.problem}" for f in result)
    assert "Error Sales[Dead] The measure is broken: Column not found" in text
    assert "Error Gone[X]" in text
    assert "Warning Sales[Margin] The measure fails when run with no filters: A single value cannot be determined" in text
    assert "stack trace" not in text
    assert "No match in Customer for 30 rows (2 different values)" in text
    assert "No value in 4 rows" in text
    assert "Warning Sales No values at all in 1 column: Notes" in text
    assert "Suggestion Sales The same value in every row of 1 column: Old" in text


def test_healthy_relationships_are_quiet(model):
    model.diagnostics = diagnose(model, engine(model))
    assert not model.diagnostics.orphans and not model.diagnostics.blank_keys


def test_live_sources_and_empty_files_are_not_queried(model):
    model.diagnostics = diagnose(model, engine(model, rows=0))
    assert "no data" in model.diagnostics.notes[0] and model.diagnostics.measures_run == 0
    assert not any("no rows" in p for p in findings(model).values())
    model.tables[0].kind = "DirectQuery"
    model.diagnostics = diagnose(model, engine(model))
    assert "DirectQuery" in model.diagnostics.notes[0] and model.diagnostics.measures_run == 0


def test_relationship_design(model):
    r = model.relationships[0]
    r.direction, r.active = "Both", False
    item = "Sales[CustomerKey] to Customer[CustomerKey]"
    assert {(WARNING, item), (SUGGESTION, item)} <= set(findings(model))
    model.tables[0].measures[0].expression = "// USERELATIONSHIP(Sales[CustomerKey], Customer[CustomerKey])"
    assert (SUGGESTION, item) in findings(model)  # only in a comment
    model.tables[0].measures[0].expression = "CALCULATE(1, USERELATIONSHIP('Customer'[CustomerKey], Sales[CustomerKey]))"
    assert (SUGGESTION, item) not in findings(model)


@pytest.mark.parametrize(
    "name, flagged",
    [("order_id", True), ("CustomerKey", True), ("working_pct", True), ("Year", True), ("begin_latitude", True),
     ("Paid", False), ("hire_charge_per_day", False), ("Amount", False), ("Monkey", False)],
)  # fmt: skip
def test_columns_that_should_not_be_added_up(name, flagged):
    column = Column("T", name, "Data", "Int64", summarize_by="Sum")
    problems = findings(Model("M", tables=[Table("T", "Import", columns=[column])]))
    assert any("added up" in p for p in problems.values()) is flagged
